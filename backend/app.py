"""FastAPI 백엔드 서버.

SSE(Server-Sent Events) 기반 스트리밍 채팅 API를 제공하고,
frontend/ 디렉토리의 정적 파일을 서빙한다.

SSE 이벤트 순서: session → (no_results) → (sources) → token* → done | error
"""

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from sse_starlette.sse import EventSourceResponse

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.rag_engine import RAGEngine, is_small_talk  # noqa: E402
from backend.session_store import SessionStore  # noqa: E402
from shared.config import (  # noqa: E402
    CORS_ORIGINS,
    DOCUMENT_VIEW_MAX_CHARS,
    DOCUMENTS_DIR,
    MAX_MESSAGE_LENGTH,
    SERVER_HOST,
    SERVER_PORT,
    SQLITE_DB_PATH,
)
from shared.logging_setup import setup_logging  # noqa: E402

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    """서버 시작 시 로깅 설정, 임베딩 모델/형태소 분석기를 미리 로드하여 첫 질의 지연을 방지한다."""
    setup_logging("server")
    from shared.embeddings import embed_text
    from shared.keyword_search import tokenize

    try:
        await asyncio.to_thread(embed_text, "warm-up")
        await asyncio.to_thread(tokenize, "warm-up 형태소")
        # 실제 검색 경로(스레드풀 + 임베딩 + 형태소 + 그래프)를 미리 돌려 첫 질의 지연을 없앤다
        for q in ("시스템 준비 상태 확인", "문서 검색 준비를 위한 예열 질의입니다"):
            await asyncio.to_thread(rag_engine.search, q)
        logger.info("임베딩 모델 / 형태소 분석기 / 검색 경로 warm-up 완료")
    except Exception as e:
        logger.error(f"warm-up 실패 (첫 질의가 느리거나 실패할 수 있음): {e}")
    yield


app = FastAPI(title="NH-RAG", description="내부 문서 기반 RAG 채팅 서비스", lifespan=lifespan)

if CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"])


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """배포 후 브라우저가 이전 JS/CSS를 쓰지 않도록 정적 파일은 매번 재검증(ETag)하게 한다."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """입력 검증 실패는 400으로 응답한다 (BR-B02)."""
    errors = exc.errors()
    message = "요청 형식이 올바르지 않습니다."
    if any(e.get("loc", [None])[-1] == "message" for e in errors):
        message = f"질문은 1자 이상 {MAX_MESSAGE_LENGTH}자 이내로 입력해 주세요."
    return JSONResponse(status_code=400, content={"detail": message})


sessions = SessionStore()
# 세션별 직렬화 잠금: [잠금, 사용 중인 요청 수]. 마지막 요청이 끝나면 제거해 메모리가 쌓이지 않게 한다
_session_locks: dict[str, list] = {}


@asynccontextmanager
async def session_guard(session_id: str):
    entry = _session_locks.setdefault(session_id, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _session_locks.pop(session_id, None)

rag_engine = RAGEngine()


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LENGTH)
    session_id: str | None = None
    retry: bool = False  # [다시 시도]: 직전의 같은 질문(+ 끊긴 답변)을 지우고 다시 답한다

    @field_validator("message")
    @classmethod
    def not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("빈 메시지")
        return v


class NewSessionResponse(BaseModel):
    session_id: str


class FeedbackRequest(BaseModel):
    session_id: str
    message_id: int
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=1000)


@app.post("/api/chat/new")
async def new_session() -> NewSessionResponse:
    return NewSessionResponse(session_id=await asyncio.to_thread(sessions.create_session))


@app.get("/api/chat/history")
async def chat_history(session_id: str):
    if not await asyncio.to_thread(sessions.touch, session_id):
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
    messages = await asyncio.to_thread(sessions.get_messages, session_id)
    return {"session_id": session_id, "messages": messages}


@app.post("/api/chat")
async def chat(request: ChatRequest):
    session_id, _ = await asyncio.to_thread(sessions.get_or_create, request.session_id)
    query = request.message

    async def event_generator() -> AsyncGenerator[dict, None]:
        """SSE 이벤트 순서: session → no_results? → sources? → token(반복) → done"""
        # 같은 세션의 요청은 순서대로 처리해 이력이 꼬이지 않게 한다
        async with session_guard(session_id):
            if request.retry:
                await asyncio.to_thread(sessions.drop_last_turn, session_id, query)
            history = await asyncio.to_thread(sessions.history_for_prompt, session_id)
            user_msg_id = await asyncio.to_thread(sessions.add_message, session_id, "user", query)
            full_response = ""
            saved = False
            sources_data: list[dict] = []
            try:
                small_talk = is_small_talk(query)
                search_info: dict = {}  # 검색이 채우는 화면 안내 정보 (함께 찾은 용어)
                if small_talk:
                    context, sources = "", []  # 인사/감사 등은 검색하지 않는다
                else:
                    context, sources = await asyncio.to_thread(rag_engine.search, query, history, search_info)
                sources_data = [s.model_dump() for s in sources]

                # 사내 용어 확장 안내 (질문 속 용어를 어떤 다른 이름으로도 찾았는지 화면에 표시)
                terms = [] if small_talk else search_info.get("terms", [])
                session_data = {"session_id": session_id}
                if terms:
                    session_data["terms"] = terms
                yield {"event": "session", "data": json.dumps(session_data, ensure_ascii=False)}

                # 검색 결과가 없으면 사용자에게 안내 (잡담은 제외)
                if not context and not small_talk:
                    yield {"event": "no_results", "data": ""}

                # 출처는 생성 전에 먼저 보내 답변을 기다리는 동안 근거 문서를 확인할 수 있게 한다
                if sources_data:
                    yield {"event": "sources", "data": json.dumps(sources_data, ensure_ascii=False)}

                async for event in rag_engine.generate_stream(query, context, history):
                    if event["event"] == "token":
                        full_response += event["data"]
                    yield event

                assistant_id = None
                if full_response:
                    # 저장 스레드는 이 await가 취소(클라이언트 연결 종료)돼도 끝까지 실행되므로,
                    # 먼저 표시해 두어 finally에서 같은 답변을 한 번 더 저장하지 않게 한다
                    saved = True
                    assistant_id = await asyncio.to_thread(
                        sessions.add_message, session_id, "assistant", full_response, sources_data or None)
                yield {"event": "done", "data": json.dumps({"message_id": assistant_id}) if assistant_id else ""}

            except Exception as e:
                logger.exception(f"채팅 처리 실패: {e}")
                yield {"event": "error", "data": "응답 생성에 실패했습니다. 다시 시도해주세요."}
            finally:
                # 중단/실패 시 이력 정합성: 부분 응답은 저장, 응답이 전혀 없으면 질문을 롤백(재시도 시 중복 방지)
                if not saved:
                    try:
                        if full_response:
                            sessions.add_message(session_id, "assistant", full_response, sources_data or None)
                        else:
                            sessions.delete_message(user_msg_id)
                    except Exception as e:
                        logger.warning(f"이력 정리 실패: {e}")

    return EventSourceResponse(event_generator())


@app.get("/api/status")
async def status():
    """첫 화면 안내용: 검색 가능한 문서 수와 마지막 갱신 시각."""
    try:
        return await asyncio.to_thread(rag_engine.status)
    except Exception as e:
        logger.warning(f"상태 조회 실패: {e}")
        return {"documents": None, "last_updated": None, "notice": None}


@app.post("/api/feedback")
async def feedback(request: FeedbackRequest):
    ok = await asyncio.to_thread(
        sessions.add_feedback, request.session_id, request.message_id, request.rating, request.comment)
    if not ok:
        raise HTTPException(status_code=404, detail="대상 답변을 찾을 수 없습니다")
    return {"ok": True}


def _resolve_document(doc_id: str) -> tuple[str, str]:
    """doc_id를 실제 파일 경로로 변환한다. 등록된 문서이고 문서 디렉토리 안에 있는 경우만 허용."""
    from shared.db import SQLiteRepository

    repo = SQLiteRepository(SQLITE_DB_PATH)
    try:
        meta = repo.get_doc(doc_id)
    finally:
        repo.close()
    if not meta or meta.get("status") not in ("embedded", "partial"):
        raise HTTPException(status_code=404, detail="문서를 찾을 수 없습니다")
    base = os.path.realpath(DOCUMENTS_DIR)
    path = os.path.realpath(os.path.join(base, doc_id))
    if os.path.commonpath([base, path]) != base or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="문서를 찾을 수 없습니다")
    return path, os.path.basename(path)


@app.get("/api/documents/text")
async def document_text(doc_id: str):
    """출처 원문 보기: 등록된 문서의 추출 텍스트를 반환한다."""
    from shared.parsers import UnsupportedDocumentError, extract_full_text

    path, file_name = await asyncio.to_thread(_resolve_document, doc_id)
    try:
        text = await asyncio.to_thread(extract_full_text, path)
    except UnsupportedDocumentError as e:
        raise HTTPException(status_code=422, detail=str(e))
    truncated = len(text) > DOCUMENT_VIEW_MAX_CHARS
    return {"doc_id": doc_id, "file_name": file_name, "text": text[:DOCUMENT_VIEW_MAX_CHARS], "truncated": truncated}


# "/" 마운트는 모든 경로를 캐치하므로 API 라우트 등록 후 마지막에 설정
frontend_path = Path(__file__).parent.parent / "frontend"
if frontend_path.exists():
    app.mount("/", StaticFiles(directory=str(frontend_path), html=True), name="frontend")


def main():
    import uvicorn

    # 세션/색인이 프로세스 메모리에 있으므로 워커는 1개로 유지한다
    uvicorn.run("backend.app:app", host=SERVER_HOST, port=SERVER_PORT, reload=False, workers=1)


if __name__ == "__main__":
    main()
