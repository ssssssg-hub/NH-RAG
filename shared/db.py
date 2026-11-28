"""DB 접근 모듈 - ChromaDB, SQLite.

- ChromaDB: 벡터 임베딩 저장/검색 (코사인 유사도)
- SQLite(nh_rag.db): 문서 메타데이터, 배치 이력, 키워드 토큰(BM25), 지식 그래프
  → 한 문서의 메타/토큰/그래프는 하나의 트랜잭션으로 저장되어 원자적으로 반영된다.
"""

import json
import logging
import os
from datetime import datetime, timezone

import chromadb
from chromadb.config import Settings as ChromaSettings

from shared import graph_store
from shared.text import normalize_text  # noqa: F401  (기존 import 경로 유지: from shared.db import normalize_text)
from shared.config import CHROMA_COLLECTION_NAME, CHROMA_PERSIST_DIR, SQLITE_DB_PATH

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── ChromaDB ──────────────────────────────────────────────


def _clear_chroma_system_cache():
    """같은 경로로 PersistentClient를 다시 만들 때 이전 시스템 캐시를 비운다."""
    for path in ("chromadb.api.shared_system_client", "chromadb.api.client"):
        try:
            module = __import__(path, fromlist=["SharedSystemClient"])
            module.SharedSystemClient.clear_system_cache()
            return
        except Exception:
            continue


class ChromaRepository:
    def __init__(self):
        os.makedirs(CHROMA_PERSIST_DIR, exist_ok=True)
        self._open()

    def _open(self):
        # 내부망: 사용 통계 전송(외부 접속) 비활성화
        self._client = chromadb.PersistentClient(
            path=CHROMA_PERSIST_DIR, settings=ChromaSettings(anonymized_telemetry=False))
        # hnsw:space=cosine → 코사인 유사도 기반 ANN 인덱스
        self._collection = self._client.get_or_create_collection(
            name=CHROMA_COLLECTION_NAME, metadata={"hnsw:space": "cosine"}
        )

    def reload(self):
        """다른 프로세스(배치)가 쓴 데이터를 반영하기 위해 클라이언트를 다시 연다."""
        _clear_chroma_system_cache()
        self._open()

    def count(self) -> int:
        return self._collection.count()

    def upsert(self, doc_id: str, chunk_ids: list[str], texts: list[str], embeddings: list[list[float]], metadatas: list[dict]):
        try:
            max_batch = self._client.get_max_batch_size()
        except Exception:
            max_batch = 1000
        for start in range(0, len(chunk_ids), max_batch):
            end = start + max_batch
            self._collection.upsert(
                ids=chunk_ids[start:end], documents=texts[start:end],
                embeddings=embeddings[start:end], metadatas=metadatas[start:end],
            )

    def search(self, embedding: list[float], top_k: int = 5, where: dict | None = None) -> dict:
        """where: 메타데이터 조건 (예: {"md": "12-29"}) - 날짜/지점이 지정된 질문에서 해당 기록만 검색."""
        n = min(top_k, self.count())
        if n <= 0:
            return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}
        kwargs = {"where": where} if where else {}
        return self._collection.query(
            query_embeddings=[embedding], n_results=n, include=["documents", "metadatas", "distances"], **kwargs
        )

    def iter_all(self, include: list[str], page: int = 2000):
        """전체 청크를 페이지 단위로 읽는다 (용어 사전 구축용)."""
        offset = 0
        while True:
            got = self._collection.get(include=include, limit=page, offset=offset)
            if not got.get("ids"):
                break
            yield got
            if len(got["ids"]) < page:
                break
            offset += page

    def ids_by_doc(self, doc_id: str) -> set[str]:
        return set(self._collection.get(where={"doc_id": doc_id}, include=[]).get("ids", []))

    def delete_ids(self, ids: list[str]):
        for start in range(0, len(ids), 1000):
            self._collection.delete(ids=ids[start:start + 1000])

    def update_metadatas(self, ids: list[str], metadatas: list[dict]):
        """임베딩은 그대로 두고 메타데이터만 갱신 (기록 순서가 바뀐 경우 등)."""
        for start in range(0, len(ids), 1000):
            self._collection.update(ids=ids[start:start + 1000], metadatas=metadatas[start:start + 1000])

    def search_in_doc(self, embedding: list[float], doc_id: str, n: int = 1) -> dict:
        """특정 문서 안에서 질의와 가장 가까운 청크를 찾는다 (Graph가 찾은 문서의 청크 보충용)."""
        return self._collection.query(
            query_embeddings=[embedding], n_results=n, where={"doc_id": doc_id},
            include=["documents", "metadatas", "distances"],
        )

    def get_by_ids(self, ids: list[str]) -> dict:
        if not ids:
            return {"ids": [], "documents": [], "metadatas": []}
        return self._collection.get(ids=ids, include=["documents", "metadatas"])

    def delete_by_doc(self, doc_id: str):
        try:
            self._collection.delete(where={"doc_id": doc_id})
        except Exception as e:
            logger.warning(f"ChromaDB 삭제 실패 (doc_id={doc_id}): {e}")

    def reset(self):
        """컬렉션을 삭제 후 재생성하여 전체 데이터를 초기화한다."""
        try:
            self._client.delete_collection(CHROMA_COLLECTION_NAME)
        except Exception:
            pass
        self._collection = self._client.get_or_create_collection(
            name=CHROMA_COLLECTION_NAME, metadata={"hnsw:space": "cosine"}
        )


# ── SQLite ────────────────────────────────────────────────


class SQLiteRepository:
    """문서 메타데이터, 배치 이력, 키워드 토큰, 지식 그래프를 관리한다.

    document_meta: 증분 임베딩을 위한 파일 해시 및 상태 추적
    batch_log: 배치 실행 결과 기록
    chunk_tokens: BM25 키워드 검색용 형태소 토큰
    kv: 임베딩 모델 서명 등 설정값
    graph_*: 지식 그래프 (shared/graph_store.py)
    """

    def __init__(self, db_path: str = SQLITE_DB_PATH):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = graph_store.connect(db_path)
        self._init_tables()

    def _init_tables(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS document_meta (
                doc_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                file_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'embedded',
                chunk_count INTEGER DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS batch_log (
                run_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                total_files INTEGER,
                processed INTEGER,
                skipped INTEGER,
                failed INTEGER,
                deleted INTEGER,
                started_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE IF NOT EXISTS chunk_tokens (
                chunk_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                tokens TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chunk_tokens_doc ON chunk_tokens(doc_id);
            -- 문의·조치 기록 꼬리표 (집계 질문용: "이번 달 OTP 문의 몇 건", "지점별 건수")
            CREATE TABLE IF NOT EXISTS record_index (
                chunk_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                file_name TEXT,
                date TEXT,
                md TEXT,
                month INTEGER,
                branch TEXT,
                requester TEXT,
                category TEXT,
                norm_text TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_record_doc ON record_index(doc_id);
            CREATE INDEX IF NOT EXISTS idx_record_month ON record_index(month);
            CREATE INDEX IF NOT EXISTS idx_record_md ON record_index(md);
            CREATE INDEX IF NOT EXISTS idx_record_branch ON record_index(branch);
            CREATE TABLE IF NOT EXISTS kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(document_meta)")}
        if "error_message" not in cols:
            self._conn.execute("ALTER TABLE document_meta ADD COLUMN error_message TEXT")
        # 청크 원문 (정확 일치 검색용). 이전 버전 데이터는 비어 있고 다음 배치에서 채워진다
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(chunk_tokens)")}
        if "text" not in cols:
            self._conn.execute("ALTER TABLE chunk_tokens ADD COLUMN text TEXT")
        graph_store.init_schema(self._conn)
        from shared import terms as _terms

        _terms.init_schema(self._conn)
        self._conn.commit()

    # ── 문서 메타 ──

    def save_doc_meta(self, doc_id: str, file_path: str, file_hash: str, file_type: str, status: str,
                      chunk_count: int, error_message: str | None = None, commit: bool = True):
        self._conn.execute(
            "INSERT OR REPLACE INTO document_meta "
            "(doc_id, file_path, file_hash, file_type, status, chunk_count, updated_at, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, file_path, file_hash, file_type, status, chunk_count, _now(), error_message),
        )
        if commit:
            self._conn.commit()

    def save_document(self, doc_id: str, file_path: str, file_hash: str, file_type: str,
                      chunk_ids: list[str], chunk_tokens: list[list[str]],
                      entities: list[dict], relations: list[dict],
                      chunk_texts: list[str] | None = None, records: list[dict | None] | None = None) -> tuple[int, int]:
        """문서의 키워드 토큰 + 그래프 + 메타를 하나의 트랜잭션으로 저장한다 (NFR-B03 원자성).

        Returns: (엔티티 수, 관계 수)
        """
        conn = self._conn
        try:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM chunk_tokens WHERE doc_id = ?", (doc_id,))
            texts = chunk_texts or [None] * len(chunk_ids)
            conn.executemany(
                "INSERT OR REPLACE INTO chunk_tokens (chunk_id, doc_id, tokens, text) VALUES (?, ?, ?, ?)",
                [(cid, doc_id, " ".join(toks), txt) for cid, toks, txt in zip(chunk_ids, chunk_tokens, texts)],
            )
            conn.execute("DELETE FROM record_index WHERE doc_id = ?", (doc_id,))
            if records:
                rows = []
                for cid, rec, txt in zip(chunk_ids, records, texts):
                    if rec is None:
                        continue
                    body = txt or ""
                    rows.append((cid, doc_id, rec.get("file_name"), rec.get("date"), rec.get("md"), rec.get("month"),
                                 rec.get("branch"), rec.get("requester"), rec.get("category"), normalize_text(body), body))
                conn.executemany(
                    "INSERT OR REPLACE INTO record_index (chunk_id, doc_id, file_name, date, md, month, branch, requester, "
                    "category, norm_text, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            graph_store.delete_doc_graph(conn, doc_id)
            counts = graph_store.write_doc_graph(conn, doc_id, entities, relations)
            self.save_doc_meta(doc_id, file_path, file_hash, file_type, "embedded", len(chunk_ids), None, commit=False)
            conn.commit()
            return counts
        except Exception:
            conn.rollback()
            raise

    def get_all_doc_hashes(self) -> dict[str, str]:
        """증분 임베딩 시 변경 감지를 위해 기존 문서의 해시를 조회한다.

        error/partial(그래프 미완료) 문서는 빈 해시를 반환해 다음 실행에서 "변경됨"으로 판정되어 재시도된다 (NFR-B02).
        """
        rows = self._conn.execute(
            "SELECT doc_id, CASE WHEN status IN ('error', 'partial') THEN '' ELSE file_hash END AS file_hash "
            "FROM document_meta WHERE status != 'deleted'"
        ).fetchall()
        return {row["doc_id"]: row["file_hash"] for row in rows}

    def get_doc(self, doc_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM document_meta WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def delete_doc_meta(self, doc_id: str):
        """문서의 메타/토큰/그래프를 모두 삭제한다."""
        conn = self._conn
        try:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM chunk_tokens WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM record_index WHERE doc_id = ?", (doc_id,))
            graph_store.delete_doc_graph(conn, doc_id)
            conn.execute("DELETE FROM document_meta WHERE doc_id = ?", (doc_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # ── 키워드 토큰 ──

    def iter_chunk_tokens(self):
        return self._conn.execute("SELECT chunk_id, doc_id, tokens, text FROM chunk_tokens").fetchall()

    def update_chunk_tokens(self, rows: list[tuple[str, list[str]]]):
        """(chunk_id, tokens) 목록으로 키워드 토큰만 갱신한다 (토큰 규칙 변경 시 재색인용)."""
        self._conn.executemany("UPDATE chunk_tokens SET tokens = ? WHERE chunk_id = ?",
                               [(" ".join(toks), cid) for cid, toks in rows])
        self._conn.commit()

    def get_tokenizer(self) -> str | None:
        return self.get_kv("tokenizer")

    def set_tokenizer(self, name: str):
        self.set_kv("tokenizer", name)

    # ── 배치 이력 ──

    def save_batch_log(self, run_id: str, mode: str, total_files: int, processed: int, skipped: int, failed: int, deleted: int, started_at: str):
        self._conn.execute(
            "INSERT INTO batch_log (run_id, mode, total_files, processed, skipped, failed, deleted, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, mode, total_files, processed, skipped, failed, deleted, started_at, _now()),
        )
        self._conn.commit()

    def latest_batch_finished(self) -> str | None:
        row = self._conn.execute("SELECT MAX(finished_at) AS f FROM batch_log").fetchone()
        return row["f"] if row else None

    def status_summary(self, recent_runs: int = 5) -> dict:
        counts = {row["status"]: row["n"] for row in self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM document_meta GROUP BY status")}
        errors = [dict(r) for r in self._conn.execute(
            "SELECT doc_id, error_message, updated_at FROM document_meta WHERE status IN ('error', 'partial') ORDER BY doc_id")]
        runs = [dict(r) for r in self._conn.execute(
            "SELECT * FROM batch_log ORDER BY started_at DESC LIMIT ?", (recent_runs,))]
        graph = self._conn.execute(
            "SELECT (SELECT COUNT(*) FROM graph_entity) AS entities, (SELECT COUNT(*) FROM graph_relation) AS relations"
        ).fetchone()
        chunks = self._conn.execute("SELECT COUNT(*) AS n FROM chunk_tokens").fetchone()["n"]
        return {"counts": counts, "errors": errors, "runs": runs,
                "entities": graph["entities"], "relations": graph["relations"], "chunks": chunks}

    # ── 설정값 ──

    @property
    def conn(self):
        return self._conn

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str):
        self._conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))
        self._conn.commit()

    def get_embedding_info(self) -> dict | None:
        value = self.get_kv("embedding")
        return json.loads(value) if value else None

    def set_embedding_info(self, signature: str, dim: int):
        self.set_kv("embedding", json.dumps({"signature": signature, "dim": dim}))

    # ── 초기화 ──

    def reset(self):
        """문서 메타/토큰/그래프를 초기화한다. 실행 이력(batch_log)은 보존한다."""
        conn = self._conn
        conn.execute("DELETE FROM document_meta")
        conn.execute("DELETE FROM chunk_tokens")
        conn.execute("DELETE FROM record_index")
        conn.execute("DELETE FROM kv WHERE key = 'embedding'")
        graph_store.reset_graph(conn)
        conn.commit()

    def close(self):
        self._conn.close()
