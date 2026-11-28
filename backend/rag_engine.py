"""RAG 검색 엔진 - Vector + BM25 + Graph 하이브리드 검색 및 LLM 스트리밍.

검색 흐름:
1. (멀티턴 시) 대화 이력 기반 query rewriting → 자립적 검색 질의 생성 (LLM)
2. 아래 3개 검색을 병렬 수행 (BR-B03)
   - Vector: 질의 임베딩 → ChromaDB 코사인 유사도 (후보 N개)
   - BM25: Kiwi 형태소 토큰 → 메모리 역색인 BM25 (후보 N개)
   - Graph: Kiwi 명사 키워드(또는 LLM) → SQLite 그래프 1-hop 관계 → 관련 문서
3. RRF(k=60)로 결합해 상위 청크를 컨텍스트로 구성 (Graph 문서의 청크가 후보에 없으면 보충)
4. 컨텍스트 + 대화 이력 → LLM 비동기 스트리밍 응답
"""

import logging
from contextlib import contextmanager
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncGenerator

from openai import APIStatusError, APITimeoutError, AsyncOpenAI, OpenAI, RateLimitError
from pydantic import BaseModel

from shared.config import (
    BM25_MIN_RATIO,
    CONTEXT_CHAR_BUDGET,
    CONTEXT_MAX_CHUNKS,
    DISTANCE_MARGIN,
    FILTER_MARGIN,
    ENABLE_BM25,
    ENABLE_GRAPH,
    GRAPH_PARTIAL_MIN_LEN,
    ENABLE_VECTOR,
    GEN_MAX_TOKENS,
    GEN_TEMPERATURE,
    GRAPH_SEARCH_TOP_K,
    HISTORY_CHAR_BUDGET,
    HISTORY_MAX_TURNS,
    LLM_AUX_TIMEOUT,
    LLM_STREAM_MAX_RETRIES,
    LLM_STREAM_TIMEOUT,
    MAX_DISTANCE,
    OPENAI_API_BASE,
    OPENAI_API_KEY,
    OPENAI_CHAT_MODEL,
    QUERY_KEYWORDS_MODE,
    REWRITE_MODE,
    RRF_K,
    SEARCH_CANDIDATES,
    SQLITE_DB_PATH,
    SYNONYMS_PATH,
    TERM_QUERY_VARIANTS,
    VECTOR_SEARCH_TOP_K,
    DATA_VERSION_CHECK_INTERVAL,
)
from shared.db import ChromaRepository, SQLiteRepository
from shared.embeddings import embed_text, embed_texts, model_signature
from shared.graph_store import GraphRepository
from shared.keyword_search import KeywordSearcher, _simple_tokens, extract_keywords, tokenizer_name
from shared.aggregate import aggregate, describe_aggregate, detect_intent
from shared.exact_search import ExactMatcher, describe_exact, exact_targets
from shared.graph_store import connect as sqlite_connect
from shared.llm_text import ThinkFilter, parse_llm_json, strip_reasoning
from shared.records import query_filters
from shared.terms import TermDictionary, describe_for_prompt, manual_signature
from shared.text import contains_term, normalize_text

logger = logging.getLogger(__name__)

# 답변 형식 지침: 결론 먼저, 짧은 문단, 과도한 제목/중첩 금지, 근거는 문장 끝 [문서 n]으로만 표기
_CITE_RULE = ('- 근거 표기는 해당 문장 끝에 [문서 n] 형태로만 붙이세요. "(참조: …)", "자세한 내용은 문서 n 참조" 같은 문구나 '
              '파일명 반복은 쓰지 마세요.\n'
              '- 같은 문서에 근거한 내용이 연달아 나오면(목록 항목 여러 개 등) 줄마다 붙이지 말고 그 문단이나 목록 끝에 한 번만 표기하세요.')
_FORMAT_RULES = f"""[답변 형식]
- 첫 문장에서 질문에 대한 핵심 답(결론)을 바로 말하세요. 질문을 되풀이하거나 "~에 대해 설명드리겠습니다" 같은 서두는 쓰지 마세요.
- 짧은 질문에는 2~4문장으로 답하세요. 내용이 많을 때만 목록이나 소제목을 쓰세요.
- 소제목은 내용이 3개 이상 구역으로 나뉠 때만 ### 한 단계로 쓰고, 그 아래에 또 소제목(볼드 단락 포함)을 만들지 마세요.
- 절차는 번호 목록(1. 2. 3.), 나열은 글머리 목록(-)을 쓰고, 목록은 2단계까지만 중첩하세요.
- 여러 항목을 기준별로 비교할 때는 표를 쓰세요.
- 명령어, 설정값, 코드만 코드블록(```)에 넣으세요.
{_CITE_RULE}
- 마지막에 답변 내용을 다시 요약하거나 "도움이 되셨길 바랍니다" 같은 맺음말을 붙이지 마세요."""

SYSTEM_PROMPT = f"""당신은 사내 지식 문서를 기반으로 답변하는 AI 어시스턴트입니다.
- 아래 [참조 문서]의 내용을 근거로 정확하게 한국어로 답변하세요.
- 참조 문서에 없는 내용은 추측하지 말고 "제공된 문서에서 관련 정보를 찾을 수 없습니다"라고 답변하세요.
- 인사나 감사 표현에는 짧고 자연스럽게 응답하세요.
- 라벨에 "기록"이 붙은 참조 문서는 개별 문의·조치 사례입니다. 질문과 관련된 사례만 골라 쓰세요.
  - 비슷한 사례가 여러 건이면 공통 조치 방법을 먼저 정리하고, 조치가 다른 사례는 날짜·지점과 함께 덧붙이세요.
  - 특정 사례를 물으면 해당 기록의 날짜·지점·문의 내용·조치 내용을 그대로 알려주세요.
  - 건수·순위·목록은 [집계 결과]가 있으면 그 숫자와 목록을 그대로 쓰세요 (전체 기록을 직접 센 값).
    [집계 결과]가 없을 때 건수를 말해야 하면 "검색된 기록 기준"임을 밝히세요.
- [정확 일치 검색]에서 "찾을 수 없습니다"라고 한 코드·번호·문구는 문서에 없는 것이니 내용을 지어내지 마세요.

{_FORMAT_RULES}"""

NO_CONTEXT_PROMPT = f"""당신은 사내 지식 문서를 기반으로 답변하는 AI 어시스턴트입니다.
이번 질문과 관련된 사내 문서를 찾지 못했습니다.
- 인사나 감사 표현에는 짧고 자연스럽게 응답하세요.
- 그 외 질문은 먼저 "사내 문서에서 관련 내용을 찾지 못했습니다"라고 밝힌 뒤, 일반적인 지식으로 답할 수 있는 범위에서만 답변하세요.
- 사내 규정, 수치, 절차, 담당자 등 회사 고유 정보는 절대 추측하지 마세요.

{_FORMAT_RULES.replace(_CITE_RULE, "- 참조 문서가 없으므로 [문서 n] 같은 근거 표기는 쓰지 마세요.")}"""

# 인사·감사·맞장구 같은 잡담: 문서 검색 없이 바로 답한다 (불필요한 "관련 문서 없음" 안내 방지)
_SMALL_TALK = re.compile(
    r"^\s*(안녕(하세요|하십니까)?|하이|헬로|hi|hello|반가워(요)?|반갑습니다|고마워(요)?|감사(합니다|해요)?|땡큐|thanks?|thank you|"
    r"수고(하셨습니다|했어|하세요)?|좋아(요)?|알겠(어|습니다|어요)|오케이|ok|okay|ㅇㅋ|넵|네|응|ㅎㅎ+|ㅋㅋ+)"
    r"[\s!.~?ㅎㅋ^]*$",
    re.I,
)


def is_small_talk(query: str) -> bool:
    return bool(_SMALL_TALK.match(query or ""))


# 조건 검색(질문 속 날짜/지점과 일치하는 기록) 순위의 RRF 가중치
FILTER_WEIGHT = 3.0


class Source(BaseModel):
    file_name: str
    excerpt: str
    index: int = 0
    doc_id: str = ""
    page: int | None = None
    hits: int = 1  # 이 문서에서 컨텍스트에 들어간 청크(기록) 수


def _trim_history(history: list[dict], max_turns: int = HISTORY_MAX_TURNS, char_budget: int = HISTORY_CHAR_BUDGET) -> list[dict]:
    """최근 max_turns턴(2*max_turns 메시지) 중 문자 예산 안에 드는 최신 메시지만 남긴다."""
    recent = history[-max_turns * 2:]
    kept, total = [], 0
    for msg in reversed(recent):
        size = len(msg.get("content", ""))
        if kept and total + size > char_budget:
            break
        kept.append(msg)
        total += size
    kept.reverse()
    # 첫 메시지가 assistant면 대응하는 질문이 잘린 것이므로 제외
    while kept and kept[0].get("role") == "assistant":
        kept.pop(0)
    return kept


# 이전 대화를 가리키는 지시어/접속어/생략 표현. 이런 표현이 없는 자립적인 질문은 재작성(LLM 호출)을 생략한다
# - 지시 관형사(그/이/저)는 단어 경계에서만 본다 ("같이 ", "높이 " 같은 어미는 제외)
# - 접속어(그리고/그런데/또 …)는 문장 첫머리에 올 때만 앞 대화를 잇는 표현으로 본다 ("A 또는 B"는 자립적)
_CONTEXT_CUES = re.compile(
    r"(그거|그것|그건|그게|그걸|이거|이것|이건|이게|저거|저것|저건|거기|여기|"
    r"(?:^|\s)(?:그|이|저)\s|^\s*(?:그럼|그러면|그래서|그리고|그런데|근데|또|그리고요)(?:\s|$|[,?])|"
    r"위의|위에서|앞의|앞에서|해당|방금|아까|앞서|더\s?자세|자세히|구체적|다시|추가로|"
    r"나머지|다른\s?건|예외|그\s?외|마찬가지|똑같|같은\s?건|왜\s?그|어떻게\s?그)"
)


def needs_rewrite(query: str, history: list[dict] | None, mode: str = REWRITE_MODE) -> bool:
    """멀티턴 질의 재작성이 필요한지 판단한다."""
    if not history or len(history) < 2 or mode == "never":
        return False
    if mode == "always":
        return True
    q = query.strip()
    return len(q) <= 8 or bool(_CONTEXT_CUES.search(q))


def _as_keywords(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()][:8]


def _rows(results: dict | None):
    """Chroma 검색 결과 → (key, 문서, 메타, 거리). key는 청크 ID (없으면 doc_id##chunk_index)."""
    if not (results and results.get("documents") and results["documents"][0]):
        return
    docs = results["documents"][0]
    metas = (results.get("metadatas") or [[{}] * len(docs)])[0]
    dists = (results.get("distances") or [[None] * len(docs)])[0]
    ids = (results.get("ids") or [[]])[0]
    for i, doc in enumerate(docs):
        meta = (metas[i] if i < len(metas) else None) or {}
        key = ids[i] if i < len(ids) and ids[i] else f"{meta.get('doc_id', '')}##{meta.get('chunk_index', i)}"
        yield key, doc, meta, (dists[i] if i < len(dists) else None)


class _ReadWriteLock:
    """검색(읽기)은 동시에 여러 개, 데이터 재적재(쓰기)는 진행 중인 검색이 끝난 뒤 단독으로.

    배치 완료 후 Chroma 클라이언트를 다시 여는 동안 진행 중인 검색이 이전 핸들로 실패하지 않게 한다.
    쓰기가 기다리는 동안에는 새 읽기를 받지 않아 재적재가 무한정 밀리지 않는다.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer_waiting = False

    @contextmanager
    def read(self):
        with self._cond:
            while self._writer_waiting:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                self._cond.notify_all()

    @contextmanager
    def write(self):
        with self._cond:
            self._writer_waiting = True
            while self._readers:
                self._cond.wait()
        try:
            yield
        finally:
            with self._cond:
                self._writer_waiting = False
                self._cond.notify_all()


class RAGEngine:
    def __init__(self):
        self._chroma = ChromaRepository()
        self._sqlite_path = SQLITE_DB_PATH
        meta = SQLiteRepository(self._sqlite_path)  # 스키마 생성 + 초기 상태 확인
        try:
            self._embedding_problem = self._check_embedding(meta)
            self._tokenizer_problem = self._check_tokenizer(meta)
            self._data_version = meta.latest_batch_finished()
            self._terms = TermDictionary()
            self._terms_sig = None  # 첫 적재가 실패해도 maybe_reload가 다시 시도할 수 있게 미리 둔다
            self._load_terms(meta)
        finally:
            meta.close()
        self._graph = GraphRepository(self._sqlite_path)
        self._exact = ExactMatcher()
        self._keywords = KeywordSearcher(self._load_token_rows)
        self._keywords.reload()
        self._last_version_check = time.monotonic()
        self._version_lock = threading.Lock()
        self._data_lock = _ReadWriteLock()
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="rag-search")
        # 보조 호출: 실패해도 폴백이 있으므로 짧은 타임아웃, 재시도 없음
        self._aux_llm = OpenAI(base_url=OPENAI_API_BASE, api_key=OPENAI_API_KEY, timeout=LLM_AUX_TIMEOUT, max_retries=0)
        # 스트리밍: 비동기 클라이언트 (이벤트 루프를 블로킹하지 않음, NFR-BE02)
        self._llm = AsyncOpenAI(
            base_url=OPENAI_API_BASE, api_key=OPENAI_API_KEY,
            timeout=LLM_STREAM_TIMEOUT, max_retries=LLM_STREAM_MAX_RETRIES,
        )

    def close(self):
        self._graph.close()
        self._executor.shutdown(wait=False)

    # ── 상태 관리 ─────────────────────────────────────────

    def _check_tokenizer(self, meta: SQLiteRepository) -> str | None:
        stored = meta.get_tokenizer()
        if stored and stored != tokenizer_name():
            msg = (f"키워드 색인 규칙({stored})이 현재({tokenizer_name()})와 다릅니다. "
                   "배치(python -m batch.batch)를 한 번 실행하면 키워드 색인만 다시 만듭니다.")
            logger.warning(msg)
            return msg
        return None

    def _check_embedding(self, meta: SQLiteRepository) -> str | None:
        info = meta.get_embedding_info()
        signature = model_signature()
        if info and info.get("signature") != signature:
            msg = (f"벡터 DB의 임베딩 모델({info.get('signature')})과 현재 설정({signature})이 다릅니다. "
                   "`python -m batch.batch --full`로 재임베딩하기 전까지 Vector 검색을 사용하지 않습니다.")
        elif info is None and self._chroma.count() > 0:
            msg = ("벡터 DB에 임베딩 모델 정보가 없습니다(이전 버전 데이터). "
                   "`python -m batch.batch --full`로 재임베딩하기 전까지 Vector 검색을 사용하지 않습니다.")
        else:
            return None
        logger.error(msg)
        return msg

    def _load_terms(self, repo: SQLiteRepository):
        """사내 용어 동의어 그룹(배치가 만든 term_alias + 관리자 사전)을 적재한다."""
        try:
            self._terms = TermDictionary.load(repo.conn, SYNONYMS_PATH)
            self._terms_sig = manual_signature(SYNONYMS_PATH)
            logger.info(f"용어 동의어 그룹 적재: {len(self._terms)}개")
        except Exception as e:
            logger.warning(f"용어 동의어 그룹 적재 실패 (확장 없이 검색): {e}")

    def expand_terms(self, query: str) -> list[dict]:
        """질문 속 사내 용어의 다른 이름들 (화면 안내/검색 확장용)."""
        try:
            return self._terms.expand(query)
        except Exception as e:
            logger.warning(f"용어 확장 실패: {e}")
            return []

    def _load_token_rows(self):
        repo = SQLiteRepository(self._sqlite_path)
        try:
            rows = repo.iter_chunk_tokens()
        finally:
            repo.close()
        # 정확 일치 검색(grep)용 원문도 같은 시점에 적재한다
        self._exact.load([(r["chunk_id"], r["doc_id"], r["text"]) for r in rows])
        return [(r["chunk_id"], r["doc_id"], r["tokens"]) for r in rows]

    def maybe_reload(self):
        """배치 완료(batch_log 갱신)를 감지하면 키워드 색인과 벡터 DB 핸들을 다시 적재한다."""
        now = time.monotonic()
        if now - self._last_version_check < DATA_VERSION_CHECK_INTERVAL:
            return
        with self._version_lock:
            if now - self._last_version_check < DATA_VERSION_CHECK_INTERVAL:
                return
            self._last_version_check = now
            try:
                repo = SQLiteRepository(self._sqlite_path)
                try:
                    version = repo.latest_batch_finished()
                    if version == self._data_version:
                        # 관리자 사전만 바뀐 경우: 배치 없이도 바로 반영
                        if manual_signature(SYNONYMS_PATH) != self._terms_sig:
                            self._load_terms(repo)
                        return
                    logger.info(f"배치 완료 감지({version}) → 검색 데이터 재적재")
                    self._embedding_problem = self._check_embedding(repo)
                    self._tokenizer_problem = self._check_tokenizer(repo)
                    self._load_terms(repo)
                finally:
                    repo.close()
                # 키워드·정확 일치 색인은 잠금 밖에서 새로 만들어 통째로 교체한다 (만드는 동안 검색이 멈추지 않게).
                # Chroma 핸들 교체만 진행 중인 검색이 끝난 뒤 단독으로 한다.
                self._keywords.reload()
                with self._data_lock.write():
                    self._chroma.reload()
                self._data_version = version
            except Exception as e:
                logger.warning(f"검색 데이터 재적재 실패: {e}")

    def status(self) -> dict:
        """화면 표시용 검색 데이터 상태: 검색 가능한 문서 수, 마지막 갱신 시각, 검색 품질 경고."""
        self.maybe_reload()
        repo = SQLiteRepository(self._sqlite_path)
        try:
            counts = repo.status_summary(recent_runs=0)["counts"]
        finally:
            repo.close()
        return {
            "documents": counts.get("embedded", 0) + counts.get("partial", 0),
            "last_updated": self._data_version,
            "notice": "검색 데이터를 다시 만드는 중이거나 설정이 바뀌어 일부 검색이 제한됩니다. 관리자에게 문의해 주세요."
            if (self._embedding_problem or self._tokenizer_problem) else None,
        }

    # ── 검색 ─────────────────────────────────────────────

    def search(self, query: str, history: list[dict] | None = None, info: dict | None = None) -> tuple[str, list[Source]]:
        """하이브리드 검색 수행. history는 현재 질문을 제외한 이전 대화. (context_text, sources) 반환.

        info: 넘기면 화면 안내용 부가 정보를 채운다 ({"terms": [{"term", "aliases"}]} - 함께 찾은 용어)
        """
        self.maybe_reload()
        with self._data_lock.read():
            return self._search(query, history, info)

    def _search(self, query: str, history: list[dict] | None, info: dict | None) -> tuple[str, list[Source]]:
        timings: dict[str, float] = {}
        t_start = time.perf_counter()
        try:

            search_query, keywords = query, None
            if needs_rewrite(query, history):
                t = time.perf_counter()
                search_query, keywords = self._rewrite_query(query, history)
                timings["rewrite"] = time.perf_counter() - t

            def timed(name, fn, *args):
                t0 = time.perf_counter()
                try:
                    return fn(*args)
                finally:
                    timings[name] = time.perf_counter() - t0

            # 조건(날짜/지점/코드)은 사용자가 쓴 질문에서 뽑는다. 원래 질문에 조건이 없고 앞 대화를 이어받아
            # 재작성된 경우("그 중 몇 건이야?")에만 재작성된 질문의 조건을 쓴다 (LLM이 조건을 지어낼 위험 최소화)
            filters, targets, condition_query = query_filters(query), exact_targets(query), query
            if not (filters or targets) and search_query != query:
                condition_query = search_query
                filters, targets = query_filters(search_query), exact_targets(search_query)
            # 사내 용어 확장: 질문 속 용어의 다른 이름(약어/별칭)으로도 함께 검색
            expansions = self.expand_terms(search_query)
            aliases = [a for e in expansions for a in e["aliases"]]
            all_variants = self._query_variants(search_query, expansions, limit=8)
            variants = all_variants[:max(TERM_QUERY_VARIANTS, 0)]  # 벡터 검색은 임베딩 비용 때문에 일부만
            # BM25는 이름마다 따로 검색해 기록별 최고 점수를 쓴다 (긴 정식 명칭이 토큰 수로 유리해지지 않게)
            bm25_queries = [search_query] + all_variants

            use_vector = ENABLE_VECTOR and not self._embedding_problem
            f_vector = (self._executor.submit(timed, "vector", self._vector_search, search_query, timings, filters, variants)
                        if use_vector else None)
            f_bm25 = self._executor.submit(timed, "bm25", self._bm25_multi, bm25_queries) if ENABLE_BM25 else None
            f_graph = self._executor.submit(timed, "graph", self._graph_search, search_query, keywords, aliases) if ENABLE_GRAPH else None
            # 정확 일치(grep): 오류코드·문서번호·조항·따옴표 문구 / 집계: "몇 건", "지점별", "전부"
            f_exact = self._executor.submit(timed, "exact", self._exact.find, targets) if targets else None
            # 집계 의도가 없는 대부분의 질문은 SQLite 연결을 열지 않는다
            f_agg = (self._executor.submit(timed, "aggregate", self._aggregate, query, expansions, condition_query)
                     if detect_intent(query) else None)

            vector_results, query_embedding, filtered_results = self._safe_result(f_vector, "Vector", (None, None, None))
            bm25_hits = self._safe_result(f_bm25, "BM25", [])
            graph_results = self._safe_result(f_graph, "Graph", [])
            exact_ids, exact_counts = self._safe_result(f_exact, "정확 일치", ([], {}))
            agg = self._safe_result(f_agg, "집계", None)

            t = time.perf_counter()
            entity_names = [n for e in expansions for n in [e["term"], *e["aliases"]]]
            context, sources = self._merge_results(vector_results, graph_results, bm25_hits, query_embedding, filtered_results,
                                                   entity_names, exact_ids)
            # 안내 블록: 집계 결과(정확한 건수) → 정확 일치 결과 → 용어 안내 → 참조 문서
            head = [b for b in (describe_aggregate(agg), describe_exact(exact_counts),
                                describe_for_prompt(expansions) if context else "") if b]
            if head:
                context = "\n\n".join(head + ([context] if context else []))
            timings["merge"] = time.perf_counter() - t
            timings["total"] = time.perf_counter() - t_start
            logger.info(
                "검색 완료 " + " ".join(f"{k}={v * 1000:.0f}ms" for k, v in timings.items())
                + f" sources={len(sources)} graph={len(graph_results)} bm25={len(bm25_hits)}"
                + (f" filters={filters} filtered={len((filtered_results or {}).get('ids', [[]])[0])}" if filters else "")
                + (f" terms={[e['term'] + '→' + '/'.join(e['aliases']) for e in expansions]}" if expansions else "")
                + (f" exact={exact_counts}" if targets else "")
                + (f" aggregate={agg['total']}건/{agg['group_by']}" if agg else "")
            )
            if info is not None:
                info["terms"] = [{"term": e["term"], "aliases": e["aliases"]} for e in expansions]
            return context, sources

        except Exception as e:
            logger.exception(f"검색 실패: {e}")
            return "", []

    @staticmethod
    def _safe_result(future, name, default):
        if future is None:
            return default
        try:
            return future.result()
        except Exception as e:
            logger.warning(f"{name} 검색 실패 (나머지 결과로 진행): {e}")
            return default

    def _vector_search(self, query: str, timings: dict, filters: dict | None = None, variants: list[str] | None = None):
        """원 질문 벡터 검색 (+ 날짜/지점 조건 검색, + 용어를 별칭으로 바꾼 질문들).

        별칭 질문은 한 번에 묶어 임베딩하고, 결과는 원 질문 결과와 합쳐 기록마다 가장 가까운 거리로 평가한다
        (기록에 적힌 이름과 같은 이름의 질문이 그 기록을 평가 → 어느 이름으로 적혀도 공평).
        """
        t0 = time.perf_counter()
        embedding = embed_text(query)
        variant_embeddings = embed_texts(variants) if variants else []
        timings["embed"] = time.perf_counter() - t0
        results = self._chroma.search(embedding, top_k=SEARCH_CANDIDATES)
        if variant_embeddings:
            results = self._fuse_min_distance(
                [results] + [self._chroma.search(e, top_k=SEARCH_CANDIDATES) for e in variant_embeddings])
        filtered = None
        where = self._where(filters)
        if where:
            try:
                filtered = self._chroma.search(embedding, top_k=SEARCH_CANDIDATES, where=where)
            except Exception as e:
                logger.warning(f"조건 검색 실패 ({where}): {e}")
        return results, embedding, filtered

    def _aggregate(self, query: str, expansions: list[dict], condition_query: str | None = None) -> dict | None:
        conn = sqlite_connect(self._sqlite_path)
        try:
            return aggregate(conn, query, expansions, condition_query=condition_query)
        finally:
            conn.close()

    def _bm25_multi(self, queries: list[str]) -> list:
        best: dict[str, tuple] = {}
        for q in queries:
            for cid, doc_id, score in self._keywords.search(q, SEARCH_CANDIDATES, BM25_MIN_RATIO):
                if cid not in best or score > best[cid][2]:
                    best[cid] = (cid, doc_id, score)
        return sorted(best.values(), key=lambda h: (-h[2], h[0]))[:SEARCH_CANDIDATES]

    @staticmethod
    def _fuse_min_distance(results_list: list[dict | None]) -> dict | None:
        rows: dict[str, tuple] = {}
        for res in results_list:
            for key, doc, meta, dist in _rows(res):
                d = 1.0 if dist is None else dist
                if key not in rows or d < rows[key][0]:
                    rows[key] = (d, doc, meta)
        if not rows:
            return results_list[0] if results_list else None
        ordered = sorted(rows.items(), key=lambda kv: (kv[1][0], kv[0]))[:SEARCH_CANDIDATES * 2]
        return {"ids": [[k for k, _ in ordered]], "documents": [[v[1] for _, v in ordered]],
                "metadatas": [[v[2] for _, v in ordered]], "distances": [[v[0] for _, v in ordered]]}

    @staticmethod
    def _query_variants(query: str, expansions: list[dict], limit: int | None = None) -> list[str]:
        """질문 속 용어를 다른 이름으로 바꾼 질문들 (기본 최대 TERM_QUERY_VARIANTS개). 대표 이름 → 나머지 별칭 순."""
        variants = []
        for e in expansions:
            pattern = re.compile(re.escape(e["term"]), re.I)
            if not pattern.search(query):
                continue
            ordered = sorted(e["aliases"], key=lambda a: a != e["canonical"])
            for alias in ordered:
                v = pattern.sub(alias, query, count=1)
                if v != query and v not in variants:
                    variants.append(v)
        return variants[:max(TERM_QUERY_VARIANTS if limit is None else limit, 0)]

    @staticmethod
    def _where(filters: dict | None) -> dict | None:
        """질의 조건 → Chroma 메타데이터 조건. 날짜는 MM-DD(md), 날짜가 없으면 월, 지점은 그대로 비교."""
        if not filters:
            return None
        conds = []
        if "date" in filters:
            conds.append({"md": filters["date"]})
        elif "month" in filters:
            conds.append({"month": filters["month"]})
        if "branch" in filters:
            conds.append({"branch": filters["branch"]})
        if not conds:
            return None
        return conds[0] if len(conds) == 1 else {"$and": conds}

    def _graph_search(self, query: str, keywords: list[str] | None, aliases: list[str] | None = None) -> list[dict]:
        if keywords is None:
            keywords = self._extract_query_entities(query)
        if aliases:
            keywords = list(dict.fromkeys(list(keywords) + aliases))
        if not keywords:
            return []
        return self._graph.search_related(keywords, top_k=GRAPH_SEARCH_TOP_K, partial_min_len=GRAPH_PARTIAL_MIN_LEN)

    def _rewrite_query(self, query: str, history: list[dict]) -> tuple[str, list[str] | None]:
        """대화 이력을 참고하여 대명사/생략을 해소한 자립적 검색 질의를 생성한다.

        "그거 더 자세히 알려줘" → "NH-RAG 시스템의 하이브리드 검색에 대해 더 자세히 알려줘"
        키워드 추출 방식이 llm이면 같은 호출에서 키워드도 받는다(LLM 호출 1회).
        실패 시 원본 질의를 그대로 반환한다.
        """
        recent = history[-6:]  # 최근 3턴만 참고하여 토큰 절약
        history_text = "\n".join(f"{m['role']}: {m['content'][:500]}" for m in recent)
        want_keywords = QUERY_KEYWORDS_MODE == "llm"
        instruction = (
            "대화 이력과 현재 질문을 보고, 대명사나 생략된 내용을 해소하여 문서 검색에 적합한 독립적인 질문 하나로 다시 작성하세요.\n"
            "대화 이력에 의존하지 않아도 이해할 수 있는 질문이어야 합니다.\n"
        )
        if want_keywords:
            instruction += '다음 JSON 형식으로만 응답하세요: {"query": "다시 쓴 질문", "keywords": ["핵심 키워드", ...최대 5개]}\n\n'
        else:
            instruction += "질문만 출력하세요.\n\n"
        try:
            response = self._aux_llm.chat.completions.create(
                model=OPENAI_CHAT_MODEL,
                messages=[{"role": "user", "content": f"{instruction}[대화 이력]\n{history_text}\n\n[현재 질문]\n{query}"}],
                temperature=0,
                max_tokens=512,
            )
            content = strip_reasoning(response.choices[0].message.content or "")
            if want_keywords:
                data = parse_llm_json(content)
                rewritten = str(data.get("query", "")).strip() if isinstance(data, dict) else ""
                keywords = _as_keywords(data.get("keywords")) if isinstance(data, dict) else []
                if rewritten:
                    logger.info(f"Query rewrite: '{query}' → '{rewritten}'")
                    return rewritten, keywords or None
            elif content:
                logger.info(f"Query rewrite: '{query}' → '{content}'")
                return content, None
        except Exception as e:
            logger.warning(f"Query rewrite 실패, 원본 사용: {e}")
        return query, None

    def _extract_query_entities(self, query: str) -> list[str]:
        """질의에서 Graph 검색 시작점이 될 키워드를 추출한다.

        기본(kiwi): 형태소 분석으로 명사/복합명사 추출 (LLM 호출 없음, 수 ms)
        llm: LLM으로 추출. 실패 시 형태소 방식으로 폴백한다.
        """
        if QUERY_KEYWORDS_MODE == "llm":
            try:
                response = self._aux_llm.chat.completions.create(
                    model=OPENAI_CHAT_MODEL,
                    messages=[{
                        "role": "user",
                        "content": f"다음 질문에서 핵심 키워드/엔티티를 JSON 배열로 추출하세요. 최대 5개.\n질문: {query}\n응답 형식: [\"키워드1\", \"키워드2\"]",
                    }],
                    temperature=0,
                    max_tokens=512,
                )
                keywords = _as_keywords(parse_llm_json(response.choices[0].message.content or ""))
                if keywords:
                    return keywords
            except Exception as e:
                logger.warning(f"LLM 키워드 추출 실패, 형태소 방식 사용: {e}")
        if QUERY_KEYWORDS_MODE == "simple":
            return list(dict.fromkeys(_simple_tokens(query)))[:8]
        return extract_keywords(query)

    def _merge_results(self, vector_results: dict | None, graph_results: list[dict],
                       bm25_hits: list | None = None, query_embedding: list[float] | None = None,
                       filtered_results: dict | None = None,
                       entity_names: list[str] | None = None,
                       exact_ids: list[str] | None = None) -> tuple[str, list[Source]]:
        """RRF(Reciprocal Rank Fusion)로 Vector + BM25 + Graph 결과를 결합한다.

        RRF 공식: score(d) = Σ 1/(K + rank),  K=60 (RRF 논문 권장값)
        - Vector/BM25: 청크 순위로 점수 부여
        - Graph: 관계에 등장한 문서의 순위(빈도→등장 순)로 해당 문서 청크에 점수 가산.
          문서의 청크가 후보에 없으면 그 문서에서 질의와 가장 가까운 청크를 보충한다.
        - 조건 검색(질문에 날짜/지점이 있을 때): 조건에 맞는 기록의 순위로 점수 가산.
          사용자가 조건을 명시했으므로 거리 상한은 적용하지 않는다.
        컨텍스트는 점수 순으로 최소 VECTOR_SEARCH_TOP_K건, 짧은 기록은 문자 예산 안에서 최대 CONTEXT_MAX_CHUNKS건.
        """
        scores: dict[str, float] = defaultdict(float)
        chunk_map: dict[str, dict] = {}

        def add_chunk(key, content, meta):
            if key not in chunk_map:
                chunk_map[key] = {
                    "content": content or "",
                    "file_name": meta.get("file_name", "unknown"),
                    "doc_id": meta.get("doc_id", ""),
                    "page": meta.get("page"),
                    "prefix_len": int(meta.get("prefix_len", 0) or 0),
                    "record": {k: meta[k] for k in ("date", "branch", "requester", "category") if meta.get(k)}
                    if meta.get("record") else None,
                }

        matched: set[str] = set()  # 질문의 조건(날짜/지점·코드·대상 이름)에 맞는 청크

        def add_ranked(keys, weight: float = 1.0, condition: bool = False):
            """순위 목록 하나를 RRF 점수로 더한다. condition=True면 조건 일치 청크로 표시."""
            for rank, key in enumerate(k for k in keys if k in chunk_map):
                scores[key] += weight / (RRF_K + rank + 1)
                if condition:
                    matched.add(key)

        def vector_keys(results, limit):
            for key, doc, meta, dist in _rows(results):
                if limit is not None and dist is not None and dist > limit:
                    continue
                add_chunk(key, doc, meta)
                yield key

        # Vector 결과 (용어 확장 질문 결과도 기록별 최소 거리로 이미 합쳐져 있음): 거리 상한 초과 청크 제외
        if vector_results:
            add_ranked(list(vector_keys(vector_results, self._distance_limit((vector_results.get("distances") or [[]])[0]))))

        # 조건 검색 결과 (날짜/지점이 맞는 기록): 사용자가 명시한 조건이므로 가중치를 높게 준다.
        # (조건 순위 상위 기록은 일반 결과보다 앞서되, "12월 ○○ 규정"처럼 월만 언급한 일반 문서 질문에서
        #  조건 순위가 낮은 기록까지 규정 문서를 밀어내지는 않도록 무한대가 아닌 배수로 둔다)
        # 조건은 맞지만 질문 내용과 동떨어진 기록(같은 지점의 다른 업무 등)은 여유폭으로 제외. 절대 거리 상한은 적용 안 함
        if filtered_results:
            f_dists = [d for d in (filtered_results.get("distances") or [[]])[0] if d is not None]
            f_limit = (min(f_dists) + FILTER_MARGIN) if (FILTER_MARGIN is not None and f_dists) else None
            add_ranked(list(vector_keys(filtered_results, f_limit)), FILTER_WEIGHT, condition=True)

        # BM25·정확 일치 결과 중 후보에 없는 청크는 ChromaDB에서 한 번에 조회
        bm25_ids = [cid for cid, _, _ in bm25_hits or []]
        missing = list(dict.fromkeys(cid for cid in bm25_ids + list(exact_ids or []) if cid not in chunk_map))
        if missing:
            try:
                fetched = self._chroma.get_by_ids(missing)
                for cid, doc, meta in zip(fetched.get("ids", []), fetched.get("documents", []), fetched.get("metadatas", [])):
                    add_chunk(cid, doc, meta or {})
            except Exception as e:
                logger.warning(f"키워드/정확 일치 청크 조회 실패: {e}")
        add_ranked(bm25_ids)
        # 정확 일치: 질문의 코드/번호/문구가 그대로 들어간 청크 (조건 일치처럼 우선)
        add_ranked(exact_ids or [], FILTER_WEIGHT, condition=True)

        # Graph 결과: 관련 문서 순위 → 문서의 청크에 RRF 점수 가산
        if graph_results:
            freq: dict[str, int] = defaultdict(int)
            for r in graph_results:
                if r.get("doc_id"):
                    freq[r["doc_id"]] += 1
            graph_doc_ids = sorted(freq, key=lambda d: -freq[d])  # 동률은 등장 순서 유지 (stable sort)
            for rank, doc_id in enumerate(graph_doc_ids):
                keys = [k for k, c in chunk_map.items() if c["doc_id"] == doc_id]
                if not keys and query_embedding is not None:
                    keys = self._fetch_doc_chunk(query_embedding, doc_id, chunk_map, add_chunk)
                for key in keys:
                    scores[key] += 1.0 / (RRF_K + rank + 1)

        # 질문이 가리키는 대상(사내 용어 그룹)의 이름이 들어간 청크: 가산점 + 조건 일치로 취급
        # (질문은 "업무시스템"인데 기록에는 "계정계"로 적힌 경우도 같은 대상으로 우선한다)
        if entity_names:
            names = {normalize_text(n) for n in entity_names if len(n) >= 2}
            for key, c in chunk_map.items():
                text = normalize_text(c["content"])
                if any(contains_term(text, n) for n in names):
                    scores[key] += FILTER_WEIGHT / (RRF_K + 1)
                    matched.add(key)

        ranked = sorted(scores.keys(), key=lambda k: scores[k], reverse=True)
        sorted_keys, used, unmatched = [], 0, 0
        for key in ranked:
            size = len(chunk_map[key]["content"])
            # 조건(날짜/지점)에 맞는 기록이 있으면, 조건 밖 기록은 VECTOR_SEARCH_TOP_K건까지만 (정밀도)
            if matched and key not in matched and chunk_map[key]["record"] is not None:
                if unmatched >= VECTOR_SEARCH_TOP_K:
                    continue
                unmatched += 1
            if len(sorted_keys) >= max(VECTOR_SEARCH_TOP_K, CONTEXT_MAX_CHUNKS):
                break
            if len(sorted_keys) >= VECTOR_SEARCH_TOP_K and used + size > CONTEXT_CHAR_BUDGET:
                break
            sorted_keys.append(key)
            used += size

        # 상위 청크로 컨텍스트 구성. 출처는 문서(doc_id) 단위로 병합하고 번호를 붙인다
        source_map: dict[str, Source] = {}
        context_parts = []
        for key in sorted_keys:
            chunk = chunk_map[key]
            doc_key = chunk["doc_id"] or chunk["file_name"]
            if doc_key not in source_map:
                source_map[doc_key] = Source(
                    index=len(source_map) + 1, file_name=chunk["file_name"], doc_id=chunk["doc_id"],
                    excerpt=chunk["content"][chunk["prefix_len"]:][:200], page=chunk["page"], hits=0,
                )
            src = source_map[doc_key]
            src.hits += 1
            page = f" (p.{chunk['page']})" if chunk["page"] else ""
            rec = chunk["record"]
            rec_label = (" · 기록" + "".join(f" · {rec[k]}" for k in ("date", "branch", "category") if rec.get(k))) if rec is not None else ""
            context_parts.append(f"[문서 {src.index}: {chunk['file_name']}{page}{rec_label}]\n{chunk['content']}")

        context_text = "\n\n".join(context_parts)
        if graph_results and context_text:
            relations = [f"{r.get('source', '')} --[{r.get('rel_subtype', r.get('rel_type', ''))}]--> {r.get('target', '')}" for r in graph_results]
            context_text += "\n\n[관련 지식 그래프]\n" + "\n".join(relations)

        return context_text, list(source_map.values())

    @staticmethod
    def _distance_limit(dists: list) -> float | None:
        """Vector 청크 허용 거리 = min(절대 상한, 최근접 거리 + 여유폭). 둘 다 미설정이면 None."""
        limits = []
        if MAX_DISTANCE is not None:
            limits.append(MAX_DISTANCE)
        valid = [d for d in dists if d is not None]
        if DISTANCE_MARGIN is not None and valid:
            limits.append(min(valid) + DISTANCE_MARGIN)
        return min(limits) if limits else None

    def _fetch_doc_chunk(self, query_embedding, doc_id, chunk_map, add_chunk) -> list[str]:
        try:
            res = self._chroma.search_in_doc(query_embedding, doc_id, n=1)
        except Exception as e:
            logger.warning(f"Graph 문서 청크 보충 실패 ({doc_id}): {e}")
            return []
        keys = []
        # 다른 검색 결과와 같은 키(청크 ID)를 써야 같은 청크가 두 번 들어가지 않는다
        for key, doc, meta, dist in _rows(res):
            if MAX_DISTANCE is not None and dist is not None and dist > MAX_DISTANCE:
                continue
            add_chunk(key, doc, meta)
            keys.append(key)
        return keys

    # ── 생성 ─────────────────────────────────────────────

    @staticmethod
    def build_messages(query: str, context: str, history: list[dict]) -> list[dict]:
        """메시지 구성: system(지시 + 참조 문서) → 대화 이력(예산 내) → 현재 질의.

        일부 OpenAI 호환 서버(chat template)는 system 메시지를 1개만 허용하므로 하나로 합친다.
        """
        if context:
            system = f"{SYSTEM_PROMPT}\n\n[참조 문서]\n{context}"
        else:
            system = NO_CONTEXT_PROMPT
        messages = [{"role": "system", "content": system}]
        for msg in _trim_history(history):
            messages.append({"role": msg["role"], "content": msg["content"]})
        messages.append({"role": "user", "content": query})
        return messages

    async def generate_stream(self, query: str, context: str, history: list[dict]) -> AsyncGenerator[dict, None]:
        """LLM 비동기 스트리밍 응답 생성. history는 현재 질문을 제외한 이전 대화.

        클라이언트가 연결을 끊으면 스트림을 닫아 LLM 생성도 중단된다.
        """
        messages = self.build_messages(query, context, history)
        stream = None
        t0 = time.perf_counter()
        first_token = True
        try:
            kwargs = {"model": OPENAI_CHAT_MODEL, "messages": messages, "stream": True, "temperature": GEN_TEMPERATURE}
            if GEN_MAX_TOKENS:
                kwargs["max_tokens"] = GEN_MAX_TOKENS
            stream = await self._llm.chat.completions.create(**kwargs)
            think = ThinkFilter()  # 추론형 모델(GLM 등)의 <think> 블록은 화면에 보내지 않는다
            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    text = think.feed(chunk.choices[0].delta.content)
                    if not text:
                        continue
                    if first_token:
                        logger.info(f"LLM 첫 토큰 {(time.perf_counter() - t0) * 1000:.0f}ms")
                        first_token = False
                    yield {"event": "token", "data": text}
            tail = think.flush()
            if tail:
                yield {"event": "token", "data": tail}

        except RateLimitError as e:
            logger.error(f"LLM 호출 한도 초과: {e}")
            if context:
                # 그래프 관계 목록은 사람이 읽기 어려우므로 문서 본문만 보여준다
                docs_only = context.split("\n\n[관련 지식 그래프]")[0]
                fallback = "⚠️ LLM API 호출 한도 초과로 직접 답변이 불가합니다.\n\n**검색된 문서 내용:**\n\n" + docs_only
                yield {"event": "token", "data": fallback}
            else:
                yield {"event": "error", "data": "LLM 호출 한도를 초과했습니다. 잠시 후 다시 시도해주세요."}
        except Exception as e:
            logger.error(f"LLM 스트리밍 실패: {type(e).__name__}: {e}")
            if isinstance(e, APIStatusError) and e.status_code in (502, 503, 504, 529):
                # 일시적 과부하: 사용자가 잠시 후 재시도하면 되는 상황임을 알린다
                yield {"event": "error", "data": "LLM 서버가 일시적으로 혼잡해 응답하지 못했습니다. 잠시 후 다시 시도해주세요."}
            elif isinstance(e, APITimeoutError):
                yield {"event": "error", "data": "LLM 서버 응답이 지연되어 중단했습니다. 잠시 후 다시 시도해주세요."}
            else:
                yield {"event": "error", "data": "응답 생성에 실패했습니다. 다시 시도해주세요."}
        finally:
            if stream is not None:
                try:
                    await stream.close()
                except Exception:
                    pass
