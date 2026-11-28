"""shared/graph_store.py, shared/keyword_search.py 테스트."""

import os
import tempfile

import pytest

from shared import graph_store
from shared.graph_store import GraphRepository, normalize_name
from shared.keyword_search import BM25Index, extract_keywords, tokenize


@pytest.fixture
def db_path():
    path = os.path.join(tempfile.mkdtemp(), "g.db")
    conn = graph_store.connect(path)
    graph_store.init_schema(conn)
    conn.commit()
    conn.close()
    return path


def _write(path, doc_id, entities, relations):
    conn = graph_store.connect(path)
    graph_store.delete_doc_graph(conn, doc_id)
    graph_store.write_doc_graph(conn, doc_id, entities, relations)
    conn.commit()
    conn.close()


def test_normalize_name():
    assert normalize_name("  휴가 규정 ") == "휴가규정"
    assert normalize_name("NH-RAG") == "nh-rag"


def test_relations_deduplicated_and_endpoints_auto_created(db_path):
    rel = {"source": "인사팀", "target": "휴가규정", "type": "MANAGES"}
    _write(db_path, "a.txt", [{"name": "인사팀"}], [rel, rel, dict(rel, source="인사 팀")])
    repo = GraphRepository(db_path)
    results = repo.search_related(["휴가 규정"])
    assert len(results) == 1
    assert results[0]["source"] == "인사팀" and results[0]["doc_id"] == "a.txt"


def test_shared_entity_preserved_on_doc_delete(db_path):
    _write(db_path, "a.txt", [], [{"source": "인사팀", "target": "휴가규정"}])
    _write(db_path, "b.txt", [], [{"source": "인사팀", "target": "급여규정"}])
    conn = graph_store.connect(db_path)
    graph_store.delete_doc_graph(conn, "a.txt")
    conn.commit()
    names = {r[0] for r in conn.execute("SELECT norm_name FROM graph_entity")}
    conn.close()
    assert names == {"인사팀", "급여규정"}  # 휴가규정(고아)만 삭제


def test_partial_match(db_path):
    _write(db_path, "a.txt", [], [{"source": "연차휴가 규정", "target": "인사팀"}])
    results = GraphRepository(db_path).search_related(["연차휴가"])
    assert results and results[0]["source"] == "연차휴가 규정"


def test_tokenize_and_keywords_korean():
    tokens = tokenize("휴가 규정은 인사팀에서 관리합니다. NH-RAG 시스템")
    assert "휴가" in tokens and "규정" in tokens
    assert "nh" in tokens or "nh-rag" in tokens
    keywords = extract_keywords("인사팀의 휴가 규정 알려줘")
    assert any("휴가" in k for k in keywords)


def test_bm25_ranks_exact_term_first():
    rows = [
        ("c1", "d1", " ".join(tokenize("연차 휴가는 15일이며 인사팀에 신청한다"))),
        ("c2", "d2", " ".join(tokenize("출장비 정산은 재무팀 규정을 따른다"))),
        ("c3", "d3", " ".join(tokenize("보안 규정 제12조 외부 반출 금지"))),
    ]
    index = BM25Index().build(rows)
    assert index.search(tokenize("출장비 정산 방법"), 3)[0][0] == "c2"
    assert index.search(tokenize("제12조"), 3)[0][0] == "c3"
    assert index.search([], 3) == []
