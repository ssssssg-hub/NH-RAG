"""한국어 키워드 검색 - Kiwi 형태소 토큰화 + BM25.

- 배치: 청크를 토큰화해 SQLite chunk_tokens 테이블에 저장한다 (문서 메타와 같은 트랜잭션).
- 서버: chunk_tokens를 읽어 메모리 역색인 BM25를 만들고, 배치 완료가 감지되면 다시 적재한다.
- 질의 키워드: 같은 토크나이저로 명사/외국어/숫자를 뽑아 Graph 검색 시작점으로 쓴다 (LLM 호출 없음).

kiwipiepy가 설치되어 있지 않으면 정규식 기반 간이 토크나이저로 자동 폴백한다.
"""

import logging
import math
import os
import re
import threading
from collections import Counter, defaultdict

from shared.config import USER_DICT_PATH

logger = logging.getLogger(__name__)

# ── 토크나이저 ────────────────────────────────────────────

_NOUN_TAGS = {"NNG", "NNP", "SL", "SH", "SN", "XR"}
_STEM_TAGS = ("VV", "VA")
_kiwi = None
_kiwi_lock = threading.Lock()
_kiwi_failed = False

# 간이 토크나이저용 조사/어미 (긴 것부터 제거)
_JOSA = sorted(
    ["으로써", "으로서", "에게서", "까지", "부터", "에서", "에게", "으로", "이나", "이며", "라고", "처럼", "보다",
     "하고", "와", "과", "은", "는", "이", "가", "을", "를", "의", "에", "도", "만", "로", "랑", "나"],
    key=len, reverse=True,
)
_SIMPLE_TOKEN = re.compile(r"[가-힣]+|[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)?")


def _get_kiwi():
    global _kiwi, _kiwi_failed
    if _kiwi is not None or _kiwi_failed:
        return _kiwi
    with _kiwi_lock:
        if _kiwi is not None or _kiwi_failed:
            return _kiwi
        try:
            from kiwipiepy import Kiwi

            kiwi = Kiwi()
            if USER_DICT_PATH and os.path.exists(USER_DICT_PATH):
                added = kiwi.load_user_dictionary(USER_DICT_PATH)
                logger.info(f"Kiwi 사용자 사전 로드: {USER_DICT_PATH} ({added}개)")
            _kiwi = kiwi
            logger.info("Kiwi 형태소 분석기 로드 완료")
        except Exception as e:
            _kiwi_failed = True
            logger.warning(f"kiwipiepy를 사용할 수 없어 간이 토크나이저로 동작합니다: {e}")
    return _kiwi


# 색인 토큰 규칙 버전. 바뀌면 배치 --full로 키워드 색인을 다시 만들어야 한다 (서버가 불일치를 안내)
_TOKEN_SCHEME = "bigram1"


def tokenizer_name() -> str:
    return ("kiwi" if _get_kiwi() is not None else "simple") + "+" + _TOKEN_SCHEME


_HANGUL_RUN = re.compile(r"[가-힣]{2,}")


def _bigrams(text: str) -> list[str]:
    """한글 어절의 음절 2-gram ("#잠김", "#문의").

    형태소 분석은 문맥에 따라 같은 말을 다르게 자른다 (질문 "잠김" → 잠기다, 기록 "잠김 문의" → 잠김 + 문 + 의).
    음절 2-gram을 함께 색인하면 이런 흔들림이 있어도 같은 표기가 맞아 키워드 검색이 안정된다.
    "#" 접두어로 형태소 토큰과 구분한다.
    """
    grams = []
    for word in _HANGUL_RUN.findall(text):
        grams.extend("#" + word[i:i + 2] for i in range(len(word) - 1))
    return grams


def _simple_tokens(text: str) -> list[str]:
    tokens = []
    for tok in _SIMPLE_TOKEN.findall(text):
        tok = tok.lower()
        if "가" <= tok[0] <= "힣" and len(tok) > 2:
            for josa in _JOSA:
                if tok.endswith(josa) and len(tok) - len(josa) >= 2:
                    tok = tok[: -len(josa)]
                    break
        tokens.append(tok)
    return tokens


_tokenize_lock = threading.Lock()


def kiwi_morphs(text: str) -> list | None:
    """공유 Kiwi 인스턴스로 형태소 분석 (스레드 안전). Kiwi를 쓸 수 없으면 None."""
    kiwi = _get_kiwi()
    if kiwi is None:
        return None
    # 동시 요청에서 같은 Kiwi 인스턴스를 공유하므로 보수적으로 직렬화한다 (질의 1건 분석은 수 ms)
    with _tokenize_lock:
        return kiwi.tokenize(text)


def _kiwi_tokens(text: str, nouns_only: bool) -> list[str]:
    morphs = kiwi_morphs(text) or []
    tokens: list[str] = []
    run: list[str] = []  # 연속된 명사 (복합명사 생성용: "인사"+"팀" → "인사팀")

    def flush():
        if len(run) >= 2:
            tokens.append("".join(run))
        run.clear()

    for t in morphs:
        tag = t.tag
        form = t.form.lower()
        if tag in _NOUN_TAGS:
            tokens.append(form)
            if tag in ("NNG", "NNP", "XR"):
                run.append(form)
            else:
                flush()
            continue
        flush()
        if not nouns_only and tag.startswith(_STEM_TAGS):
            tokens.append(form + "다")
    flush()
    return tokens


def tokenize(text: str) -> list[str]:
    """BM25 색인/검색용 토큰 (명사, 복합명사, 외국어, 숫자, 용언 원형 + 한글 음절 2-gram)."""
    if not text:
        return []
    if _get_kiwi() is not None:
        try:
            return _kiwi_tokens(text, nouns_only=False) + _bigrams(text)
        except Exception as e:
            logger.warning(f"Kiwi 토큰화 실패, 간이 토크나이저 사용: {e}")
    return _simple_tokens(text) + _bigrams(text)


# 질문 의도 표현: 질문에는 거의 항상 들어가지만 찾는 대상을 가리키지 않는 말.
# 문서 쪽에서는 내용어일 수 있으므로("출금 처리되었다는 문의") 질의 토큰에서만 뺀다.
_QUERY_STOP_WORDS = (
    "문의", "처리", "방법", "어떻게", "어떡해", "보통", "알려", "알려줘", "알려주세요", "관련", "내용", "경우", "무엇", "뭐야",
    "뭐", "어떤", "좀", "대해", "대한", "있어", "있나요", "있었어", "했어", "하나요", "해야", "하면", "되나요", "주세요", "궁금",
)
_QUERY_STOP_MORPHS = {"문의", "처리", "방법", "어떻다", "보통", "알리다", "주다", "관련", "내용", "경우", "무엇", "뭐",
                      "어떤", "있다", "하다", "되다", "대하다", "궁금", "궁금하다", "것", "수", "좀"}
_QUERY_STOP_BIGRAMS = {g for w in _QUERY_STOP_WORDS for g in _bigrams(w)}


def query_tokens(query: str) -> list[str]:
    """BM25 질의 토큰: 색인과 같은 규칙으로 토큰화한 뒤 질문 의도 표현을 뺀다 (핵심어가 하나도 안 남으면 그대로)."""
    tokens = tokenize(query)
    # 의도 표현으로 시작하는 어절("문의는", "처리해", "알려줘")은 음절 2-gram에서도 통째로 뺀다
    content_words = [w for w in query.split() if not w.startswith(_QUERY_STOP_WORDS)]
    allowed_bigrams = set(_bigrams(" ".join(content_words))) - _QUERY_STOP_BIGRAMS
    kept = [t for t in tokens
            if (t in allowed_bigrams if t.startswith("#") else t not in _QUERY_STOP_MORPHS)]
    return kept or tokens


def extract_keywords(query: str, max_keywords: int = 8) -> list[str]:
    """질의에서 Graph 검색용 키워드(명사/복합명사/외국어)를 뽑는다. 긴(구체적인) 키워드 우선."""
    if _get_kiwi() is not None:
        try:
            tokens = _kiwi_tokens(query, nouns_only=True)
        except Exception:
            tokens = _simple_tokens(query)
    else:
        tokens = _simple_tokens(query)
    uniq = [t for t in dict.fromkeys(tokens) if not t.isdigit()]
    uniq.sort(key=len, reverse=True)
    return uniq[:max_keywords]


# ── BM25 ──────────────────────────────────────────────────


class BM25Index:
    """메모리 역색인 BM25 (Okapi).

    포스팅을 numpy 배열로 보관하고 점수를 배열 연산으로 계산한다. 흔한 토큰(음절 2-gram "#문의" 등)은
    거의 모든 청크에 들어 있어 순수 Python 반복으로는 수만 청크에서 요청당 수백 ms 동안 GIL을 잡아
    다른 요청까지 멈추게 하므로, 배열 연산으로 수 ms 안에 끝낸다.
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.chunk_ids: list[str] = []
        self.doc_ids: list[str] = []
        self.postings: dict[str, tuple] = {}
        self._norm = None  # 청크별 k1 * (1 - b + b * dl / avgdl)

    def build(self, rows) -> "BM25Index":
        """rows: (chunk_id, doc_id, tokens_str) 반복자. tokens_str은 공백 구분 토큰."""
        import numpy as np

        tmp: dict[str, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
        doc_len = []
        for chunk_id, doc_id, tokens_str in rows:
            tokens = tokens_str.split() if tokens_str else []
            idx = len(self.chunk_ids)
            self.chunk_ids.append(chunk_id)
            self.doc_ids.append(doc_id)
            doc_len.append(len(tokens))
            for term, tf in Counter(tokens).items():
                ids, tfs = tmp[term]
                ids.append(idx)
                tfs.append(tf)
        self.postings = {t: (np.asarray(ids, dtype=np.int32), np.asarray(tfs, dtype=np.float32)) for t, (ids, tfs) in tmp.items()}
        dl = np.asarray(doc_len, dtype=np.float32)
        avgdl = float(dl.mean()) if len(dl) else 0.0
        self._norm = self.k1 * (1 - self.b + self.b * dl / (avgdl or 1))
        return self

    def __len__(self):
        return len(self.chunk_ids)

    def search(self, query_tokens: list[str], top_k: int = 20) -> list[tuple[str, str, float]]:
        """Returns: [(chunk_id, doc_id, score)] 점수 내림차순."""
        import numpy as np

        if not self.chunk_ids or not query_tokens:
            return []
        n = len(self.chunk_ids)
        scores = np.zeros(n, dtype=np.float32)
        for term in set(query_tokens):
            posting = self.postings.get(term)
            if posting is None:
                continue
            ids, tfs = posting
            df = len(ids)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            scores[ids] += idf * tfs * (self.k1 + 1) / (tfs + self._norm[ids])
        hit = np.flatnonzero(scores > 0)
        if not len(hit):
            return []
        if len(hit) > top_k:
            hit = hit[np.argpartition(-scores[hit], top_k - 1)[:top_k]]
        hit = hit[np.lexsort((hit, -scores[hit]))]  # 점수 내림차순, 동점은 색인 순서 (결정적)
        return [(self.chunk_ids[i], self.doc_ids[i], float(scores[i])) for i in hit]


class KeywordSearcher:
    """SQLite chunk_tokens에서 BM25 색인을 적재/재적재하는 스레드 안전 래퍼."""

    def __init__(self, load_rows):
        """load_rows: () -> iterable[(chunk_id, doc_id, tokens_str)]"""
        self._load_rows = load_rows
        self._index = BM25Index()
        self._lock = threading.Lock()

    def reload(self) -> int:
        try:
            index = BM25Index().build(self._load_rows())
        except Exception as e:
            logger.warning(f"키워드 색인 적재 실패 (BM25 비활성): {e}")
            return len(self._index)
        with self._lock:
            self._index = index
        logger.info(f"키워드 색인 적재: {len(index)}개 청크 (tokenizer={tokenizer_name()})")
        return len(index)

    def search(self, query: str, top_k: int = 20, min_ratio: float = 0.0) -> list[tuple[str, str, float]]:
        """min_ratio: 1위 점수 대비 이 비율 미만인 결과 제외 (흔한 단어 하나만 겹친 문서 제거)."""
        with self._lock:
            index = self._index
        hits = index.search(query_tokens(query), top_k)
        if hits and min_ratio > 0:
            cutoff = hits[0][2] * min_ratio
            hits = [h for h in hits if h[2] >= cutoff]
        return hits
