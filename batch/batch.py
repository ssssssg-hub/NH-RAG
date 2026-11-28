"""Batch 임베딩 실행 스크립트.

실행 모드:
- incremental (기본): SHA-256 해시 비교로 변경된 문서만 처리
- full (--full): 모든 데이터를 초기화하고 전체 문서를 재임베딩 (임베딩 모델 변경 시 필수)
- status (--status): 문서 상태/실패 사유/최근 실행 이력 출력

처리 구조 (2단계):
  1단계(메인 스레드, CPU): 파싱 → 청킹 → 임베딩 → ChromaDB 저장 → 키워드 토큰화,
                          청크별 엔티티 추출 작업을 스레드풀에 제출 (LLM 호출은 1단계와 동시에 진행)
  2단계(메인 스레드): 문서별 추출 결과가 모이면 SQLite에 토큰+그래프+메타를 한 트랜잭션으로 저장

종료 코드: 0 성공, 1 일부 문서 실패, 2 실행 중단
"""

import argparse
import hashlib
import logging
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

sys.path.insert(0, str(Path(__file__).parent.parent))

from batch.embedding import (  # noqa: E402
    CHUNK_SCHEME,
    chunk_segments,
    compute_file_hash,
    detect_changes,
    extract_entities,
    scan_directory,
)
from shared.config import (  # noqa: E402
    DATA_DIR,
    DOCUMENTS_DIR,
    ENTITY_MAX_CHUNKS,
    LLM_CONCURRENCY,
    RECORD_ENTITY_EXTRACTION,
    SYNONYMS_PATH,
    TERM_DISCOVERY,
    UNSUPPORTED_FORMAT_MESSAGE,
)
from shared.db import ChromaRepository, SQLiteRepository  # noqa: E402
from shared.embeddings import count_over_limit, embed_texts, model_signature  # noqa: E402
from shared.keyword_search import tokenize, tokenizer_name  # noqa: E402
from shared.logging_setup import setup_logging  # noqa: E402
from shared.parsers import UnsupportedDocumentError, parse_file  # noqa: E402
from shared.terms import manual_signature  # noqa: E402
from batch.term_discovery import discover  # noqa: E402

logger = logging.getLogger(__name__)
console = Console()

EXIT_OK, EXIT_PARTIAL, EXIT_ABORTED = 0, 1, 2


class BatchLock:
    """배치 동시 실행 방지용 파일 잠금 (data/batch.lock).

    OS 파일 잠금을 쓰므로 프로세스가 비정상 종료되어도 자동으로 풀린다 (Windows: msvcrt, 그 외: fcntl).
    """

    def __init__(self, path: str):
        self._path = path
        self._file = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        f = open(self._path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._file = f
        return True

    def release(self):
        if self._file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._file.close()
        self._file = None


def _progress() -> Progress:
    return Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"), BarColumn(),
        MofNCompleteColumn(), TimeElapsedColumn(), console=console,
    )


def _check_embedding_model(sqlite: SQLiteRepository, chroma: ChromaRepository, full: bool) -> str | None:
    """벡터 DB가 다른 임베딩 모델로 만들어졌으면 오류 메시지를 반환한다."""
    if full:
        return None
    info = sqlite.get_embedding_info()
    signature = model_signature()
    if info and info.get("signature") != signature:
        return (f"벡터 DB의 임베딩 모델({info.get('signature')})과 현재 설정({signature})이 다릅니다. "
                "--full 옵션으로 전체 재임베딩하세요.")
    if info is None and chroma.count() > 0:
        return ("기존 벡터 데이터에 임베딩 모델 정보가 없습니다(이전 버전 데이터). "
                "--full 옵션으로 전체 재임베딩하세요.")
    return None


class _DocJob:
    """1단계를 마치고 엔티티 추출 결과를 기다리는 문서."""

    def __init__(self, doc_id, file_path, file_hash, ext, chunk_ids, tokens, futures, texts=None, records=None):
        self.doc_id, self.file_path, self.file_hash, self.ext = doc_id, file_path, file_hash, ext
        self.chunk_ids, self.tokens, self.futures = chunk_ids, tokens, futures
        self.texts, self.records = texts, records


def _stage1(doc_id: str, file_path: str, file_hash: str, chroma: ChromaRepository, sqlite: SQLiteRepository,
            executor: ThreadPoolExecutor) -> _DocJob:
    """파싱 → 청킹 → 임베딩 → Chroma 저장 → 토큰화 → 엔티티 추출 제출."""
    ext = Path(file_path).suffix.lower()
    segments = parse_file(file_path)
    chunks = chunk_segments(segments, ext, title=Path(file_path).stem)
    if not chunks:
        raise UnsupportedDocumentError("추출된 텍스트가 없습니다 (빈 문서).")

    texts = [c.text for c in chunks]
    record_mode = any(c.meta is not None for c in chunks)
    file_name = Path(file_path).name
    metadatas = []
    for i, c in enumerate(chunks):
        meta = {"doc_id": doc_id, "chunk_index": i, "file_name": file_name}
        if c.page is not None:
            meta["page"] = c.page
        if c.prefix_len:
            meta["prefix_len"] = c.prefix_len  # 앞에 붙인 맥락(제목 경로/날짜): 원문 발췌에서는 제외
        if c.meta is not None:
            meta["record"] = 1
            for key in ("date", "month", "branch", "requester", "category"):
                if c.meta.get(key) not in (None, ""):
                    meta[key] = c.meta[key]
            if c.meta.get("date"):
                meta["md"] = str(c.meta["date"])[-5:]  # 연도 유무와 관계없이 MM-DD로 조건 검색
        metadatas.append(meta)

    if record_mode:
        # 기록 문서: 기록 내용 해시를 ID로 써서 바뀐/새 기록만 임베딩한다 (매일 덧붙는 기록 파일 대응)
        chunk_ids, seen = [], {}
        for t in texts:
            base = f"{doc_id}##r{hashlib.sha1(t.encode('utf-8')).hexdigest()[:16]}"
            seen[base] = seen.get(base, 0) + 1
            chunk_ids.append(base if seen[base] == 1 else f"{base}-{seen[base]}")
        existing = chroma.ids_by_doc(doc_id)
        stale = sorted(existing - set(chunk_ids))
        if stale:
            chroma.delete_ids(stale)
        new_idx = [i for i, cid in enumerate(chunk_ids) if cid not in existing]
        kept_idx = [i for i, cid in enumerate(chunk_ids) if cid in existing]
        if kept_idx:
            chroma.update_metadatas([chunk_ids[i] for i in kept_idx], [metadatas[i] for i in kept_idx])
        logger.info(f"{doc_id}: 기록 {len(chunks)}건 (새로 임베딩 {len(new_idx)}, 재사용 {len(kept_idx)}, 삭제 {len(stale)})")
    else:
        # 일반 문서: 기존 벡터를 먼저 삭제하여 upsert 시 고아 청크가 남지 않도록 한다
        chunk_ids = [f"{doc_id}##{i}" for i in range(len(chunks))]
        chroma.delete_by_doc(doc_id)
        new_idx = list(range(len(chunks)))

    new_texts = [texts[i] for i in new_idx]
    over = count_over_limit(new_texts)
    if over:
        logger.warning(f"{doc_id}: {over}/{len(new_texts)}개 청크가 임베딩 모델 최대 입력 길이를 넘어 잘립니다.")
    if new_texts:
        embeddings = embed_texts(new_texts)
        if sqlite.get_embedding_info() is None and embeddings:
            sqlite.set_embedding_info(model_signature(), len(embeddings[0]))
        chroma.upsert(doc_id, [chunk_ids[i] for i in new_idx], new_texts, embeddings, [metadatas[i] for i in new_idx])

    tokens = [tokenize(t) for t in texts]
    # 집계용 기록 꼬리표 (record_index)
    records = [None if c.meta is None else {
        "file_name": file_name, "date": c.meta.get("date"), "md": str(c.meta["date"])[-5:] if c.meta.get("date") else None,
        "month": c.meta.get("month"), "branch": c.meta.get("branch"), "requester": c.meta.get("requester"),
        "category": c.meta.get("category"),
    } for c in chunks]
    if record_mode and not RECORD_ENTITY_EXTRACTION:
        # 기록 문서는 날짜/지점/분류 메타데이터와 기록 단위 벡터·키워드 검색으로 묶는다.
        # (기록마다 LLM을 부르면 수천~수만 건 호출이 되고, 파일 단위 그래프는 기록을 구분하지 못함)
        return _DocJob(doc_id, file_path, file_hash, ext, chunk_ids, tokens, [], texts, records)
    limit = len(texts) if ENTITY_MAX_CHUNKS <= 0 else ENTITY_MAX_CHUNKS
    if len(texts) > limit:
        logger.info(f"{doc_id}: 엔티티 추출은 앞 {limit}/{len(texts)}개 청크만 수행 (NH_RAG_ENTITY_MAX_CHUNKS)")
    futures = [executor.submit(extract_entities, t) for t in texts[:limit]]
    return _DocJob(doc_id, file_path, file_hash, ext, chunk_ids, tokens, futures, texts, records)


def _stage2(job: _DocJob, sqlite: SQLiteRepository) -> tuple[int, int, int]:
    """엔티티 추출 결과를 모아 SQLite에 토큰+그래프+메타를 원자적으로 저장한다.

    Returns: (엔티티 수, 관계 수, LLM 오류로 추출 못 한 청크 수)
    LLM 오류가 있었으면 문서를 partial로 기록해 다음 실행에서 다시 처리한다 (검색은 그대로 가능).
    """
    entities, relations, failed_calls = [], [], 0
    for fut in job.futures:
        result = fut.result()
        failed_calls += int(result.failed)
        entities.extend(e.model_dump() for e in result.entities)
        relations.extend(r.model_dump() for r in result.relations)
    n_ent, n_rel = sqlite.save_document(
        job.doc_id, job.file_path, job.file_hash, job.ext, job.chunk_ids, job.tokens, entities, relations,
        job.texts, job.records,
    )
    if failed_calls:
        sqlite.save_doc_meta(
            job.doc_id, job.file_path, job.file_hash, job.ext, "partial", len(job.chunk_ids),
            f"엔티티 추출 {failed_calls}/{len(job.futures)}건 LLM 오류 → 다음 실행에서 재시도",
        )
    return n_ent, n_rel, failed_calls


def _retokenize_if_needed(chroma: ChromaRepository, sqlite: SQLiteRepository, full: bool):
    """키워드 토큰 규칙이 바뀌었으면 저장된 청크 본문으로 키워드 색인만 다시 만든다 (재임베딩 불필요)."""
    current = tokenizer_name()
    stored = sqlite.get_tokenizer()
    if full or stored == current:
        return
    rows = sqlite.iter_chunk_tokens()
    if rows:
        console.print(f"[yellow]키워드 색인 규칙 변경({stored or '이전 버전'} → {current}): 청크 {len(rows)}개 재색인 중...[/yellow]")
        ids = [r["chunk_id"] for r in rows]
        for start in range(0, len(ids), 500):
            got = chroma.get_by_ids(ids[start:start + 500])
            sqlite.update_chunk_tokens([(cid, tokenize(doc or "")) for cid, doc in zip(got.get("ids", []), got.get("documents", []))])
        logger.info(f"키워드 재색인 완료: {stored} → {current}, 청크 {len(rows)}개")
    sqlite.set_tokenizer(current)


def _update_terms(chroma: ChromaRepository, sqlite: SQLiteRepository, changed: bool) -> int | None:
    """사내 용어 동의어 그룹 갱신 (문서 변경 / 관리자 사전 변경 / 지난 실행에서 남은 후보가 있을 때).

    실패해도 배치 결과에는 영향을 주지 않는다 (검색은 기존 그룹으로 계속 동작).
    """
    if not TERM_DISCOVERY:
        return None
    manual_sig = manual_signature(SYNONYMS_PATH)
    pending = int(sqlite.get_kv("terms_pending") or 0)
    if not (changed or pending or sqlite.get_kv("terms_manual") != manual_sig or sqlite.get_kv("terms_built") is None):
        return None
    console.print("[cyan]사내 용어 동의어 그룹 갱신 중...[/cyan]")
    try:
        stats = discover(chroma, sqlite.conn, log=lambda m: (console.print(f"[cyan]{m}[/cyan]"), logger.info(m)))
    except Exception as e:
        logger.exception(f"용어 동의어 그룹 갱신 실패 (기존 그룹 유지): {e}")
        console.print(f"[yellow]⚠ 용어 동의어 그룹 갱신 실패 (기존 그룹 유지): {e}[/yellow]")
        return None
    sqlite.set_kv("terms_manual", manual_sig)
    sqlite.set_kv("terms_pending", str(stats.get("pending", 0)))
    sqlite.set_kv("terms_built", datetime.now(timezone.utc).isoformat())
    return stats.get("groups", 0)


def show_terms() -> int:
    """용어 동의어 그룹 출력 (관리자 확인용)."""
    from shared.terms import load_groups

    sqlite = SQLiteRepository()
    try:
        groups = load_groups(sqlite.conn)
    finally:
        sqlite.close()
    table = Table(title=f"사내 용어 동의어 그룹 {len(groups)}개 (관리자 사전: {SYNONYMS_PATH})")
    table.add_column("대표 이름", style="cyan")
    table.add_column("같은 대상의 다른 이름")
    table.add_column("근거", style="green")
    for g in sorted(groups, key=lambda g: g["canonical"]):
        table.add_row(g["canonical"], ", ".join(t for t in g["terms"] if t != g["canonical"]),
                      {"manual": "관리자 사전", "definition": "문서 정의", "llm": "LLM 판정"}.get(g["source"], g["source"]))
    console.print(table)
    console.print("잘못 묶인 용어는 관리자 사전에 [bold]A != B[/bold] 한 줄을 추가한 뒤 배치를 실행하면 분리됩니다.")
    return EXIT_OK


def run(full: bool = False) -> int:
    """메인 실행. 다른 배치가 실행 중이면 바로 중단한다. 종료 코드를 반환한다."""
    lock = BatchLock(os.path.join(DATA_DIR, "batch.lock"))
    if not lock.acquire():
        msg = "다른 배치가 실행 중입니다. 끝난 뒤 다시 실행하세요."
        console.print(f"[red]{msg}[/red]")
        logger.error(msg)
        return EXIT_ABORTED
    try:
        return _run(full)
    finally:
        lock.release()


def _run(full: bool) -> int:
    run_id = str(uuid.uuid4())[:8]
    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    mode = "full" if full else "incremental"

    console.print(f"\n[bold blue]NH-RAG Batch Embedding[/bold blue] (mode: {mode}, tokenizer: {tokenizer_name()})\n")

    try:
        chroma = ChromaRepository()
        sqlite = SQLiteRepository()
    except Exception as e:
        console.print(f"[red]DB를 열 수 없습니다: {e}[/red]")
        logger.error(f"DB 열기 실패: {e}")
        return EXIT_ABORTED

    try:
        problem = _check_embedding_model(sqlite, chroma, full)
        if problem:
            console.print(f"[red]{problem}[/red]")
            logger.error(problem)
            return EXIT_ABORTED

        _retokenize_if_needed(chroma, sqlite, full)
        current_files, unsupported = scan_directory(DOCUMENTS_DIR)
        for doc_id in unsupported:
            console.print(f"[yellow]⚠ {doc_id}: {UNSUPPORTED_FORMAT_MESSAGE}[/yellow]")
            logger.warning(f"{doc_id}: {UNSUPPORTED_FORMAT_MESSAGE}")

        if full:
            console.print("[yellow]전체 재임베딩: 기존 데이터 초기화 중...[/yellow]")
            chroma.reset()
            sqlite.reset()
            sqlite.set_tokenizer(tokenizer_name())
            targets = [(doc_id, fpath, compute_file_hash(fpath)) for doc_id, fpath in current_files.items()]
            deleted, skipped = [], 0
        else:
            # 증분 모드: 기존 해시와 비교하여 변경분만 처리 (error 문서는 재시도)
            existing = sqlite.get_all_doc_hashes()
            if existing and sqlite.get_kv("chunker") != CHUNK_SCHEME:
                # 청킹 규칙이 바뀜 → 모든 문서를 다시 청킹 (일반 문서는 재임베딩, 기록 문서는 바뀐 기록만)
                console.print(f"[yellow]청킹 규칙 변경({sqlite.get_kv('chunker') or '이전 버전'} → {CHUNK_SCHEME}): "
                              "모든 문서를 다시 처리합니다.[/yellow]")
                existing = {doc_id: "" for doc_id in existing}
            changes = detect_changes(DOCUMENTS_DIR, existing, current_files)
            targets = changes["new"] + changes["modified"]
            deleted = changes["deleted"]
            skipped = len(changes["unchanged"])

        total = len(targets)
        processed, failed, unreadable, partial = 0, 0, 0, 0
        entity_total, relation_total = 0, 0

        if not targets and not deleted:
            console.print("[green]변경된 문서 없음.[/green]")
        else:
            jobs: list[_DocJob] = []
            with ThreadPoolExecutor(max_workers=max(LLM_CONCURRENCY, 1)) as executor, _progress() as progress:
                task1 = progress.add_task("1단계 임베딩", total=total)
                for doc_id, fpath, fhash in targets:
                    ext = Path(fpath).suffix.lower()
                    try:
                        jobs.append(_stage1(doc_id, fpath, fhash, chroma, sqlite, executor))
                    except UnsupportedDocumentError as e:
                        unreadable += 1
                        console.print(f"[yellow]⚠ {doc_id}: {e}[/yellow]")
                        logger.warning(f"{doc_id}: {e}")
                        chroma.delete_by_doc(doc_id)
                        sqlite.save_doc_meta(doc_id, fpath, fhash, ext, "unsupported", 0, str(e))
                    except Exception as e:
                        failed += 1
                        logger.exception(f"문서 처리 실패 ({doc_id}): {e}")
                        sqlite.save_doc_meta(doc_id, fpath, fhash, ext, "error", 0, str(e)[:500])
                    progress.advance(task1)

                task2 = progress.add_task("2단계 엔티티 추출·저장", total=len(jobs))
                for job in jobs:
                    try:
                        n_ent, n_rel, n_failed = _stage2(job, sqlite)
                        entity_total += n_ent
                        relation_total += n_rel
                        processed += 1
                        partial += int(n_failed > 0)
                    except Exception as e:
                        failed += 1
                        logger.exception(f"문서 저장 실패 ({job.doc_id}): {e}")
                        sqlite.save_doc_meta(job.doc_id, job.file_path, job.file_hash, job.ext, "error", 0, str(e)[:500])
                    progress.advance(task2)

            # 디렉토리에서 삭제된 문서의 데이터를 정리
            for doc_id in deleted:
                chroma.delete_by_doc(doc_id)
                sqlite.delete_doc_meta(doc_id)

        term_groups = _update_terms(chroma, sqlite, changed=bool(processed or deleted or full))

        elapsed = time.perf_counter() - t0
        table = Table(title="실행 결과")
        table.add_column("항목", style="cyan")
        table.add_column("값", style="green")
        table.add_row("모드", mode)
        table.add_row("전체 파일", str(total + skipped + len(deleted)))
        table.add_row("처리 완료", str(processed))
        table.add_row("건너뜀 (변경 없음)", str(skipped))
        table.add_row("  └ 그래프 미완료 (다음 실행 재시도)", str(partial))
        table.add_row("처리 불가 (DRM/암호/스캔/빈 문서)", str(unreadable))
        table.add_row("실패", str(failed))
        table.add_row("삭제", str(len(deleted)))
        table.add_row("미지원 형식 (건너뜀)", str(len(unsupported)))
        table.add_row("엔티티 / 관계", f"{entity_total} / {relation_total}")
        if term_groups is not None:
            table.add_row("용어 동의어 그룹", str(term_groups))
        table.add_row("실행 시간", f"{elapsed:.1f}초")
        console.print(table)
        logger.info(
            f"배치 완료 mode={mode} processed={processed} partial={partial} skipped={skipped} unreadable={unreadable} "
            f"failed={failed} deleted={len(deleted)} elapsed={elapsed:.1f}s"
        )

        if not failed:
            sqlite.set_kv("chunker", CHUNK_SCHEME)
        sqlite.save_batch_log(run_id, mode, total + skipped + len(deleted), processed, skipped,
                              failed + unreadable, len(deleted), started_at)
        return EXIT_PARTIAL if failed else EXIT_OK

    except Exception as e:
        logger.exception(f"배치 실행 중단: {e}")
        console.print(f"[red]배치 실행 중단: {e}[/red]")
        return EXIT_ABORTED
    finally:
        sqlite.close()


def show_status() -> int:
    """문서 상태, 실패 문서, 최근 실행 이력을 출력한다."""
    sqlite = SQLiteRepository()
    try:
        s = sqlite.status_summary()
    finally:
        sqlite.close()

    table = Table(title="문서 상태")
    table.add_column("상태", style="cyan")
    table.add_column("문서 수", style="green")
    for status, n in sorted(s["counts"].items()):
        table.add_row(status, str(n))
    table.add_row("청크 (키워드 색인)", str(s["chunks"]))
    table.add_row("엔티티 / 관계", f"{s['entities']} / {s['relations']}")
    console.print(table)

    if s["errors"]:
        err = Table(title="실패 문서")
        err.add_column("문서")
        err.add_column("사유")
        err.add_column("시각")
        for e in s["errors"]:
            err.add_row(e["doc_id"], e["error_message"] or "", e["updated_at"])
        console.print(err)

    runs = Table(title="최근 실행 이력")
    for col in ("시작", "모드", "전체", "처리", "건너뜀", "실패", "삭제"):
        runs.add_column(col)
    for r in s["runs"]:
        runs.add_row(r["started_at"], r["mode"], str(r["total_files"]), str(r["processed"]),
                     str(r["skipped"]), str(r["failed"]), str(r["deleted"]))
    console.print(runs)
    return EXIT_OK


def main():
    parser = argparse.ArgumentParser(description="NH-RAG 문서 임베딩 배치")
    parser.add_argument("--full", action="store_true", help="전체 재임베딩 (기존 데이터 초기화)")
    parser.add_argument("--status", action="store_true", help="문서 상태/실패 사유/최근 실행 이력 출력")
    parser.add_argument("--terms", action="store_true", help="사내 용어 동의어 그룹 출력")
    args = parser.parse_args()
    setup_logging("batch")
    if args.status:
        sys.exit(show_status())
    if args.terms:
        sys.exit(show_terms())
    sys.exit(run(full=args.full))


if __name__ == "__main__":
    main()
