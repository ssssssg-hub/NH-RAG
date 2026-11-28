"""집계(SQL) · 정확 일치(grep) · 제목 경로 맥락 · 자동 평가셋 테스트."""

import sqlite3
from datetime import date
from unittest.mock import MagicMock, patch

from shared.db import normalize_text


def _record_db(rows):
    from shared.db import SQLiteRepository  # noqa: F401 (스키마 확인용 import)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""CREATE TABLE record_index (chunk_id TEXT PRIMARY KEY, doc_id TEXT, file_name TEXT, date TEXT, md TEXT,
        month INTEGER, branch TEXT, requester TEXT, category TEXT, norm_text TEXT, text TEXT)""")
    for i, (md, branch, category, text) in enumerate(rows):
        conn.execute("INSERT INTO record_index VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (f"c{i}", "d", "log.csv", md, md, int(md[:2]), branch, None, category, normalize_text(text), text))
    return conn


ROWS = [
    ("12-01", "강남지점", "전자금융 > OTP", "OTP 비밀번호 오류로 잠김 문의"),
    ("12-01", "역삼지점", "전자금융 > OTP", "OTP 재발급 문의"),
    ("12-02", "강남지점", "카드 > 분실", "카드 분실 신고 문의"),
    ("12-03", "강남지점", "전자금융 > OTP", "OTP 잠김, E-1023 오류 표시"),
    ("11-30", "강남지점", "전자금융 > OTP", "OTP 잠김 문의"),
]


def test_aggregate_counts_groups_and_lists_exactly():
    from shared.aggregate import aggregate, describe_aggregate

    conn = _record_db(ROWS)
    r = aggregate(conn, "12월 OTP 문의 몇 건?")
    assert r["total"] == 3
    r = aggregate(conn, "12월 지점별 OTP 문의 건수")
    assert r["groups"] == [("강남지점", 2), ("역삼지점", 1)]
    r = aggregate(conn, "이번 달 강남지점 문의 몇 건?", today=date(2026, 12, 15))
    assert r["total"] == 3 and "12월" in r["conditions"]
    r = aggregate(conn, "E-1023 오류 몇 건이야?")
    assert r["total"] == 1  # 코드는 글자 그대로 조건
    r = aggregate(conn, "12/1 문의 전부 보여줘")
    assert r["total"] == 2 and len(r["items"]) == 2
    r = aggregate(conn, "12월에 가장 많이 들어온 문의 유형은?")
    assert r["groups"][0] == ("전자금융 > OTP", 3)
    text = describe_aggregate(r)
    assert "[집계 결과]" in text and "전자금융 > OTP 3건" in text
    # 집계 의도가 없으면 처리하지 않는다
    assert aggregate(conn, "OTP 잠김 해결 방법 알려줘") is None
    # 동의어 그룹도 조건에 반영 (어느 이름이든 포함)
    r = aggregate(conn, "12월 일회용비번 문의 몇 건", [{"term": "일회용비번", "aliases": ["OTP"], "canonical": "OTP"}])
    assert r["total"] == 3


def test_aggregate_category_fallback_when_no_categories():
    from shared.aggregate import aggregate

    conn = _record_db([(md, b, None, t) for md, b, _, t in ROWS])
    r = aggregate(conn, "가장 많이 들어온 문의 유형은?")
    assert r["groups"] == [] and r["items"] and "분류 정보가 없는" in r["note"]


def test_exact_targets_and_matching():
    from shared.exact_search import ExactMatcher, describe_exact, extract_exact_targets

    assert extract_exact_targets('오류코드 E-1023 / "원장 불일치" / 제12조의2 / 12/29 / 2,000원') == \
        ["원장 불일치", "제12조의2", "E-1023"]
    m = ExactMatcher()
    m.load([("a", "d", "E-1023 통장 프린터"), ("b", "d", "E-10235 다른 코드"), ("c", "d", "규정 제12조의2만"),
            ("e", "d", "제12조 본문"), ("f", "d", "원장 불일치 발생")])
    assert m.find(["e1023"])[0] == ["a"]  # 구분 기호/대소문자 무시, 다른 코드의 일부는 제외
    assert m.find(["제12조"])[0] == ["e"]  # 제12조의2와 구분
    assert m.find(["원장 불일치"])[0] == ["f"]
    ids, counts = m.find(["E-9999"])
    assert ids == [] and "찾을 수 없습니다" in describe_exact(counts)


def test_search_puts_exact_and_aggregate_blocks_first():
    with patch("backend.rag_engine.ChromaRepository") as chroma_cls, \
         patch("backend.rag_engine.GraphRepository") as graph_cls, \
         patch("backend.rag_engine.OpenAI"), patch("backend.rag_engine.AsyncOpenAI"):
        chroma = MagicMock(count=MagicMock(return_value=0))
        chroma.get_by_ids.return_value = {"ids": ["x"], "documents": ["E-1023 용지 걸림 → 프린터 리셋"],
                                          "metadatas": [{"doc_id": "codes.md", "file_name": "codes.md"}]}
        chroma_cls.return_value = chroma
        graph_cls.return_value = MagicMock(search_related=MagicMock(return_value=[]))
        from backend.rag_engine import RAGEngine

        engine = RAGEngine()
    engine._keywords = MagicMock(search=MagicMock(return_value=[]))
    engine._exact.load([("x", "codes.md", "E-1023 용지 걸림 → 프린터 리셋")])
    with patch("backend.rag_engine.embed_text", side_effect=Exception("no vector")):
        context, sources = engine.search("e1023 뜨면 어떻게 해?")
    assert context.startswith("[정확 일치 검색]")
    assert "E-1023 용지 걸림" in context and sources[0].doc_id == "codes.md"


def test_heading_path_context_header():
    from batch.embedding import chunk_segments
    from shared.parsers import Segment

    reg = "제1장 총칙\n제1조(목적) 출장 여비를 정한다.\n" + "설명 " * 400 + "\n제2장 여비\n제5조(숙박비) 실비 지급.\n" + "내용 " * 400
    chunks = chunk_segments([Segment(reg)], ".txt", title="여비규정")
    assert chunks[0].text.startswith("[여비규정 > 제1장 총칙")
    assert any(c.text.startswith("[여비규정 > 제2장 여비") for c in chunks)
    assert all(c.text[c.prefix_len:].strip() for c in chunks)  # 접두어를 빼면 원문
    # 제목이 없는 문서도 문서명은 붙는다
    plain = chunk_segments([Segment("일반 문장입니다. " * 50)], ".txt", title="공지")
    assert plain[0].text.startswith("[공지]\n")


def test_chunk_rank_and_eval_set_generation():
    from scripts.build_eval_set import generate
    from scripts.eval_retrieval import chunk_rank

    ctx = "\n\n[문서 1: a · 기록]\n첫 번째 기록 본문\n\n[문서 1: a · 기록]\n두 번째 기록 OTP 잠김 본문"
    assert chunk_rank(ctx, "두 번째 기록 OTP 잠김") == 2
    assert chunk_rank(ctx, "없는 내용") is None

    client = MagicMock()
    client.chat.completions.create.return_value = MagicMock(choices=[MagicMock(message=MagicMock(
        content='<think>고민</think>[{"id": 1, "question": "강남지점 OTP 잠긴 건 어떻게 했어?"}]'))])
    chunks = [{"id": "c1", "body": "강남지점 OTP 비밀번호 오류로 잠김 → 재발급 안내", "meta": {"file_name": "log.txt", "record": 1}}]
    with patch("batch.embedding.get_llm_client", return_value=client):
        items = generate(chunks, workers=1)
    assert items == [{"question": "강남지점 OTP 잠긴 건 어떻게 했어?", "answer_files": ["log.txt"], "answer_chunks": ["c1"],
                      "answer_snippet": "강남지점 OTP 비밀번호 오류로 잠김 → 재발급 안내", "kind": "record", "source": "auto"}]


def test_aggregate_uses_rewritten_question_only_when_original_has_no_conditions():
    from shared.aggregate import aggregate

    conn = _record_db(ROWS)
    # "그 중 몇 건이야?" → 앞 대화로 재작성된 질문의 조건 사용
    r = aggregate(conn, "그 중 몇 건이야?", condition_query="12월 강남지점 OTP 문의 몇 건")
    assert r["total"] == 2
    # 원래 질문에 조건이 있으면 그 조건 그대로 (재작성 질문을 넘기지 않음은 엔진이 결정)
    r = aggregate(conn, "12월 역삼지점 문의 몇 건?")
    assert r["total"] == 1


def test_retry_drops_previous_failed_turn(tmp_path):
    from backend.session_store import SessionStore

    store = SessionStore(str(tmp_path / "chat.db"))
    sid = store.create_session()
    store.add_message(sid, "user", "첫 질문")
    store.add_message(sid, "assistant", "첫 답")
    store.add_message(sid, "user", "OTP 잠김 처리?")
    store.add_message(sid, "assistant", "끊긴 부분 답")
    assert store.drop_last_turn(sid, "다른 질문") == 0  # 다른 질문이면 지우지 않음
    assert store.drop_last_turn(sid, "OTP 잠김 처리?") == 2
    assert [m["content"] for m in store.history_for_prompt(sid)] == ["첫 질문", "첫 답"]
    store.add_message(sid, "user", "답 없이 실패한 질문")
    assert store.drop_last_turn(sid, "답 없이 실패한 질문") == 1


def test_chat_retry_flag_and_search_terms_info():
    from fastapi.testclient import TestClient

    import backend.app as app_module

    with patch.object(app_module, "rag_engine") as engine:
        def fake_search(query, history, info=None):
            if info is not None:
                info["terms"] = [{"term": "업무시스템", "aliases": ["계정계"]}]
            return "ctx", []

        async def stream(*_a, **_k):
            yield {"event": "token", "data": "답"}
        engine.search.side_effect = fake_search
        engine.generate_stream = stream
        client = TestClient(app_module.app)
        sid = client.post("/api/chat/new").json()["session_id"]
        app_module.sessions.add_message(sid, "user", "업무시스템 로그인 안 됨")
        app_module.sessions.add_message(sid, "assistant", "끊긴 답")
        res = client.post("/api/chat", json={"message": "업무시스템 로그인 안 됨", "session_id": sid, "retry": True})
        assert '"terms": [{"term": "업무시스템"' in res.text  # 검색이 계산한 확장을 그대로 화면에 전달
        history = client.get("/api/chat/history", params={"session_id": sid}).json()["messages"]
        assert [m["content"] for m in history] == ["업무시스템 로그인 안 됨", "답"]  # 실패 턴은 교체됨


def test_read_write_lock_waits_for_readers():
    import threading
    import time

    from backend.rag_engine import _ReadWriteLock

    lock, order = _ReadWriteLock(), []

    def reader():
        with lock.read():
            time.sleep(0.2)
            order.append("read-done")

    t = threading.Thread(target=reader)
    t.start()
    time.sleep(0.05)
    with lock.write():
        order.append("write")
    t.join()
    assert order == ["read-done", "write"]  # 재적재는 진행 중인 검색이 끝난 뒤
