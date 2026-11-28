"""batch/batch.py CLI 및 오케스트레이션 테스트."""

import os
import tempfile
from unittest.mock import MagicMock, patch

from batch.embedding import ExtractedEntity, ExtractedRelation, ExtractionResult


def _sqlite(path=None):
    from shared.db import SQLiteRepository

    return SQLiteRepository(path or os.path.join(tempfile.mkdtemp(), "b.db"))


@patch("batch.batch.ChromaRepository")
@patch("batch.batch.SQLiteRepository")
@patch("batch.batch.scan_directory", return_value=({}, []))
def test_run_full_mode_empty(_, mock_sqlite_cls, mock_chroma_cls):
    mock_sqlite = MagicMock()
    mock_sqlite_cls.return_value = mock_sqlite
    mock_chroma = MagicMock()
    mock_chroma_cls.return_value = mock_chroma

    from batch.batch import run

    assert run(full=True) == 0
    mock_chroma.reset.assert_called_once()
    mock_sqlite.reset.assert_called_once()


@patch("batch.batch.ChromaRepository")
@patch("batch.batch.SQLiteRepository")
@patch("batch.batch.detect_changes")
@patch("batch.batch.scan_directory", return_value=({"doc1": "/x/doc1.txt"}, []))
def test_run_incremental_no_changes(_, mock_detect, mock_sqlite_cls, mock_chroma_cls):
    mock_detect.return_value = {"new": [], "modified": [], "deleted": [], "unchanged": ["doc1"]}
    mock_sqlite = MagicMock()
    mock_sqlite.get_embedding_info.return_value = {"signature": "x"}
    mock_sqlite_cls.return_value = mock_sqlite
    mock_chroma_cls.return_value = MagicMock()

    with patch("batch.batch.model_signature", return_value="x"):
        from batch.batch import run

        assert run(full=False) == 0
    mock_sqlite.save_batch_log.assert_called_once()


@patch("batch.batch.ChromaRepository")
@patch("batch.batch.SQLiteRepository")
def test_run_aborts_on_embedding_model_mismatch(mock_sqlite_cls, mock_chroma_cls):
    mock_sqlite = MagicMock()
    mock_sqlite.get_embedding_info.return_value = {"signature": "old-model"}
    mock_sqlite_cls.return_value = mock_sqlite
    mock_chroma_cls.return_value = MagicMock()

    with patch("batch.batch.model_signature", return_value="new-model"):
        from batch.batch import run

        assert run(full=False) == 2
    mock_sqlite.save_batch_log.assert_not_called()


def test_run_end_to_end_with_mocks(tmp_path):
    """실제 SQLite + 가짜 Chroma/임베딩/LLM으로 2단계 파이프라인을 검증한다."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "규정.txt").write_text("휴가 규정은 인사팀이 관리한다.\n" * 20, encoding="utf-8")
    (docs / "보고서.docx").write_bytes(b"x")  # 미지원 형식
    (docs / "~$잠금.txt").write_text("lock", encoding="utf-8")  # 무시
    (docs / "빈문서.txt").write_text("   ", encoding="utf-8")

    sqlite_path = str(tmp_path / "meta.db")
    chroma = MagicMock()
    chroma.count.return_value = 0
    extraction = ExtractionResult(
        entities=[ExtractedEntity(name="휴가 규정"), ExtractedEntity(name="인사팀", type="ORGANIZATION")],
        relations=[ExtractedRelation(source="인사팀", target="휴가 규정", type="MANAGES")],
    )

    with patch("batch.batch.DOCUMENTS_DIR", str(docs)), \
         patch("batch.batch.ChromaRepository", return_value=chroma), \
         patch("batch.batch.SQLiteRepository", side_effect=lambda: _sqlite(sqlite_path)), \
         patch("batch.batch.embed_texts", side_effect=lambda texts: [[0.1, 0.2]] * len(texts)), \
         patch("batch.batch.count_over_limit", return_value=0), \
         patch("batch.batch.model_signature", return_value="sig"), \
         patch("batch.batch.extract_entities", return_value=extraction):
        from batch.batch import run

        code = run(full=False)

    assert code == 0
    repo = _sqlite(sqlite_path)
    summary = repo.status_summary()
    assert summary["counts"] == {"embedded": 1, "unsupported": 1}
    assert summary["entities"] == 2 and summary["relations"] == 1  # 청크 수만큼 추출돼도 관계는 중복 없음
    assert repo.get_embedding_info() == {"signature": "sig", "dim": 2}
    repo.close()
    chroma.upsert.assert_called_once()


def test_llm_failure_marks_document_partial_for_retry(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.txt").write_text("내용 " * 50, encoding="utf-8")
    sqlite_path = str(tmp_path / "meta.db")
    chroma = MagicMock()
    chroma.count.return_value = 0

    with patch("batch.batch.DOCUMENTS_DIR", str(docs)), \
         patch("batch.batch.ChromaRepository", return_value=chroma), \
         patch("batch.batch.SQLiteRepository", side_effect=lambda: _sqlite(sqlite_path)), \
         patch("batch.batch.embed_texts", side_effect=lambda texts: [[0.1]] * len(texts)), \
         patch("batch.batch.count_over_limit", return_value=0), \
         patch("batch.batch.model_signature", return_value="sig"), \
         patch("batch.batch.extract_entities", return_value=ExtractionResult(failed=True)):
        from batch.batch import run

        assert run(full=False) == 0

    repo = _sqlite(sqlite_path)
    assert repo.get_doc("a.txt")["status"] == "partial"
    assert repo.get_all_doc_hashes()["a.txt"] == ""  # 다음 실행에서 재시도
    assert len(repo.iter_chunk_tokens()) > 0  # 키워드 검색은 이미 가능
    repo.close()


def test_batch_lock_prevents_concurrent_runs(tmp_path):
    from batch.batch import BatchLock

    path = str(tmp_path / "batch.lock")
    first, second = BatchLock(path), BatchLock(path)
    assert first.acquire()
    assert not second.acquire()  # 다른 배치가 실행 중
    first.release()
    assert second.acquire()
    second.release()


def test_run_aborts_when_another_batch_running(tmp_path):
    from batch.batch import BatchLock, run

    with patch("batch.batch.DATA_DIR", str(tmp_path)):
        holder = BatchLock(str(tmp_path / "batch.lock"))
        assert holder.acquire()
        try:
            assert run(full=False) == 2
        finally:
            holder.release()
