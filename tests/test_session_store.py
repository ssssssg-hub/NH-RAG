"""backend/session_store.py 테스트."""

import os
import tempfile
import time

from backend.session_store import SessionStore


def _store(**kwargs):
    return SessionStore(os.path.join(tempfile.mkdtemp(), "chat.db"), **kwargs)


def test_persists_across_instances():
    path = os.path.join(tempfile.mkdtemp(), "chat.db")
    s1 = SessionStore(path)
    sid = s1.create_session()
    s1.add_message(sid, "user", "질문")
    s1.close()
    s2 = SessionStore(path)  # 서버 재시작
    assert s2.touch(sid)
    assert [m["content"] for m in s2.get_messages(sid)] == ["질문"]


def test_ttl_expiry():
    store = _store(ttl=1)
    sid = store.create_session()
    time.sleep(1.1)
    assert not store.touch(sid)
    new_sid, created = store.get_or_create(sid)
    assert created and new_sid != sid


def test_keeps_only_recent_turns():
    store = _store()
    sid = store.create_session()
    for i in range(50):
        store.add_message(sid, "user", f"q{i}")
        store.add_message(sid, "assistant", f"a{i}")
    msgs = store.get_messages(sid)
    assert len(msgs) == 40 and msgs[0]["content"] == "q30"


def test_max_sessions():
    store = _store(max_sessions=2)
    ids = [store.create_session() for _ in range(4)]
    store.cleanup()
    assert sum(store.touch(i) for i in ids) <= 2


def test_feedback_snapshot_and_validation():
    store = _store()
    sid = store.create_session()
    store.add_message(sid, "user", "휴가 며칠?")
    aid = store.add_message(sid, "assistant", "15일", [{"file_name": "a.txt"}])
    assert not store.add_feedback(sid, aid - 1, "up", None)  # user 메시지에는 불가
    assert not store.add_feedback("other", aid, "up", None)
    assert store.add_feedback(sid, aid, "down", "틀림")
    assert store.add_feedback(sid, aid, "up", None)  # 덮어쓰기
    rows = store.export_feedback()
    assert len(rows) == 1 and rows[0]["question"] == "휴가 며칠?" and rows[0]["rating"] == "up"
