"""SQLite 기반 지식 그래프 저장소 (KùzuDB 대체).

이 프로젝트는 그래프를 "엔티티의 1-hop 관계 조회"에만 사용하므로 SQLite 테이블로 충분하다.
- WAL 모드: 서버(읽기)와 배치(쓰기)가 동시에 DB를 열어도 충돌하지 않는다.
- 문서 메타데이터/키워드 토큰과 같은 DB 파일에 있어 문서 단위 트랜잭션으로 원자적으로 저장된다.

스키마:
  graph_entity(id, name, norm_name UNIQUE, type)
  graph_entity_doc(entity_id, doc_id)              엔티티가 등장한 문서 (공유 엔티티 보존용)
  graph_relation(src_id, dst_id, rel_type, doc_id)  관계 (UNIQUE로 중복 방지)
"""

import logging
import sqlite3
import threading

from shared.text import normalize_text

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_entity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    norm_name TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL DEFAULT 'CONCEPT'
);
CREATE TABLE IF NOT EXISTS graph_entity_doc (
    entity_id INTEGER NOT NULL,
    doc_id TEXT NOT NULL,
    PRIMARY KEY (entity_id, doc_id)
);
CREATE TABLE IF NOT EXISTS graph_relation (
    src_id INTEGER NOT NULL,
    dst_id INTEGER NOT NULL,
    rel_type TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    UNIQUE (src_id, dst_id, rel_type, doc_id)
);
CREATE INDEX IF NOT EXISTS idx_graph_entity_doc_doc ON graph_entity_doc(doc_id);
CREATE INDEX IF NOT EXISTS idx_graph_relation_src ON graph_relation(src_id);
CREATE INDEX IF NOT EXISTS idx_graph_relation_dst ON graph_relation(dst_id);
CREATE INDEX IF NOT EXISTS idx_graph_relation_doc ON graph_relation(doc_id);
"""



def normalize_name(name: str) -> str:
    """엔티티명 정규화: 앞뒤 공백 제거, 내부 공백 제거, 소문자.

    한국어는 띄어쓰기가 들쭉날쭉하므로("휴가 규정" / "휴가규정") 공백을 모두 제거한다.
    """
    return normalize_text(name)


def connect(db_path: str) -> sqlite3.Connection:
    """WAL + busy_timeout이 적용된 SQLite 연결을 만든다."""
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# ── 쓰기 (배치) : 호출자가 트랜잭션을 관리한다 ──────────────


def _upsert_entity(conn: sqlite3.Connection, name: str, etype: str) -> int | None:
    norm = normalize_name(name)
    if not norm:
        return None
    row = conn.execute("SELECT id FROM graph_entity WHERE norm_name = ?", (norm,)).fetchone()
    if row:
        return row[0]
    cur = conn.execute(
        "INSERT INTO graph_entity (name, norm_name, type) VALUES (?, ?, ?)",
        (name.strip(), norm, etype or "CONCEPT"),
    )
    return cur.lastrowid


def write_doc_graph(conn: sqlite3.Connection, doc_id: str, entities: list[dict], relations: list[dict]) -> tuple[int, int]:
    """문서의 엔티티/관계를 저장한다. 관계 끝점 엔티티가 없으면 자동 생성한다.

    Returns: (엔티티 수, 관계 수)
    """
    ids: dict[str, int] = {}
    for ent in entities:
        name = ent.get("name", "")
        eid = _upsert_entity(conn, name, ent.get("type", "CONCEPT"))
        if eid is not None:
            ids[normalize_name(name)] = eid

    rel_count = 0
    for rel in relations:
        src_name, dst_name = rel.get("source", ""), rel.get("target", "")
        src_id = ids.get(normalize_name(src_name)) or _upsert_entity(conn, src_name, "CONCEPT")
        dst_id = ids.get(normalize_name(dst_name)) or _upsert_entity(conn, dst_name, "CONCEPT")
        if src_id is None or dst_id is None or src_id == dst_id:
            continue
        ids.setdefault(normalize_name(src_name), src_id)
        ids.setdefault(normalize_name(dst_name), dst_id)
        cur = conn.execute(
            "INSERT OR IGNORE INTO graph_relation (src_id, dst_id, rel_type, doc_id) VALUES (?, ?, ?, ?)",
            (src_id, dst_id, rel.get("type") or "RELATED_TO", doc_id),
        )
        rel_count += cur.rowcount

    conn.executemany(
        "INSERT OR IGNORE INTO graph_entity_doc (entity_id, doc_id) VALUES (?, ?)",
        [(eid, doc_id) for eid in set(ids.values())],
    )
    return len(set(ids.values())), rel_count


def delete_doc_graph(conn: sqlite3.Connection, doc_id: str) -> None:
    """문서의 관계/엔티티-문서 매핑을 지우고, 어디에도 연결되지 않은 고아 엔티티만 삭제한다.

    다른 문서에도 등장하는 공유 엔티티는 보존된다.
    """
    conn.execute("DELETE FROM graph_relation WHERE doc_id = ?", (doc_id,))
    conn.execute("DELETE FROM graph_entity_doc WHERE doc_id = ?", (doc_id,))
    conn.execute(
        "DELETE FROM graph_entity WHERE id NOT IN (SELECT entity_id FROM graph_entity_doc) "
        "AND id NOT IN (SELECT src_id FROM graph_relation) "
        "AND id NOT IN (SELECT dst_id FROM graph_relation)"
    )


def reset_graph(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM graph_relation")
    conn.execute("DELETE FROM graph_entity_doc")
    conn.execute("DELETE FROM graph_entity")


# ── 읽기 (서버) ───────────────────────────────────────────


class GraphRepository:
    """그래프 검색용 저장소. 스레드별 연결을 사용하며, 실패 시 빈 결과를 반환한다 (Graceful Degradation)."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._local = threading.local()
        try:
            conn = self._conn()
            init_schema(conn)
            conn.commit()
            self._available = True
        except Exception as e:
            logger.warning(f"그래프 저장소 초기화 실패 (Graph 검색 비활성화): {e}")
            self._available = False

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self._db_path)
            self._local.conn = conn
        return conn

    @property
    def available(self) -> bool:
        return self._available

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _match_entities(self, keywords: list[str], partial_limit: int = 5, partial_min_len: int = 3) -> list[int]:
        """키워드에 매칭되는 엔티티 id를 우선순위대로 반환한다.

        1순위: 정규화 이름 완전 일치
        2순위: partial_min_len자 이상 키워드의 부분 일치(엔티티명이 키워드를 포함).
               "규정"처럼 짧고 흔한 단어가 무관한 엔티티("보안 규정")에 걸리지 않도록 짧은 키워드는 제외한다.
        """
        conn = self._conn()
        norms = [n for n in dict.fromkeys(normalize_name(k) for k in keywords) if n]
        if not norms:
            return []
        ordered: list[int] = []
        placeholders = ",".join("?" * len(norms))
        exact = {row["norm_name"]: row["id"] for row in conn.execute(
            f"SELECT id, norm_name FROM graph_entity WHERE norm_name IN ({placeholders})", norms
        )}
        for n in norms:
            if n in exact:
                ordered.append(exact[n])
        for n in norms:
            if len(n) < partial_min_len:
                continue
            pattern = "%" + n.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for row in conn.execute(
                "SELECT id FROM graph_entity WHERE norm_name LIKE ? ESCAPE '\\' AND norm_name != ? "
                "ORDER BY length(norm_name) LIMIT ?",
                (pattern, n, partial_limit),
            ):
                if row["id"] not in ordered:
                    ordered.append(row["id"])
        return ordered

    def search_related(self, entity_names: list[str], top_k: int = 5, partial_min_len: int = 3) -> list[dict]:
        """키워드로 엔티티를 찾고 1-hop 관계(양방향)를 반환한다. 트리플은 중복 제거된다."""
        if not self._available or not entity_names:
            return []
        try:
            conn = self._conn()
            results, seen = [], set()
            for eid in self._match_entities(entity_names, partial_min_len=partial_min_len):
                rows = conn.execute(
                    "SELECT a.name AS source, r.rel_type AS rel_type, b.name AS target, b.type AS target_type, r.doc_id AS doc_id "
                    "FROM graph_relation r JOIN graph_entity a ON a.id = r.src_id JOIN graph_entity b ON b.id = r.dst_id "
                    "WHERE r.src_id = ? "
                    "UNION ALL "
                    "SELECT a.name, r.rel_type, b.name, b.type, r.doc_id "
                    "FROM graph_relation r JOIN graph_entity a ON a.id = r.src_id JOIN graph_entity b ON b.id = r.dst_id "
                    "WHERE r.dst_id = ? LIMIT ?",
                    (eid, eid, top_k),
                ).fetchall()
                for row in rows:
                    key = (row["source"], row["rel_type"], row["target"], row["doc_id"])
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append({
                        "source": row["source"], "rel_type": row["rel_type"], "rel_subtype": row["rel_type"],
                        "target": row["target"], "target_type": row["target_type"], "doc_id": row["doc_id"],
                    })
            return results
        except Exception as e:
            logger.warning(f"그래프 검색 실패 (Vector/BM25만 사용): {e}")
            return []
