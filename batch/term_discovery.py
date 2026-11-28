"""사내 용어 동의어 그룹 자동 발견 (배치 마지막 단계).

임베딩 모델이 모르는 사내 약어/별칭("통업시", "계정계", "인뱅")을 같은 대상끼리 묶어 용어 그래프(term_alias)를 만든다.

1) 용어 후보: 청크의 어절에서 조사를 떼고 명사 성격인 말만 (형태소 분석기가 모르는 약어도 그대로 살림)
2) 동의어 후보 쌍 (규칙 기반, LLM 호출 없음)
   - 정의 문형: "A(이하 B)" → 바로 채택 / "A(B)", "B라고도 부른다", "줄여서 B" → 후보
   - 약어 규칙: 통(합)업(무)시(스템) → "통업시"처럼 긴 용어의 구성 단어 첫 음절로 만든 말 → 후보
   - 문맥 유사: 용어가 등장한 청크 벡터의 평균이 매우 가깝고 같은 청크에 함께 나오는 일은 드문 쌍 → 후보
     (청크 벡터는 이미 저장되어 있어 추가 임베딩이 없다)
3) 후보 쌍만 사내 LLM이 "같은 대상의 다른 이름인지" 판정 (문서 속 사용 예와 함께, 10쌍씩 묶어 호출).
   판정 결과는 term_pair에 저장해 다시 묻지 않는다. 실행당 상한(NH_RAG_TERM_VERIFY_MAX)을 넘는 후보는 다음 실행에서 처리.
4) 관리자 사전(models/synonyms.txt) + 정의 + LLM 판정을 합쳐 그룹을 만든다 (관리자 차단 쌍은 묶지 않음, 그룹 크기 상한).
"""

import logging
import re
from collections import Counter, defaultdict
from functools import lru_cache

import numpy as np

from shared.config import (
    SYNONYMS_PATH,
    TERM_CONTEXT_MIN_SIM,
    TERM_MAX_GROUP_SIZE,
    TERM_MAX_TERMS,
    TERM_VERIFY_MAX,
)
from shared.llm_text import parse_llm_items
from shared.terms import _strip_josa, norm, pair_key, parse_manual, save_groups

logger = logging.getLogger(__name__)

_EOJEOL = re.compile(r"[가-힣A-Za-z][가-힣A-Za-z0-9]*")
_T = r"[가-힣A-Za-z][가-힣A-Za-z0-9]{1,14}"
_Q = r"[\"'‘’“”「」『』]?"
_DEF_STRONG = re.compile(rf"(?P<a>{_T})\s*[(（]\s*이하\s*{_Q}(?P<b>{_T}){_Q}\s*(?:이?라\s*한다|이?라고\s*한다)?\s*[)）]")
_DEF_PAREN = re.compile(rf"(?P<a>{_T})\s*[(（]\s*{_Q}(?P<b>{_T}){_Q}\s*[)）]")
_DEF_CALLED = re.compile(rf"(?:줄여서|약칭|약어로|일명|흔히|통칭|보통)?\s*{_Q}(?P<b>{_T}){_Q}\s*(?:이)?라고(?:도)?\s*(?:부른|부르|불린|불리|한다|칭)")
_DEF_ALSO = re.compile(rf"(?:줄여서|약칭|약어는|일명|통칭)\s*{_Q}(?P<b>{_T}){_Q}")
_HEADING = re.compile(r"^\s*#{1,6}\s*(.+?)\s*$", re.M)
# 용언/어미/조사/부사가 섞이면 명사구가 아니다 (형태소 분석기가 모르는 사내 용어는 엉뚱한 명사 조각으로 잘려도 통과)
@lru_cache(maxsize=200_000)
def _morphs(term: str) -> tuple[tuple[str, str], ...] | None:
    """(형태, 품사) 목록 - 같은 용어를 여러 규칙이 반복해 분석하므로 캐시한다. Kiwi가 없으면 None."""
    from shared.keyword_search import kiwi_morphs

    morphs = kiwi_morphs(term)
    return None if morphs is None else tuple((m.form, m.tag) for m in morphs)


@lru_cache(maxsize=200_000)
def _is_nominal(word: str) -> bool:
    """어절(조사 제거 후)이 명사 성격인지. 형태소 분석기가 모르는 약어("통업시")도 명사 조각으로 잘리므로 통과한다."""
    morphs = _morphs(word)
    if morphs is None:
        return True
    if not morphs:
        return False
    # 용언(동사/형용사)이 있거나 어미·조사로 끝나면 명사구가 아니다.
    # 가운데 어미 조각은 허용: 형태소 분석기가 모르는 복합어("영업점단말" → 영업점/단(ETM)/말)를 살리기 위함
    if any(tag.startswith(("V", "XSV", "XSA", "MAG", "MAJ", "IC")) for _, tag in morphs):
        return False
    return not morphs[-1][1].startswith(("E", "J")) and morphs[0][1].startswith(("NN", "SL", "SH", "XR", "XPN", "MM"))


def _clean(term: str) -> str | None:
    t = _strip_josa(term.strip())
    if not (2 <= len(t) <= 15) or t.isdigit():
        return None
    if re.fullmatch(r"[A-Za-z0-9&+\-]+", t):
        return t if re.search(r"[A-Za-z]", t) and len(t) <= 10 else None
    return t if _is_nominal(t) else None


def chunk_terms(text: str) -> set[str]:
    terms = set()
    for w in _EOJEOL.findall(text or ""):
        t = _clean(w)
        if t:
            terms.add(t)
    return terms


# ── 후보 생성 ─────────────────────────────────────────────


def _morph_count(term: str) -> int:
    morphs = _morphs(term)
    return 1 if morphs is None else len(morphs)


@lru_cache(maxsize=100_000)
def _syllable_components(term: str) -> tuple[str, ...]:
    """복합어의 구성 단어. 약어 규칙·같은 핵심어 규칙이 용어 쌍마다 반복 호출하므로 캐시한다."""
    morphs = _morphs(term)
    if morphs is None:
        return (term,)
    # 명사 조각 기준으로 나누되, 가운데 어미로 잘못 분석된 음절은 뒤 명사에 붙인다 ("단"(ETM)+"말" → "단말")
    parts, carry = [], ""
    for form, tag in morphs:
        if tag.startswith(("E", "J")):
            carry += form
            continue
        parts.append(carry + form)
        carry = ""
    if carry and parts:
        parts[-1] += carry
    return tuple(parts) if "".join(parts) == term and len(parts) >= 2 else (term,)


def is_abbreviation(short: str, long: str) -> bool:
    """short가 long의 구성 단어 첫 음절(들)로 만든 줄임말인지: 통업시 ← 통합/업무/시스템, 주담대 ← 주택/담보/대출, 인뱅 ← 인터넷/뱅킹."""
    if not (re.fullmatch(r"[가-힣]{2,4}", short) and re.fullmatch(r"[가-힣]{3,14}", long)):
        return False
    if len(long) <= len(short) or short[0] != long[0] or short in long:
        return False
    comps = _syllable_components(long)
    if len(comps) >= 2:
        # 각 음절이 순서대로 서로 다른 구성 단어의 첫 음절과 맞는지 (구성 단어 건너뛰기 허용)
        i = 0
        for comp in comps:
            if i < len(short) and comp[0] == short[i]:
                i += 1
        if i == len(short):
            return True
    # 구성 단어로 못 나누면: 첫 음절 일치 + 순서대로 포함 + 길이 비율
    it = iter(long)
    return all(ch in it for ch in short) and len(long) <= 4 * len(short)


def pattern_candidates(texts: list[str], vocab: set[str]) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """정의 문형 → (바로 채택할 쌍, 후보 쌍). 쌍은 원래 표기 (a, b)."""
    strong, cand = set(), set()
    for text in texts:
        for m in _DEF_STRONG.finditer(text):
            a, b = _clean(m.group("a")), _clean(m.group("b"))
            if a and b and norm(a) != norm(b):
                strong.add((a, b))
        for m in _DEF_PAREN.finditer(text):
            a, b = _clean(m.group("a")), _clean(m.group("b"))
            if a and b and norm(a) != norm(b) and not re.search(r"\d", b):
                cand.add((a, b))
        headings = [(h.start(), _clean(h.group(1).split()[0]) if h.group(1).split() else None) for h in _HEADING.finditer(text)]
        for sent_m in re.finditer(r"[^.!?。\n]+", text):
            sent = sent_m.group(0)
            bs = [m.group("b") for m in _DEF_CALLED.finditer(sent)] + [m.group("b") for m in _DEF_ALSO.finditer(sent)]
            if not bs:
                continue
            subjects = []
            first = next(iter(_EOJEOL.findall(sent)), None)
            if first:
                subjects.append(_clean(first))
            subjects += [_clean(m.group("a")) for m in _DEF_PAREN.finditer(sent)]
            prev_heading = next((h for pos, h in reversed(headings) if pos < sent_m.start()), None)
            subjects.append(prev_heading)
            for b in bs:
                b = _clean(b)
                for a in subjects:
                    if a and b and norm(a) != norm(b) and (a in vocab or norm(a) in vocab):
                        cand.add((a, b))
    return strong, cand


def abbreviation_candidates(terms: list[str]) -> set[tuple[str, str]]:
    by_first: dict[str, list[str]] = defaultdict(list)
    for t in terms:
        if re.fullmatch(r"[가-힣]{3,14}", t):
            by_first[t[0]].append(t)
    cand = set()
    for s in terms:
        if not re.fullmatch(r"[가-힣]{2,4}", s):
            continue
        for long in by_first.get(s[0], []):
            if is_abbreviation(s, long):
                cand.add((long, s))
    return cand


_PERSON = re.compile(r"(부지점장|지점장|센터장|본부장|부장|차장|과장|대리|계장|주임|사원|팀장|실장|선임|책임|수석|주무관|매니저|행원|고객)$")


def _cooccurrence(a: set[int], b: set[int]) -> float:
    """두 용어가 같은 청크에 함께 나오는 비율 (적은 쪽 기준). 동의어는 보통 한 기록에 함께 쓰지 않는다."""
    return len(a & b) / max(min(len(a), len(b)), 1)


def _term_vectors(terms: list[str], term_chunks: dict[str, list[int]], embeddings: np.ndarray) -> np.ndarray:
    """용어 벡터 = (용어가 나온 청크 벡터 평균 - 전체 청크 평균), 정규화.

    전체 평균을 빼지 않으면 어디에나 나오는 말(지점명, 사람 이름)과 약어가 모두 "문서 전체 평균"에 가까워져
    서로 비슷해 보인다. 공통 성분을 빼면 용어 고유의 문맥만 남는다.
    """
    center = embeddings.mean(axis=0)
    vecs = np.stack([embeddings[term_chunks[t]].mean(axis=0) - center for t in terms])
    return vecs / (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-9)


def context_candidates(term_list: list[str], term_chunks: dict[str, list[int]], embeddings: np.ndarray,
                       min_sim: float, per_term: int = 4) -> list[tuple[float, str, str]]:
    """문맥 유사 후보: 용어 고유 문맥 벡터의 코사인 유사도가 높고, 같은 청크에 함께 나오는 비율은 낮은 쌍."""
    term_list = [t for t in term_list if not _PERSON.search(t)]
    if len(term_list) < 2:
        return []
    vecs = _term_vectors(term_list, term_chunks, embeddings)
    sims = vecs @ vecs.T
    np.fill_diagonal(sims, -1)
    sets = {t: set(term_chunks[t]) for t in term_list}
    out = {}
    for i, a in enumerate(term_list):
        for j in np.argsort(-sims[i])[:per_term]:
            s = float(sims[i, j])
            if s < min_sim:
                break
            b = term_list[j]
            if norm(a) in norm(b) or norm(b) in norm(a):
                continue  # "업무시스템" ⊂ "통합업무시스템"은 질의 부분 일치로 처리
            co = _cooccurrence(sets[a], sets[b])
            if co > 0.2:
                continue  # 같은 기록에 자주 함께 나오면 다른 대상일 가능성이 큼 ("A와 B 연동")
            key = pair_key(a, b)
            out[key] = max(out.get(key, (0, a, b)), (s, a, b))
    return sorted(out.values(), reverse=True)


def relaxed_neighbor_candidates(term_list: list[str], term_chunks: dict[str, list[int]], embeddings: np.ndarray,
                                per_term: int = 8, min_sim: float = 0.2) -> list[tuple[float, str, str]]:
    """영문 약어(GW, IB)와 짧은 사내 약어(2~3음절, 예: 계정계, 인뱅)는 글자로는 정식 명칭을 알 수 없으므로
    문맥이 가장 가까운 한글 용어 몇 개를 기준을 낮춰 후보로 삼는다 (판정은 LLM)."""
    def is_short(t):
        # 영문 약어, 또는 형태소 분석기가 한 단어로 모르는 2~3음절 말(계정계, 인뱅). "오류", "잠금" 같은 일반어는 제외
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9&+\-]{1,7}", t):
            return True
        return bool(re.fullmatch(r"[가-힣]{2,3}", t)) and _morph_count(t) >= 2

    shorts = [t for t in term_list if is_short(t)]
    longs = [t for t in term_list if re.fullmatch(r"[가-힣A-Za-z0-9]{3,}", t) and re.search(r"[가-힣]", t)
             and not _PERSON.search(t)]
    if not shorts or not longs:
        return []
    sims = _term_vectors(shorts, term_chunks, embeddings) @ _term_vectors(longs, term_chunks, embeddings).T
    out = []
    for i, a in enumerate(shorts):
        for j in np.argsort(-sims[i])[:per_term + 1]:
            b = longs[j]
            if norm(a) == norm(b) or float(sims[i, j]) < min_sim:
                continue
            co = _cooccurrence(set(term_chunks[a]), set(term_chunks[b]))
            if co <= 0.2:
                out.append((float(sims[i, j]), b, a))
    return sorted(out, reverse=True)


def shared_head_candidates(terms: list[str], df: Counter, max_per_head: int = 12) -> set[tuple[str, str]]:
    """끝 단어(핵심어)가 같고 앞 수식어만 다른 복합어: 창구단말 ↔ 영업점단말, 외환계 ↔ 외환시스템 (판정은 LLM)."""
    by_head: dict[str, list[str]] = defaultdict(list)
    for t in terms:
        if not re.fullmatch(r"[가-힣]{3,14}", t):
            continue
        comps = _syllable_components(t)
        if len(comps) >= 2 and len(comps[-1]) >= 2:
            by_head[comps[-1]].append(t)
    cand = set()
    for head, ts in by_head.items():
        ts = sorted(set(ts), key=lambda t: -df.get(norm(t), 0))[:max_per_head]
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                cand.add((ts[i], ts[j]))
    return cand


# ── LLM 판정 ──────────────────────────────────────────────

VERIFY_PROMPT = """다음은 한 회사(금융기관)의 업무 문서에서 뽑은 용어 쌍입니다.
각 쌍의 두 용어가 이 회사 안에서 **같은 대상(같은 시스템·업무·상품·부서·서류 등)을 가리키는 다른 이름**(정식 명칭, 약어, 별칭, 줄임말)인지 판단하세요.
- 관련은 있지만 서로 다른 대상이면 false (예: 상위/하위 개념, 함께 쓰이는 다른 시스템, 비슷한 이름의 다른 시스템)
- 확신이 없으면 false
- 문서 속 사용 예를 근거로 판단하세요.

{pairs}

JSON 배열로만 답하세요: [{{"id": 1, "same": true}}, {{"id": 2, "same": false}}]"""


def _snippets(term: str, texts: list[str], idxs: list[int], n: int = 2, width: int = 45) -> list[str]:
    out = []
    for i in idxs[:20]:
        text = texts[i]
        pos = text.lower().find(term.lower())
        if pos < 0:
            continue
        s = text[max(0, pos - width):pos + len(term) + width].replace("\n", " ")
        out.append(s.strip())
        if len(out) >= n:
            break
    return out


def verify_pairs(pairs: list[tuple[str, str]], texts: list[str], term_chunks: dict[str, list[int]],
                 batch_size: int = 10) -> dict[tuple[str, str], bool]:
    """LLM 판정. 실패한 묶음은 결과에서 빠진다 (다음 실행에서 다시 시도)."""
    from batch.embedding import get_llm_client
    from shared.config import OPENAI_CHAT_MODEL

    client = get_llm_client()
    verdicts = {}
    for start in range(0, len(pairs), batch_size):
        chunk = pairs[start:start + batch_size]
        blocks = []
        for i, (a, b) in enumerate(chunk, start=1):
            ex_a = " / ".join(_snippets(a, texts, term_chunks.get(a, []))) or "(사용 예 없음)"
            ex_b = " / ".join(_snippets(b, texts, term_chunks.get(b, []))) or "(사용 예 없음)"
            blocks.append(f'{i}. A="{a}" / B="{b}"\n   A 사용 예: {ex_a}\n   B 사용 예: {ex_b}')
        try:
            resp = client.chat.completions.create(
                # 추론형 모델이 <think>에 토큰을 쓰고도 답이 잘리지 않도록 넉넉하게
                model=OPENAI_CHAT_MODEL, temperature=0, max_tokens=2048,
                messages=[{"role": "user", "content": VERIFY_PROMPT.format(pairs="\n".join(blocks))}],
            )
            items = parse_llm_items(resp.choices[0].message.content or "")
            for item in items:
                idx = int(item.get("id", 0)) - 1
                if 0 <= idx < len(chunk):
                    verdicts[chunk[idx]] = bool(item.get("same"))
        except Exception as e:
            logger.warning(f"용어 동의어 판정 LLM 호출 실패 ({len(chunk)}쌍, 다음 실행에서 재시도): {type(e).__name__}: {str(e)[:150]}")
            if "429" in str(e) or "quota" in str(e).lower():
                logger.warning("LLM 호출 한도 초과 → 남은 후보는 다음 실행에서 판정합니다.")
                break
    return verdicts


# ── 그룹 구성 ─────────────────────────────────────────────


def build_groups(edges: list[tuple[str, str, str]], manual: list[list[str]], blocked: set[tuple[str, str]],
                 df: Counter, display: dict[str, str], max_size: int) -> list[dict]:
    """edges: (a, b, source). 관리자 그룹 → 정의 → LLM 순으로 합친다."""
    parent: dict[str, str] = {}
    members: dict[str, set[str]] = {}

    def find(x):
        parent.setdefault(x, x)
        members.setdefault(x, {x})
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b, force=False) -> bool:
        ra, rb = find(a), find(b)
        if ra == rb:
            return True
        merged = members[ra] | members[rb]
        if not force:
            if len(merged) > max_size:
                return False
            if any(pair_key(x, y) in blocked for x in members[ra] for y in members[rb]):
                return False
        parent[rb] = ra
        members[ra] = merged
        return True

    sources: dict[str, str] = {}
    manual_canonical: set[str] = set()
    for terms in manual:
        ns = [norm(t) for t in terms]
        for t in terms:
            display.setdefault(norm(t), t)
        for n in ns[1:]:
            union(ns[0], n, force=True)
        manual_canonical.add(ns[0])
        for n in ns:
            sources[n] = "manual"
    # 근거가 강한 출처부터 합치고, 용어의 출처는 처음 붙은(가장 강한) 것을 유지한다
    priority = {"manual": 0, "definition": 1, "llm": 2}
    for a, b, src in sorted(edges, key=lambda e: priority.get(e[2], 9)):
        na, nb = norm(a), norm(b)
        if pair_key(a, b) not in blocked and union(na, nb):
            for n in (na, nb):
                sources.setdefault(n, src)

    groups = []
    for root, ms in members.items():
        if parent.get(root, root) != root or len(ms) < 2:
            continue
        canon = next((n for n in ms if n in manual_canonical), None) or max(ms, key=lambda n: (df.get(n, 0), len(n)))
        source = min((sources.get(n, "llm") for n in ms), key=lambda x: priority.get(x, 9))
        terms = sorted((display.get(n, n) for n in ms), key=lambda t: (norm(t) != canon, -df.get(norm(t), 0)))
        groups.append({"terms": terms, "canonical": display.get(canon, canon), "source": source})
    return groups


# ── 진입점 ────────────────────────────────────────────────


def discover(chroma, conn, verify: bool = True, log=print) -> dict:
    """전체 청크에서 동의어 그룹을 다시 계산해 term_alias에 저장한다. 통계 dict 반환."""
    texts, pages = [], []
    for batch in chroma.iter_all(include=["documents", "embeddings"]):
        texts += batch["documents"]
        pages.append(np.asarray(batch["embeddings"], dtype=np.float32))
    manual, blocked = parse_manual(SYNONYMS_PATH)
    if not texts:
        save_groups(conn, build_groups([], manual, blocked, Counter(), {}, TERM_MAX_GROUP_SIZE))
        return {"groups": 0, "verified": 0, "pending": 0}

    # 1) 용어 사전
    term_chunks: dict[str, list[int]] = defaultdict(list)
    forms: dict[str, Counter] = defaultdict(Counter)
    for i, text in enumerate(texts):
        for t in chunk_terms(text):
            n = norm(t)
            term_chunks[n].append(i)
            forms[n][t] += 1
    df = Counter({n: len(v) for n, v in term_chunks.items()})
    display = {n: c.most_common(1)[0][0] for n, c in forms.items()}
    total = len(texts)
    generic = {n for n, c in df.items() if c > max(0.15 * total, 20)}  # 너무 흔한 말(문의, 안내 등)은 제외
    vocab = {n for n in df if n not in generic}
    chunks_by_display = {display[n]: idxs for n, idxs in term_chunks.items()}

    # 2) 후보 쌍
    strong, cand_pattern = pattern_candidates(texts, {display[n] for n in vocab} | vocab)
    cand_abbr = abbreviation_candidates([display[n] for n in vocab])
    ctx_terms = [n for n, _ in df.most_common() if n in vocab and df[n] >= 2][:TERM_MAX_TERMS]
    emb = np.vstack(pages)
    ctx_display = [display[n] for n in ctx_terms]
    ctx_chunks = {display[n]: term_chunks[n] for n in ctx_terms}
    cand_ctx = context_candidates(ctx_display, ctx_chunks, emb, TERM_CONTEXT_MIN_SIM)
    cand_relaxed = relaxed_neighbor_candidates(ctx_display, ctx_chunks, emb)
    cand_head = shared_head_candidates(ctx_display, df)

    # 3) LLM 판정 (캐시된 판정은 재사용)
    cached = {(r["a"], r["b"]): r["verdict"] for r in conn.execute("SELECT a, b, verdict FROM term_pair")}
    ordered: list[tuple[str, str]] = []
    seen = set()
    # 근거가 강한 후보부터 (정의 문형 → 약어 규칙 → 문맥 유사 → 약어의 문맥 이웃 → 같은 핵심어)
    for a, b in (list(cand_pattern) + sorted(cand_abbr) + [(a, b) for _, a, b in cand_ctx]
                 + [(a, b) for _, a, b in cand_relaxed] + sorted(cand_head)):
        k = pair_key(a, b)
        if k in seen or k in blocked or (a, b) in strong or (b, a) in strong:
            continue
        seen.add(k)
        ordered.append((a, b))
    todo = [p for p in ordered if pair_key(*p) not in cached][:TERM_VERIFY_MAX] if verify else []
    verdicts = verify_pairs(todo, texts, chunks_by_display) if todo else {}
    with conn:
        conn.executemany("INSERT OR REPLACE INTO term_pair (a, b, verdict, source) VALUES (?, ?, ?, 'llm')",
                         [(*pair_key(a, b), int(v)) for (a, b), v in verdicts.items()])
    for (a, b), v in verdicts.items():
        cached[pair_key(a, b)] = int(v)

    # 4) 그룹
    edges = [(a, b, "definition") for a, b in strong]
    edges += [(a, b, "llm") for a, b in ordered if cached.get(pair_key(a, b)) == 1]
    groups = build_groups(edges, manual, blocked, df, display, TERM_MAX_GROUP_SIZE)
    save_groups(conn, groups)
    pending = sum(1 for p in ordered if pair_key(*p) not in cached)
    stats = {"groups": len(groups), "terms": len(vocab), "candidates": len(ordered) + len(strong),
             "definition": len(strong), "verified": len(verdicts), "accepted": sum(verdicts.values()), "pending": pending}
    log(f"용어 그룹 {stats['groups']}개 (용어 {stats['terms']}, 후보 쌍 {stats['candidates']}, "
        f"이번 LLM 판정 {stats['verified']}쌍 중 동의어 {stats['accepted']}, 남은 후보 {pending})")
    return stats
