"""backend/app.py API 테스트."""

import json
from unittest.mock import patch

from fastapi.testclient import TestClient


def _client():
    from backend.app import app

    return TestClient(app)


def _events(text: str) -> list[tuple[str, str]]:
    events, etype, data = [], None, []
    for line in text.splitlines():
        if line.startswith("event:"):
            etype = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line == "" and (etype or data):
            events.append((etype, "\n".join(data)))
            etype, data = None, []
    if etype or data:
        events.append((etype, "\n".join(data)))
    return events


def test_new_session():
    response = _client().post("/api/chat/new")
    assert response.status_code == 200
    assert len(response.json()["session_id"]) == 32  # uuid4 전체


@patch("backend.app.rag_engine")
def test_chat_empty_message_returns_400(_):
    client = _client()
    assert client.post("/api/chat", json={"message": ""}).status_code == 400
    assert client.post("/api/chat", json={"message": "   "}).status_code == 400
    assert client.post("/api/chat", json={"message": "가" * 2001}).status_code == 400


@patch("backend.app.rag_engine")
def test_chat_streams_and_saves_history(mock_engine):
    from backend.rag_engine import Source

    mock_engine.search.return_value = ("context", [Source(file_name="a.txt", excerpt="발췌", index=1, doc_id="a.txt")])

    async def mock_stream(*args, **kwargs):
        yield {"event": "token", "data": "안녕"}
    mock_engine.generate_stream = mock_stream

    client = _client()
    response = client.post("/api/chat", json={"message": "테스트 질문"})
    assert response.status_code == 200
    events = _events(response.text)
    names = [e for e, _ in events]
    assert names == ["session", "sources", "token", "done"]
    session_id = json.loads(events[0][1])["session_id"]
    message_id = json.loads(events[-1][1])["message_id"]

    history = client.get("/api/chat/history", params={"session_id": session_id}).json()["messages"]
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["sources"][0]["file_name"] == "a.txt"

    fb = client.post("/api/feedback", json={"session_id": session_id, "message_id": message_id, "rating": "down", "comment": "틀림"})
    assert fb.status_code == 200
    history = client.get("/api/chat/history", params={"session_id": session_id}).json()["messages"]
    assert history[1]["feedback"] == "down"


@patch("backend.app.rag_engine")
def test_chat_error_rolls_back_user_message(mock_engine):
    mock_engine.search.return_value = ("", [])

    async def failing_stream(*args, **kwargs):
        yield {"event": "error", "data": "응답 생성에 실패했습니다. 다시 시도해주세요."}
    mock_engine.generate_stream = failing_stream

    client = _client()
    session_id = client.post("/api/chat/new").json()["session_id"]
    response = client.post("/api/chat", json={"message": "질문", "session_id": session_id})
    names = [e for e, _ in _events(response.text)]
    assert names == ["session", "no_results", "error", "done"]

    history = client.get("/api/chat/history", params={"session_id": session_id}).json()["messages"]
    assert history == []  # 재시도 시 질문이 중복되지 않도록 롤백


@patch("backend.app.rag_engine")
def test_chat_passes_previous_history_without_current_question(mock_engine):
    mock_engine.search.return_value = ("ctx", [])
    seen = {}

    async def stream(query, context, history):
        seen["history"] = list(history)
        yield {"event": "token", "data": "답"}
    mock_engine.generate_stream = stream

    client = _client()
    sid = client.post("/api/chat/new").json()["session_id"]
    client.post("/api/chat", json={"message": "첫 질문", "session_id": sid})
    client.post("/api/chat", json={"message": "두번째 질문", "session_id": sid})
    assert [m["content"] for m in seen["history"]] == ["첫 질문", "답"]


@patch("backend.app.rag_engine")
def test_small_talk_skips_search_and_no_results(mock_engine):
    async def stream(*args, **kwargs):
        yield {"event": "token", "data": "안녕하세요!"}
    mock_engine.generate_stream = stream

    response = _client().post("/api/chat", json={"message": "안녕하세요~"})
    names = [e for e, _ in _events(response.text)]
    assert names == ["session", "token", "done"]
    mock_engine.search.assert_not_called()


def test_is_small_talk():
    from backend.rag_engine import is_small_talk
    assert is_small_talk("안녕") and is_small_talk("감사합니다!") and is_small_talk("고마워요 ㅎㅎ")
    assert not is_small_talk("안녕하세요 연차 규정 알려줘")
    assert not is_small_talk("응 그럼 출장비는?")


@patch("backend.app.rag_engine")
def test_status_endpoint(mock_engine):
    mock_engine.status.return_value = {"documents": 3, "last_updated": "2026-11-26T01:00:00+00:00", "notice": None}
    assert _client().get("/api/status").json()["documents"] == 3
    mock_engine.status.side_effect = RuntimeError("db locked")
    assert _client().get("/api/status").json() == {"documents": None, "last_updated": None, "notice": None}


def test_history_unknown_session_404():
    assert _client().get("/api/chat/history", params={"session_id": "nope"}).status_code == 404


def test_document_text_blocks_unregistered_and_traversal():
    client = _client()
    assert client.get("/api/documents/text", params={"doc_id": "../../.env"}).status_code == 404
    assert client.get("/api/documents/text", params={"doc_id": "없는문서.txt"}).status_code == 404


def test_document_text_returns_registered_document():
    import os

    from shared.config import DOCUMENTS_DIR, SQLITE_DB_PATH
    from shared.db import SQLiteRepository

    path = os.path.join(DOCUMENTS_DIR, "view.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("원문 내용")
    repo = SQLiteRepository(SQLITE_DB_PATH)
    repo.save_doc_meta("view.txt", path, "h", ".txt", "embedded", 1)
    repo.close()

    data = _client().get("/api/documents/text", params={"doc_id": "view.txt"}).json()
    assert data["text"] == "원문 내용"
    assert data["file_name"] == "view.txt"


def test_static_files_no_cache_header():
    response = _client().get("/")
    assert response.headers.get("cache-control") == "no-cache"
