"""NH-RAG 공통 설정 모듈.

모든 설정은 환경변수(.env)로 변경할 수 있으며, 기본값은 내부망 일반 PC(CPU, RAM 32GB) 기준이다.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# 프로젝트 루트
PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# 필수 환경변수 검증
_REQUIRED_VARS = ["NH_RAG_OPENAI_API_BASE", "NH_RAG_OPENAI_API_KEY", "NH_RAG_CHAT_MODEL"]
_missing = [v for v in _REQUIRED_VARS if not os.getenv(v)]
if _missing:
    print(f"[ERROR] 필수 환경변수가 설정되지 않았습니다: {', '.join(_missing)}", file=sys.stderr)
    print("  .env 파일을 프로젝트 루트에 생성하세요. README.md 참고.", file=sys.stderr)
    sys.exit(1)


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _optional_float(name: str) -> float | None:
    value = os.getenv(name, "").strip()
    return float(value) if value else None


# ── 경로 ──────────────────────────────────────────────────
# .env의 상대 경로는 실행 위치(CWD)가 아니라 프로젝트 폴더 기준으로 해석한다.
# (작업 스케줄러에서 "시작 위치"를 비워 두어도 모델/데이터를 찾도록)


def _dir(name: str, default: Path) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        return str(default)
    p = Path(value)
    return str(p if p.is_absolute() else (PROJECT_ROOT / p).resolve())


def _model_path(name: str, default: Path) -> str:
    """로컬 경로이면 프로젝트 기준으로 해석하고, "org/model" 같은 허브 ID는 그대로 둔다."""
    value = os.getenv(name, "").strip()
    if not value:
        return str(default)
    p = Path(value)
    if p.is_absolute():
        return value
    local = PROJECT_ROOT / p
    if value.startswith((".", "~")) or local.exists():
        return str(local.resolve())
    return value


DOCUMENTS_DIR = _dir("NH_RAG_DOCUMENTS_DIR", PROJECT_ROOT / "documents")
DATA_DIR = _dir("NH_RAG_DATA_DIR", PROJECT_ROOT / "data")
LOG_DIR = _dir("NH_RAG_LOG_DIR", PROJECT_ROOT / "logs")
LOG_RETENTION_DAYS = _int("NH_RAG_LOG_RETENTION_DAYS", 30)

# SQLite: 문서 메타데이터 + 그래프 + 키워드 토큰 (배치가 쓰고 서버가 읽음)
SQLITE_DB_PATH = os.path.join(DATA_DIR, "nh_rag.db")
# SQLite: 대화 세션 + 피드백 (서버만 씀, --full 영향 없음)
CHAT_DB_PATH = os.path.join(DATA_DIR, "nh_rag_chat.db")

# ChromaDB
CHROMA_PERSIST_DIR = os.path.join(DATA_DIR, "chromadb")
CHROMA_COLLECTION_NAME = "nh_rag_documents"

# ── LLM (OpenAI 호환 API) ─────────────────────────────────

OPENAI_API_BASE = os.getenv("NH_RAG_OPENAI_API_BASE")
OPENAI_API_KEY = os.getenv("NH_RAG_OPENAI_API_KEY")
OPENAI_CHAT_MODEL = os.getenv("NH_RAG_CHAT_MODEL")

# 보조 호출(질의 재작성/키워드 추출): 실패해도 폴백이 있으므로 짧은 타임아웃 + 재시도 없음
LLM_AUX_TIMEOUT = _float("NH_RAG_LLM_AUX_TIMEOUT", 15)
# 스트리밍 응답: 청크 간 최대 대기 시간(초)
LLM_STREAM_TIMEOUT = _float("NH_RAG_LLM_STREAM_TIMEOUT", 60)
LLM_STREAM_MAX_RETRIES = _int("NH_RAG_LLM_STREAM_MAX_RETRIES", 1)
# 배치 엔티티 추출 호출 타임아웃
LLM_BATCH_TIMEOUT = _float("NH_RAG_LLM_BATCH_TIMEOUT", 120)

GEN_TEMPERATURE = _float("NH_RAG_GEN_TEMPERATURE", 0.2)
GEN_MAX_TOKENS = _int("NH_RAG_GEN_MAX_TOKENS", 0) or None  # 0이면 서버 기본값

# ── 임베딩 ────────────────────────────────────────────────

# backend: "local" (sentence-transformers) 또는 "fastembed"
EMBEDDING_BACKEND = os.getenv("NH_RAG_EMBEDDING_BACKEND", "local")
# local 모드: 모델 디렉토리 경로 (권장: ./models/kure-v1)
EMBEDDING_MODEL_PATH = _model_path("NH_RAG_EMBEDDING_MODEL_PATH", PROJECT_ROOT / "models" / "kure-v1")
# fastembed 모드: 모델명과 캐시 경로 (내부망에서는 반드시 models/ 하위로 지정)
FASTEMBED_MODEL_NAME = os.getenv("NH_RAG_FASTEMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
FASTEMBED_CACHE_DIR = _dir("NH_RAG_FASTEMBED_CACHE_DIR", PROJECT_ROOT / "models" / "fastembed")

# 내부망: 로컬 모델 폴더를 쓰면 HuggingFace 허브 접속을 시도하지 않게 한다 (.env에 없어도 적용)
if EMBEDDING_BACKEND == "local" and os.path.isdir(EMBEDDING_MODEL_PATH):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
# ChromaDB 사용 통계 전송(posthog) 끄기: 내부망에서 외부 접속 시도/오류 로그 방지
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
# CPU 스레드 수 제한 (0이면 라이브러리 기본값). 배치가 서버와 같은 PC에서 돌 때 사용
EMBED_THREADS = _int("NH_RAG_EMBED_THREADS", 0)
EMBED_BATCH_SIZE = _int("NH_RAG_EMBED_BATCH_SIZE", 16)

# ── 청킹 ──────────────────────────────────────────────────

CHUNK_SIZE = _int("NH_RAG_CHUNK_SIZE", 1500)
CHUNK_OVERLAP = _int("NH_RAG_CHUNK_OVERLAP", 150)

# ── 검색 ──────────────────────────────────────────────────

VECTOR_SEARCH_TOP_K = _int("NH_RAG_VECTOR_TOP_K", 5)  # 최종 컨텍스트 최소 청크 수
GRAPH_SEARCH_TOP_K = _int("NH_RAG_GRAPH_TOP_K", 5)  # 엔티티당 관계 수
SEARCH_CANDIDATES = _int("NH_RAG_CANDIDATES", 30)  # Vector/BM25 각각의 RRF 후보 수
# 컨텍스트 크기: 짧은 기록 청크는 여러 건(최대 CONTEXT_MAX_CHUNKS)을 문자 예산 안에서 넣는다.
# 일반 문서(1500자 청크)는 VECTOR_SEARCH_TOP_K건 그대로
CONTEXT_CHAR_BUDGET = _int("NH_RAG_CONTEXT_CHAR_BUDGET", 8000)
CONTEXT_MAX_CHUNKS = _int("NH_RAG_CONTEXT_MAX_CHUNKS", 30)
RRF_K = 60
# 코사인 거리 상한 (예: 0.6). 비워두면 사용 안 함. 평가셋으로 튜닝 후 설정
MAX_DISTANCE = _optional_float("NH_RAG_MAX_DISTANCE")
# 가장 가까운 청크보다 이 값 이상 먼 Vector 청크는 제외 (예: 0.25). 비워두면 사용 안 함
DISTANCE_MARGIN = _optional_float("NH_RAG_DISTANCE_MARGIN")
# 날짜/지점 조건 검색 결과의 여유폭: 조건에 맞는 기록 중 최근접 거리 + 이 값 이내만 사용 (같은 지점의 다른 업무 기록 제외).
# 비우면 조건에 맞는 기록을 모두 후보로 쓴다
FILTER_MARGIN = _optional_float("NH_RAG_FILTER_MARGIN") if os.getenv("NH_RAG_FILTER_MARGIN") is not None else 0.1
# BM25 1위 점수 대비 이 비율 미만인 결과는 제외 (흔한 단어 하나만 겹친 문서 제거)
BM25_MIN_RATIO = _float("NH_RAG_BM25_MIN_RATIO", 0.2)
# Graph 키워드 부분 일치 최소 길이 (2자 단어는 정확히 일치할 때만)
GRAPH_PARTIAL_MIN_LEN = _int("NH_RAG_GRAPH_PARTIAL_MIN_LEN", 3)
# 검색기 on/off (평가 시 기여도 측정용)
ENABLE_VECTOR = os.getenv("NH_RAG_ENABLE_VECTOR", "1") == "1"
ENABLE_BM25 = os.getenv("NH_RAG_ENABLE_BM25", "1") == "1"
ENABLE_GRAPH = os.getenv("NH_RAG_ENABLE_GRAPH", "1") == "1"
# 질의 키워드 추출 방식: kiwi(형태소, 기본) | llm | simple(정규식)
QUERY_KEYWORDS_MODE = os.getenv("NH_RAG_QUERY_KEYWORDS", "kiwi")
# 멀티턴 질의 재작성: auto(지시어/생략 표현이 있거나 짧은 질문만, 기본) | always | never
REWRITE_MODE = os.getenv("NH_RAG_REWRITE_MODE", "auto")
# Kiwi 사용자 사전 (선택, "단어<TAB>품사" 형식)
USER_DICT_PATH = _dir("NH_RAG_USER_DICT", PROJECT_ROOT / "models" / "user_dict.txt")

# ── 사내 용어 동의어 (용어 그래프) ──────────────────────────
# 관리자 동의어 사전: "통합업무시스템 = 계정계 = 통업시", "계정계 != 정보계" (shared/terms.py)
SYNONYMS_PATH = _dir("NH_RAG_SYNONYMS", PROJECT_ROOT / "models" / "synonyms.txt")
# 배치 마지막에 문서에서 동의어 그룹을 자동으로 찾을지
TERM_DISCOVERY = os.getenv("NH_RAG_TERM_DISCOVERY", "1").lower() in ("1", "true", "yes")
# 실행당 LLM 판정 후보 쌍 상한 (넘는 후보는 다음 실행에서. 판정 결과는 저장되어 다시 묻지 않음)
TERM_VERIFY_MAX = _int("NH_RAG_TERM_VERIFY_MAX", 300)
# 문맥 유사 후보 기준 (용어 고유 문맥 벡터 = 등장 청크 평균 - 전체 평균, 의 코사인 유사도)
TERM_CONTEXT_MIN_SIM = _float("NH_RAG_TERM_CONTEXT_MIN_SIM", 0.5)
# 문맥 유사 비교 대상 용어 수 (등장 빈도 상위)
TERM_MAX_TERMS = _int("NH_RAG_TERM_MAX_TERMS", 3000)
# 동의어 그룹 최대 크기 (잘못된 판정이 연쇄로 큰 그룹을 만드는 것 방지)
TERM_MAX_GROUP_SIZE = _int("NH_RAG_TERM_MAX_GROUP_SIZE", 8)
# 질문 확장 시 추가로 실행할 벡터 검색 수 (별칭으로 바꾼 질문)
TERM_QUERY_VARIANTS = _int("NH_RAG_TERM_QUERY_VARIANTS", 2)
# 배치 완료 감지 주기(초): 키워드 색인/벡터 DB 재적재
DATA_VERSION_CHECK_INTERVAL = _float("NH_RAG_DATA_VERSION_CHECK_INTERVAL", 30)

# ── 대화 ──────────────────────────────────────────────────

HISTORY_MAX_TURNS = _int("NH_RAG_HISTORY_MAX_TURNS", 20)
# 프롬프트에 넣는 이력의 최대 문자 수 (오래된 것부터 제외)
HISTORY_CHAR_BUDGET = _int("NH_RAG_HISTORY_CHAR_BUDGET", 12000)
SESSION_TTL = _int("NH_RAG_SESSION_TTL", 3600)
MAX_SESSIONS = _int("NH_RAG_MAX_SESSIONS", 100)
MAX_MESSAGE_LENGTH = 2000

# ── 배치 ──────────────────────────────────────────────────

# 문서당 엔티티 추출 청크 상한 (0이면 무제한)
ENTITY_MAX_CHUNKS = _int("NH_RAG_ENTITY_MAX_CHUNKS", 50)
# 엔티티 추출 LLM 동시 호출 수 (LLM 서버가 작으면 2로)
LLM_CONCURRENCY = _int("NH_RAG_LLM_CONCURRENCY", 4)
# 문의·조치 기록 문서(CSV 행, 기록 묶음 txt/md)도 LLM 엔티티 추출을 할지 (기본 끔: 기록마다 LLM 호출이 필요해 비용이 큼)
RECORD_ENTITY_EXTRACTION = os.getenv("NH_RAG_RECORD_ENTITY_EXTRACTION", "0").lower() in ("1", "true", "yes")

# ── 서버 ──────────────────────────────────────────────────

SERVER_HOST = os.getenv("NH_RAG_HOST", "0.0.0.0")
SERVER_PORT = _int("NH_RAG_PORT", 8080)
# 허용할 CORS 출처 (쉼표 구분). 같은 출처에서 서빙하므로 기본은 비허용
CORS_ORIGINS = [o.strip() for o in os.getenv("NH_RAG_CORS_ORIGINS", "").split(",") if o.strip()]
# 원문 보기 API 최대 응답 크기(문자)
DOCUMENT_VIEW_MAX_CHARS = _int("NH_RAG_DOCUMENT_VIEW_MAX_CHARS", 2_000_000)

# ── 문서 형식 ─────────────────────────────────────────────

SUPPORTED_EXTENSIONS = {".txt", ".csv", ".md", ".pdf", ".hwp", ".hwpx"}
UNSUPPORTED_FORMAT_MESSAGE = "지원하지 않는 형식입니다. 복호화 후 .txt/.csv로 변환하여 다시 배치해주세요."
