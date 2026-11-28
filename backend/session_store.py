"""대화 세션/메시지/피드백 SQLite 저장소 (data/nh_rag_chat.db).

- 서버를 재시작해도 대화가 유지된다. 세션은 마지막 사용 후 SESSION_TTL이 지나면 삭제된다.
- 배치용 DB(nh_rag.db)와 파일을 분리해 --full 재임베딩이나 배치 쓰기의 영향을 받지 않는다.
- 인터페이스만 유지하면 Redis 등 다른 저장소로 교체할 수 있다 (NFR-BE03).
"""

import json
import os
import threading
import time
import uuid

from shared.graph_store import connect
from shared.config import CHAT_DB_PATH, HISTORY_MAX_TURNS, MAX_SESSIONS, SESSION_TTL

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_session (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    last_access REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    sources TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_message_session ON chat_message(session_id, id);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id INTEGER NOT NULL UNIQUE,
    rating TEXT NOT NULL,
    comment TEXT,
    question TEXT,
    answer TEXT,
    sources TEXT,
    created_at REAL NOT NULL
);
"""


class SessionStore:
    def __init__(self, db_path: str = CHAT_DB_PATH, ttl: int = SESSION_TTL, max_sessions: int = MAX_SESSIONS):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = connect(db_path)  # WAL + busy_timeout (배치용 DB와 같은 연결 설정)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._lock = threading.Lock()
        self._ttl, self._max_sessions = ttl, max_sessions

    def close(self):
        self._conn.close()

    # ── 세션 ──

    def cleanup(self):
        """만료 세션 삭제, 최대 세션 수 초과 시 오래된 세션부터 삭제."""
        with self._lock:
            cutoff = time.time() - self._ttl
            expired = [r["id"] for r in self._conn.execute("SELECT id FROM chat_session WHERE last_access < ?", (cutoff,))]
            count = self._conn.execute("SELECT COUNT(*) FROM chat_session").fetchone()[0] - len(expired)
            if count > self._max_sessions:
                expired += [r["id"] for r in self._conn.execute(
                    "SELECT id FROM chat_session WHERE last_access >= ? ORDER BY last_access LIMIT ?",
                    (cutoff, count - self._max_sessions))]
            for sid in expired:
                self._delete_session_locked(sid)
            self._conn.commit()

    def _delete_session_locked(self, sid: str):
        self._conn.execute("DELETE FROM chat_message WHERE session_id = ?", (sid,))
        self._conn.execute("DELETE FROM chat_session WHERE id = ?", (sid,))

    def create_session(self) -> str:
        self.cleanup()
        sid = uuid.uuid4().hex
        now = time.time()
        with self._lock:
            self._conn.execute("INSERT INTO chat_session (id, created_at, last_access) VALUES (?, ?, ?)", (sid, now, now))
            self._conn.commit()
        return sid

    def touch(self, sid: str | None) -> bool:
        """세션이 유효하면 접근 시각을 갱신하고 True. 없거나 만료되었으면 False."""
        if not sid:
            return False
        with self._lock:
            row = self._conn.execute("SELECT last_access FROM chat_session WHERE id = ?", (sid,)).fetchone()
            if row is None:
                return False
            if time.time() - row["last_access"] > self._ttl:
                self._delete_session_locked(sid)
                self._conn.commit()
                return False
            self._conn.execute("UPDATE chat_session SET last_access = ? WHERE id = ?", (time.time(), sid))
            self._conn.commit()
            return True

    def get_or_create(self, sid: str | None) -> tuple[str, bool]:
        """Returns: (session_id, 새로 생성 여부)"""
        if self.touch(sid):
            return sid, False
        return self.create_session(), True

    # ── 메시지 ──

    def get_messages(self, sid: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT m.id, m.role, m.content, m.sources, f.rating FROM chat_message m "
                "LEFT JOIN feedback f ON f.message_id = m.id WHERE m.session_id = ? ORDER BY m.id",
                (sid,),
            ).fetchall()
        messages = []
        for r in rows:
            msg = {"id": r["id"], "role": r["role"], "content": r["content"]}
            if r["sources"]:
                msg["sources"] = json.loads(r["sources"])
            if r["rating"]:
                msg["feedback"] = r["rating"]
            messages.append(msg)
        return messages

    def history_for_prompt(self, sid: str) -> list[dict]:
        """LLM에 전달할 이력 (role, content만)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM chat_message WHERE session_id = ? ORDER BY id", (sid,)).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]

    def add_message(self, sid: str, role: str, content: str, sources: list[dict] | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO chat_message (session_id, role, content, sources, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, role, content, json.dumps(sources, ensure_ascii=False) if sources else None, time.time()),
            )
            # 최근 20턴(40메시지)만 유지 (BR-B01)
            keep = HISTORY_MAX_TURNS * 2
            self._conn.execute(
                "DELETE FROM chat_message WHERE session_id = ? AND id NOT IN "
                "(SELECT id FROM chat_message WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
                (sid, sid, keep),
            )
            self._conn.commit()
            return cur.lastrowid

    def drop_last_turn(self, sid: str, question: str) -> int:
        """[다시 시도]용: 마지막 턴이 같은 질문(+ 끊긴 답변)이면 지운다. 지운 메시지 수를 반환한다.

        실패·끊김으로 남은 부분 답변 위에 같은 질문이 또 쌓이지 않게 한다 (이력에 Q, A', Q, A가 되는 것 방지).
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, role, content FROM chat_message WHERE session_id = ? ORDER BY id DESC LIMIT 2", (sid,)
            ).fetchall()
            drop = []
            if rows and rows[0]["role"] == "assistant" and len(rows) == 2 and rows[1]["role"] == "user" \
                    and rows[1]["content"].strip() == question.strip():
                drop = [rows[0]["id"], rows[1]["id"]]
            elif rows and rows[0]["role"] == "user" and rows[0]["content"].strip() == question.strip():
                drop = [rows[0]["id"]]
            if drop:
                self._conn.executemany("DELETE FROM chat_message WHERE id = ?", [(i,) for i in drop])
                self._conn.commit()
            return len(drop)

    def delete_message(self, message_id: int):
        with self._lock:
            self._conn.execute("DELETE FROM chat_message WHERE id = ?", (message_id,))
            self._conn.commit()

    # ── 피드백 ──

    def add_feedback(self, sid: str, message_id: int, rating: str, comment: str | None) -> bool:
        """assistant 메시지에 대한 피드백을 저장한다 (질문/답변/출처 스냅샷 포함). 같은 메시지는 덮어쓴다."""
        with self._lock:
            msg = self._conn.execute(
                "SELECT id, content, sources FROM chat_message WHERE id = ? AND session_id = ? AND role = 'assistant'",
                (message_id, sid),
            ).fetchone()
            if msg is None:
                return False
            question = self._conn.execute(
                "SELECT content FROM chat_message WHERE session_id = ? AND id < ? AND role = 'user' ORDER BY id DESC LIMIT 1",
                (sid, message_id),
            ).fetchone()
            self._conn.execute(
                "INSERT INTO feedback (session_id, message_id, rating, comment, question, answer, sources, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(message_id) DO UPDATE SET rating = excluded.rating, comment = excluded.comment, "
                "created_at = excluded.created_at",
                (sid, message_id, rating, comment, question["content"] if question else None,
                 msg["content"], msg["sources"], time.time()),
            )
            self._conn.commit()
            return True

    def export_feedback(self, rating: str | None = None) -> list[dict]:
        query = "SELECT * FROM feedback"
        params: tuple = ()
        if rating:
            query += " WHERE rating = ?"
            params = (rating,)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY created_at", params).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["sources"] = json.loads(item["sources"]) if item["sources"] else []
            result.append(item)
        return result
