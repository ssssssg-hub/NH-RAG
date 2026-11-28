"""사내 용어 동의어 사전 (용어 그래프).

같은 대상을 부르는 여러 이름(정식 명칭, 약어, 별칭: 예) 통합업무시스템 = 계정계 = 통업시)을 한 그룹으로 묶는다.
임베딩 모델은 사내에서만 쓰는 약어/별칭을 학습한 적이 없어 의미가 가깝게 잡히지 않고, 키워드 검색은 글자가 달라 못 찾는다.
그래서 배치가 문서에서 동의어 그룹을 자동으로 만들고(batch/term_discovery.py), 검색 시 질문 속 용어를 그룹의 다른 이름으로
확장해 Vector/BM25/Graph를 함께 검색한다.

그룹 출처 (우선순위 순)
- manual: 관리자 사전 models/synonyms.txt (자동 결과보다 우선, 잘못 묶인 쌍 차단 가능)
- definition: 문서 속 명시적 정의 ("통합업무시스템(이하 통업시)")
- llm: 후보 쌍(정의 문형/약어 규칙/문맥 유사)을 사내 LLM이 "같은 대상"이라고 판정한 것

관리자 사전 형식 (UTF-8, # 주석):
  통합업무시스템 = 계정계 = 통업시      ← 같은 대상 (첫 번째가 대표 이름)
  인터넷뱅킹, 인뱅, IB                  ← 쉼표도 가능
  계정계 != 정보계                       ← 자동으로 묶이지 않게 차단
"""

import logging
import os
import re
import sqlite3

from shared.text import contains_term, is_ascii_term, normalize_text

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS term_alias (
    term TEXT PRIMARY KEY,
    norm TEXT NOT NULL,
    group_id INTEGER NOT NULL,
    canonical TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_term_alias_group ON term_alias(group_id);
CREATE TABLE IF NOT EXISTS term_pair (
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    verdict INTEGER NOT NULL,
    source TEXT,
    PRIMARY KEY (a, b)
);
"""



def init_schema(conn: sqlite3.Connection):
    conn.executescript(SCHEMA)
    conn.commit()


norm = normalize_text  # 용어 비교 키 (공통 규칙)


def pair_key(a: str, b: str) -> tuple[str, str]:
    na, nb = norm(a), norm(b)
    return (na, nb) if na <= nb else (nb, na)


# ── 관리자 사전 ───────────────────────────────────────────


def parse_manual(path: str | None) -> tuple[list[list[str]], set[tuple[str, str]]]:
    """관리자 사전 → (그룹 목록, 차단 쌍)."""
    groups, blocked = [], set()
    if not path or not os.path.exists(path):
        return groups, blocked
    for enc in ("utf-8-sig", "cp949"):
        try:
            with open(path, encoding=enc) as f:
                lines = f.read().splitlines()
            break
        except UnicodeDecodeError:
            continue
    else:
        logger.warning(f"동의어 사전 인코딩을 읽을 수 없습니다: {path}")
        return groups, blocked
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "!=" in line:
            a, b = (p.strip() for p in line.split("!=", 1))
            if a and b:
                blocked.add(pair_key(a, b))
            continue
        terms = [t.strip() for t in re.split(r"[=,]", line) if t.strip()]
        if len(terms) >= 2:
            groups.append(list(dict.fromkeys(terms)))
    return groups, blocked


def manual_signature(path: str | None) -> str:
    try:
        st = os.stat(path) if path else None
        return f"{st.st_mtime_ns}:{st.st_size}" if st else ""
    except OSError:
        return ""


# ── 저장/적재 ─────────────────────────────────────────────


def save_groups(conn: sqlite3.Connection, groups: list[dict]):
    """groups: [{"terms": [...], "canonical": str, "source": str}] → term_alias 전체 교체."""
    with conn:
        conn.execute("DELETE FROM term_alias")
        rows = []
        for gid, g in enumerate(groups, start=1):
            for t in g["terms"]:
                rows.append((t, norm(t), gid, g["canonical"], g["source"]))
        conn.executemany("INSERT OR REPLACE INTO term_alias (term, norm, group_id, canonical, source) VALUES (?, ?, ?, ?, ?)", rows)


def load_groups(conn: sqlite3.Connection) -> list[dict]:
    try:
        rows = conn.execute("SELECT term, group_id, canonical, source FROM term_alias ORDER BY group_id").fetchall()
    except sqlite3.OperationalError:
        return []
    groups: dict[int, dict] = {}
    for r in rows:
        g = groups.setdefault(r["group_id"], {"terms": [], "canonical": r["canonical"], "source": r["source"]})
        g["terms"].append(r["term"])
    for g in groups.values():
        g["terms"].sort(key=lambda t: (t != g["canonical"], -len(t)))
    return list(groups.values())


# ── 질의 확장 ─────────────────────────────────────────────


class TermDictionary:
    """동의어 그룹으로 질문 속 용어를 찾아 다른 이름을 돌려준다."""

    def __init__(self, groups: list[dict] | None = None):
        self.groups = groups or []
        self._by_norm: dict[str, int] = {}
        self._display_by_norm: dict[str, str] = {}
        for i, g in enumerate(self.groups):
            for t in g["terms"]:
                if len(norm(t)) >= 2:
                    self._by_norm.setdefault(norm(t), i)
                    self._display_by_norm.setdefault(norm(t), t)
        # 긴 이름부터 찾는다 ("통합업무시스템"이 "업무시스템"보다 먼저)
        self._ordered = sorted(self._by_norm, key=len, reverse=True)

    def __len__(self):
        return len(self.groups)

    @classmethod
    def load(cls, conn: sqlite3.Connection, manual_path: str | None = None) -> "TermDictionary":
        groups = load_groups(conn)
        # 관리자 사전은 배치를 돌리지 않아도 바로 반영 (DB의 자동 그룹과 겹치면 합친다)
        manual, _ = parse_manual(manual_path)
        if manual:
            groups = merge_manual(groups, manual)
        return cls(groups)

    def expand(self, query: str, partial_min_len: int = 4) -> list[dict]:
        """질문 속 용어 → [{"term": 질문에 쓴 말, "canonical": 대표 이름, "aliases": [그룹의 다른 이름들]}]"""
        if not self._by_norm or not query:
            return []
        qn = norm(query)
        used = [False] * len(qn)
        found: dict[int, str] = {}

        def take(start: int, length: int) -> bool:
            if any(used[start:start + length]):
                return False
            for i in range(start, start + length):
                used[i] = True
            return True

        for tn in self._ordered:
            gi = self._by_norm[tn]
            if gi in found:
                continue
            # 영문 약어(IB, GW)는 단어 경계에서만 ("ib"가 "library" 안에서 잡히지 않게)
            if is_ascii_term(tn) and not contains_term(qn, tn):
                continue
            pos = qn.find(tn)
            if pos >= 0 and take(pos, len(tn)):
                found[gi] = self._display_by_norm.get(tn, tn)

        # 부분 일치: 질문의 긴 명사가 한 그룹의 이름 안에만 들어 있으면 ("업무시스템" ⊂ "통합업무시스템")
        for word in re.findall(r"[가-힣A-Za-z0-9]{%d,}" % partial_min_len, query):
            wn = norm(_strip_josa(word))
            if len(wn) < partial_min_len or wn in self._by_norm:
                continue
            start = qn.find(wn)
            if start >= 0 and any(used[start:start + len(wn)]):
                continue
            hits = {self._by_norm[t] for t in self._ordered if wn in t and len(wn) / len(t) >= 0.6}
            if len(hits) == 1:
                gi = hits.pop()
                if gi not in found:
                    found[gi] = _strip_josa(word)

        out = []
        for gi, term in found.items():
            g = self.groups[gi]
            aliases = [t for t in g["terms"] if norm(t) != norm(term)]
            out.append({"term": term, "canonical": g["canonical"], "aliases": aliases})
        return out


_JOSA_TAIL = re.compile(r"(으로서|으로써|에서는|에서도|이라고도|라고도|이라고|라고|으로|에서|에게|까지|부터|처럼|보다|이나|에는|에도|"
                        r"은|는|이|가|을|를|의|에|도|만|로|와|과|랑)$")


def _strip_josa(word: str) -> str:
    stripped = _JOSA_TAIL.sub("", word)
    return stripped if len(stripped) >= 2 else word


def merge_manual(groups: list[dict], manual: list[list[str]]) -> list[dict]:
    """관리자 그룹을 자동 그룹에 반영: 겹치는 자동 그룹은 합치고 대표 이름은 관리자 사전의 첫 단어."""
    result = [dict(g, terms=list(g["terms"])) for g in groups]
    for terms in manual:
        norms = {norm(t) for t in terms}
        overlap = [g for g in result if norms & {norm(t) for t in g["terms"]}]
        merged = list(terms)
        for g in overlap:
            merged += [t for t in g["terms"] if norm(t) not in {norm(m) for m in merged}]
            result.remove(g)
        result.append({"terms": merged, "canonical": terms[0], "source": "manual"})
    return result


def describe_for_prompt(expansions: list[dict]) -> str:
    """LLM에 줄 용어 안내 (질문 속 말이 문서에서는 다른 이름으로 쓰였을 수 있음)."""
    if not expansions:
        return ""
    lines = [f"- 질문의 '{e['term']}'은(는) 사내에서 {', '.join(repr(a) for a in e['aliases'])}(으)로도 불립니다."
             for e in expansions if e["aliases"]]
    return "[용어 안내]\n" + "\n".join(lines) if lines else ""
