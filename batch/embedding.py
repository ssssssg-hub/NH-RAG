"""문서 파싱, 청킹, 엔티티 추출, 변경 감지 모듈.

배치 임베딩 파이프라인의 핵심 처리 단계를 담당한다:
파일 읽기 → 텍스트 청킹(페이지 추적) → LLM 엔티티/관계 추출 → SHA-256 변경 감지
"""

import bisect
import hashlib
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path

from langchain_text_splitters import RecursiveCharacterTextSplitter
from openai import APIConnectionError, APITimeoutError, InternalServerError, OpenAI, RateLimitError
from pydantic import BaseModel

from shared.config import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    LLM_BATCH_TIMEOUT,
    OPENAI_API_BASE,
    OPENAI_API_KEY,
    OPENAI_CHAT_MODEL,
    SUPPORTED_EXTENSIONS,
)
from shared.llm_text import parse_llm_json
from shared.parsers import Segment, UnsupportedDocumentError, parse_file

logger = logging.getLogger(__name__)


# ── Pydantic 스키마 ───────────────────────────────────────


class ExtractedEntity(BaseModel):
    name: str
    type: str = "CONCEPT"


class ExtractedRelation(BaseModel):
    source: str
    target: str
    type: str = "RELATED_TO"


class ExtractionResult(BaseModel):
    entities: list[ExtractedEntity] = []
    relations: list[ExtractedRelation] = []
    # LLM API 오류(한도/타임아웃/연결)로 추출하지 못함 → 문서를 partial로 기록해 다음 실행에서 재시도
    failed: bool = False


@dataclass
class Chunk:
    text: str
    page: int | None = None
    meta: dict | None = None  # 기록 단위 청크이면 날짜/지점/문의자/분류 메타데이터 (일반 청크는 None)
    prefix_len: int = 0       # text 앞에 붙인 문맥 접두어 길이 (원문 발췌는 text[prefix_len:])


# ── 문서 파싱 ─────────────────────────────────────────────


def parse_document(file_path: str) -> list[str]:
    """파일을 읽어 텍스트 리스트로 반환. 처리할 수 없으면 경고 후 빈 리스트."""
    try:
        return [s.text for s in parse_file(file_path)]
    except UnsupportedDocumentError as e:
        logger.warning(f"{file_path}: {e}")
        return []


# ── 청킹 ─────────────────────────────────────────────────

# 구분자 우선순위: 문단 > 줄바꿈 > 문장 > 단어 > 문자
_DEFAULT_SEPARATORS = ["\n\n", "\n", ". ", " ", ""]
# 마크다운: 헤더 경계에서 먼저 분할 (청크 크기/오버랩은 동일)
_MARKDOWN_SEPARATORS = ["\n# ", "\n## ", "\n### ", "\n#### ", "\n\n", "\n", ". ", " ", ""]

_splitter = RecursiveCharacterTextSplitter(
    chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP, separators=_DEFAULT_SEPARATORS, add_start_index=True,
)
_md_splitter = RecursiveCharacterTextSplitter(
    chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP, separators=_MARKDOWN_SEPARATORS, add_start_index=True,
)


def chunk_texts(texts: list[str]) -> list[str]:
    """텍스트를 청크로 분할."""
    return [c.text for c in chunk_segments([Segment(t) for t in texts])]


# 청킹 규칙 버전. 바뀌면 다음 증분 배치가 모든 문서를 다시 청킹한다 (기록 문서는 바뀐 기록만 재임베딩)
CHUNK_SCHEME = "records1+ctx1"


def _record_chunks(records) -> list[Chunk]:
    """기록 1건 = 청크 1개. 청크 크기를 넘는 긴 기록만 나누고, 나뉜 조각에도 같은 메타데이터를 붙인다."""
    chunks = []
    for r in records:
        if len(r.text) <= CHUNK_SIZE:
            chunks.append(Chunk(r.text, None, dict(r.meta), r.prefix_len))
            continue
        for i, doc in enumerate(_splitter.create_documents([r.text])):
            chunks.append(Chunk(doc.page_content, None, dict(r.meta), r.prefix_len if i == 0 else 0))
    return chunks


# ── 맥락 붙이기 (규칙 기반 Contextual Retrieval) ───────────
# 일반 문서 청크 앞에 "[문서명 > 장 > 조]" 제목 경로를 붙여 임베딩/키워드 색인한다.
# 청크만 떼어 보면 어느 규정의 어떤 조항인지 알 수 없는 문제를 줄인다 (LLM 호출 없음).
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.M)
_RULE_HEADINGS = [
    (1, re.compile(r"^\s*(제\s*\d+\s*(?:편|장)(?:\s*[^\n]{0,30})?)\s*$", re.M)),
    (2, re.compile(r"^\s*(제\s*\d+\s*절(?:\s*[^\n]{0,30})?)\s*$", re.M)),
    (3, re.compile(r"^\s*(제\s*\d+\s*조(?:의\s*\d+)?\s*(?:[(（][^)）\n]{1,30}[)）])?)", re.M)),
    (2, re.compile(r"^\s*(\d{1,2}\.\s+[^\n.]{2,40})\s*$", re.M)),
    (3, re.compile(r"^\s*(\d{1,2}\.\d{1,2}\.?\s+[^\n]{2,40})\s*$", re.M)),
]


def _headings(text: str, ext: str) -> list[tuple[int, int, str]]:
    """(위치, 수준, 제목) 목록. 마크다운은 # 제목, 그 외는 "제1장/제3조(목적)/1. 개요" 같은 번호 제목."""
    found = []
    if ext == ".md":
        found = [(m.start(), len(m.group(1)), m.group(2).strip()) for m in _MD_HEADING.finditer(text)]
    if not found:
        for level, pattern in _RULE_HEADINGS:
            found += [(m.start(), level, re.sub(r"\s+", " ", m.group(1)).strip()) for m in pattern.finditer(text)]
    return sorted(found)


def _heading_path(headings: list[tuple[int, int, str]], pos: int) -> list[str]:
    stack: list[tuple[int, str]] = []
    for start, level, title in headings:
        if start > pos:
            break
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
    return [t for _, t in stack]


def _context_header(title: str | None, path: list[str]) -> str:
    parts = ([title] if title else []) + [p[:40] for p in path[-3:]]
    return f"[{' > '.join(parts)}]\n" if parts else ""


def chunk_segments(segments: list[Segment], ext: str = ".txt", title: str | None = None) -> list[Chunk]:
    """세그먼트를 청크로 분할한다.

    - 기록 단위 세그먼트(CSV 행): 행 1개 = 청크 1개
    - txt/md: 문의·조치 기록 모음이면 기록 1건 = 청크 1개 (shared/records.py), 아니면 문단 청킹
    - 그 외: 이어 붙여 CHUNK_SIZE로 분할하고 각 청크의 시작 위치로 페이지 번호를 매핑한다.
      title(문서명)이 주어지면 청크 앞에 "[문서명 > 제목 경로]"를 붙인다 (prefix_len에 길이 기록)
    """
    from shared.records import Record, split_text_records

    if segments and all(s.meta is not None for s in segments):
        return _record_chunks([Record(s.text, s.prefix_len, s.meta) for s in segments])
    if ext in (".txt", ".md") and segments:
        records = split_text_records("\n\n".join(s.text for s in segments))
        if records:
            return _record_chunks(records)

    starts, pages, parts = [], [], []
    offset = 0
    for seg in segments:
        starts.append(offset)
        pages.append(seg.page)
        parts.append(seg.text)
        offset += len(seg.text) + 2  # "\n\n" 구분자
    full_text = "\n\n".join(parts)
    if not full_text.strip():
        return []
    splitter = _md_splitter if ext == ".md" else _splitter
    headings = _headings(full_text, ext) if title is not None else []
    chunks = []
    for doc in splitter.create_documents([full_text]):
        start = doc.metadata.get("start_index", 0)
        idx = max(bisect.bisect_right(starts, max(start, 0)) - 1, 0)
        page = pages[idx] if pages else None
        if title is None:
            chunks.append(Chunk(doc.page_content, page))
            continue
        # 청크 첫 줄이 제목이면 그 제목까지 경로에 포함 (청크 시작 위치 + 앞 공백 고려)
        header = _context_header(title, _heading_path(headings, max(start, 0) + 2))
        chunks.append(Chunk(header + doc.page_content, page, None, len(header)))
    return chunks


# ── 엔티티 추출 ──────────────────────────────────────────

# LLM에게 구조화된 JSON으로 엔티티/관계를 추출하도록 지시하는 프롬프트
EXTRACTION_PROMPT = """다음 텍스트에서 핵심 엔티티(개념, 용어, 인물, 조직, 시스템, 프로세스)와 엔티티 간 관계를 추출하세요.
엔티티명은 문서에 나온 표기 그대로, 짧은 명사구로 작성하세요.

텍스트:
{text}

JSON 형식으로만 응답하세요:
{{"entities": [{{"name": "엔티티명", "type": "CONCEPT|PERSON|ORGANIZATION|SYSTEM|PROCESS"}}], "relations": [{{"source": "엔티티1", "target": "엔티티2", "type": "RELATED_TO|PART_OF|USES|DEPENDS_ON|MANAGES"}}]}}
"""

_llm_client = None


def get_llm_client() -> OpenAI:
    global _llm_client
    if _llm_client is None:
        _llm_client = OpenAI(
            base_url=OPENAI_API_BASE, api_key=OPENAI_API_KEY, timeout=LLM_BATCH_TIMEOUT, max_retries=0,
        )
    return _llm_client


MAX_RETRY_WAIT = 120.0
# 서버가 이보다 오래 기다리라고 하면(예: 일일 할당량 소진) 재시도하지 않는다
GIVE_UP_WAIT = 300.0


def _retry_delay(error: Exception, attempt: int) -> float | None:
    """재시도 대기 시간: retry-after 헤더 → (Gemini) retryDelay → 지수 백오프.

    서버가 GIVE_UP_WAIT보다 긴 대기를 요구하면 None(재시도 포기)을 반환한다.
    배치가 몇 시간씩 멈춰 서는 것을 막기 위함이다. 대기는 최대 MAX_RETRY_WAIT초.
    """
    suggested = None
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    for key in ("retry-after-ms", "retry-after"):
        value = headers.get(key) if hasattr(headers, "get") else None
        if value:
            try:
                suggested = float(value) / (1000 if key.endswith("ms") else 1)
                break
            except ValueError:
                pass
    if suggested is None:
        match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)", str(error))
        if match:
            suggested = float(match.group(1)) + 2
    if suggested is not None:
        if suggested > GIVE_UP_WAIT:
            return None
        return min(max(suggested, 1.0), MAX_RETRY_WAIT)
    return min(2 ** (attempt + 1), 60) + random.uniform(0, 1)


def extract_entities(text: str, max_retries: int = 4) -> ExtractionResult:
    """LLM으로 텍스트에서 엔티티/관계를 추출한다.

    입력 텍스트를 3000자로 제한한다. Rate limit/일시 오류는 대기 후 재시도한다.
    실패 시 빈 결과를 반환하여 임베딩 파이프라인이 중단되지 않는다 (BR-07).
    """
    for attempt in range(max_retries):
        try:
            response = get_llm_client().chat.completions.create(
                model=OPENAI_CHAT_MODEL,
                messages=[{"role": "user", "content": EXTRACTION_PROMPT.format(text=text[:3000])}],
                temperature=0,
            )
            data = parse_llm_json(response.choices[0].message.content or "", expect="object")
            result = ExtractionResult(**data)
            result.entities = [e for e in result.entities if e.name and e.name.strip()]
            result.relations = [r for r in result.relations if r.source.strip() and r.target.strip()]
            return result
        except (RateLimitError, APITimeoutError, APIConnectionError, InternalServerError) as e:
            wait = _retry_delay(e, attempt) if attempt < max_retries - 1 else None
            if wait is None and attempt < max_retries - 1:
                logger.warning(f"LLM 호출 한도 소진(장시간 대기 요구) → 이 청크의 엔티티 추출을 건너뜁니다: {str(e)[:200]}")
                return ExtractionResult(failed=True)
            if wait is not None:
                logger.info(f"LLM 일시 오류({type(e).__name__}), {wait:.0f}초 대기 후 재시도 ({attempt + 1}/{max_retries})")
                time.sleep(wait)
                continue
            logger.warning(f"엔티티 추출 실패 (재시도 소진): {e}")
            return ExtractionResult(failed=True)
        except Exception as e:
            logger.warning(f"엔티티 추출 실패: {e}")
            return ExtractionResult()
    return ExtractionResult()


# ── 변경 감지 ─────────────────────────────────────────────


def compute_file_hash(file_path: str) -> str:
    """파일 SHA-256 해시 계산. 8KB 단위로 읽어 대용량 파일도 처리 가능."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_ignored(fname: str) -> bool:
    """숨김 파일, Office 잠금 파일(~$), 임시 파일은 무시한다."""
    return fname.startswith((".", "~$")) or fname.endswith((".tmp", ".crdownload", ".part"))


def scan_directory(doc_dir: str) -> tuple[dict[str, str], list[str]]:
    """문서 디렉토리를 재귀 스캔한다.

    Returns: ({doc_id: file_path} 지원 형식, [doc_id] 미지원 형식)
    doc_id는 문서 디렉토리 기준 상대 경로(구분자 '/')를 사용한다.
    """
    supported, unsupported = {}, []
    for root, dirs, files in os.walk(doc_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if _is_ignored(fname):
                continue
            fpath = os.path.join(root, fname)
            doc_id = os.path.relpath(fpath, doc_dir).replace(os.sep, "/")
            if Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS:
                supported[doc_id] = fpath
            else:
                unsupported.append(doc_id)
    return supported, sorted(unsupported)


def scan_documents(doc_dir: str) -> dict[str, str]:
    """지원 형식 문서만 {doc_id: file_path}로 반환."""
    return scan_directory(doc_dir)[0]


def detect_changes(doc_dir: str, existing_hashes: dict[str, str], current_files: dict[str, str] | None = None) -> dict:
    """현재 파일과 기존 해시를 비교하여 new/modified/deleted/unchanged로 분류한다."""
    if current_files is None:
        current_files = scan_documents(doc_dir)
    new, modified, unchanged = [], [], []

    for doc_id, fpath in current_files.items():
        file_hash = compute_file_hash(fpath)
        if doc_id not in existing_hashes:
            new.append((doc_id, fpath, file_hash))
        elif existing_hashes[doc_id] != file_hash:
            modified.append((doc_id, fpath, file_hash))
        else:
            unchanged.append(doc_id)

    # 디렉토리에서 사라진 파일 감지
    deleted = [doc_id for doc_id in existing_hashes if doc_id not in current_files]

    return {"new": new, "modified": modified, "deleted": deleted, "unchanged": unchanged}
