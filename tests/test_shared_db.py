"""shared/db.py SQLite 테스트. (데이터 경로는 conftest.py에서 임시 디렉토리로 고정)"""

import os
import tempfile

import pytest

from shared.db import SQLiteRepository


@pytest.fixture
def sqlite_repo():
    path = os.path.join(tempfile.mkdtemp(), "test.db")
    repo = SQLiteRepository(path)
    yield repo
    repo.close()


def test_never_uses_real_data_dir():
    from shared.config import PROJECT_ROOT, SQLITE_DB_PATH

    assert not os.path.realpath(SQLITE_DB_PATH).startswith(os.path.realpath(PROJECT_ROOT / "data"))


def test_save_and_get_doc_meta(sqlite_repo):
    sqlite_repo.save_doc_meta("doc1", "/path/doc1.txt", "abc123", ".txt", "embedded", 5)
    assert sqlite_repo.get_all_doc_hashes()["doc1"] == "abc123"


def test_error_docs_are_retried(sqlite_repo):
    sqlite_repo.save_doc_meta("bad", "/path/bad.txt", "hash", ".txt", "error", 0, "실패 사유")
    assert sqlite_repo.get_all_doc_hashes()["bad"] == ""  # 해시 불일치 → 다음 실행에서 재처리


def test_delete_doc_meta(sqlite_repo):
    sqlite_repo.save_doc_meta("doc2", "/path/doc2.txt", "def456", ".txt", "embedded", 3)
    sqlite_repo.delete_doc_meta("doc2")
    assert "doc2" not in sqlite_repo.get_all_doc_hashes()


def test_save_document_is_atomic_and_replaces(sqlite_repo):
    sqlite_repo.save_document("d", "/p/d.txt", "h1", ".txt", ["d##0"], [["휴가", "규정"]],
                              [{"name": "휴가 규정"}], [{"source": "휴가 규정", "target": "인사팀", "type": "MANAGES"}])
    sqlite_repo.save_document("d", "/p/d.txt", "h2", ".txt", ["d##0", "d##1"], [["a"], ["b"]], [], [])
    rows = sqlite_repo.iter_chunk_tokens()
    assert {r["chunk_id"] for r in rows} == {"d##0", "d##1"}
    s = sqlite_repo.status_summary()
    assert s["relations"] == 0 and s["entities"] == 0
    assert sqlite_repo.get_all_doc_hashes()["d"] == "h2"


def test_save_batch_log_and_version(sqlite_repo):
    sqlite_repo.save_batch_log("run1", "incremental", 10, 8, 1, 1, 0, "2026-01-01T00:00:00Z")
    assert sqlite_repo.latest_batch_finished() is not None


def test_reset_keeps_batch_log(sqlite_repo):
    sqlite_repo.save_doc_meta("doc3", "/path/doc3.txt", "ghi789", ".txt", "embedded", 2)
    sqlite_repo.save_batch_log("run2", "full", 1, 1, 0, 0, 0, "2026-01-01T00:00:00Z")
    sqlite_repo.set_embedding_info("local:kure-v1", 1024)
    sqlite_repo.reset()
    assert sqlite_repo.get_all_doc_hashes() == {}
    assert sqlite_repo.get_embedding_info() is None
    assert len(sqlite_repo.status_summary()["runs"]) == 1
