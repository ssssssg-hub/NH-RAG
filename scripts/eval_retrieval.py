"""검색 품질 평가 스크립트.

평가셋(JSONL, 한 줄에 하나):
  {"question": "연차 휴가는 며칠인가요?", "answer_files": ["인사규정.hwp"]}
  - answer_files: 정답 문서의 파일명 또는 doc_id(documents/ 기준 상대 경로). 여러 개면 하나만 맞아도 적중
  - (선택) answer_snippet: 정답 청크 본문 앞부분. 있으면 청크 단위로도 채점한다 (자동 평가셋: scripts/build_eval_set.py)
    기록 문서는 수백 건이 한 파일에 있어 파일 단위 적중만으로는 의미가 없다

지표:
  hit@k  : 상위 k개 출처 안에 정답 문서가 있는 질문 비율
  청크 적중@k / 청크 MRR : 정답 청크가 컨텍스트 상위 k개 안에 있는 비율 / 순위 역수 평균 (answer_snippet이 있을 때)
  MRR    : 정답 문서 순위의 역수 평균
  latency: 검색 단계 평균/최대 소요 시간 (LLM 답변 생성 제외)

사용법:
  python -m scripts.eval_retrieval                       # tests/eval/qa.jsonl
  python -m scripts.eval_retrieval --file my_qa.jsonl --verbose
  python -m scripts.eval_retrieval --disable graph       # 검색기별 기여도 측정 (vector,bm25,graph)
"""

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load_qa(path: Path) -> list[dict]:
    items = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        item = json.loads(line)
        if not item.get("question") or not item.get("answer_files"):
            raise ValueError(f"{path}:{line_no} question/answer_files 필드가 필요합니다")
        items.append(item)
    return items


def rank_of_answer(sources, answers: set[str]) -> int | None:
    for i, src in enumerate(sources, start=1):
        if src.file_name in answers or src.doc_id in answers or Path(src.doc_id).name in answers:
            return i
    return None


def chunk_rank(context: str, snippet: str) -> int | None:
    """컨텍스트에서 정답 청크가 몇 번째로 들어갔는지 (공백 차이 무시)."""
    import re

    norm = lambda t: re.sub(r"\s+", "", t)  # noqa: E731
    needle = norm(snippet)[:40]
    parts = [p for p in context.split("\n\n[문서 ")[1:]] if "\n\n[문서 " in context else context.split("[문서 ")[1:]
    for i, part in enumerate(parts, start=1):
        if needle and needle in norm(part):
            return i
    return None


def main():
    parser = argparse.ArgumentParser(description="NH-RAG 검색 품질 평가")
    parser.add_argument("--file", default=str(ROOT / "tests" / "eval" / "qa.jsonl"))
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--chunk-k", type=int, default=10, help="청크 단위 적중 기준 (컨텍스트 상위 k개)")
    parser.add_argument("--disable", default="", help="끌 검색기 (쉼표 구분: vector,bm25,graph)")
    parser.add_argument("--verbose", action="store_true", help="질문별 결과 출력")
    args = parser.parse_args()

    for name in filter(None, (s.strip().lower() for s in args.disable.split(","))):
        os.environ[f"NH_RAG_ENABLE_{name.upper()}"] = "0"

    from backend.rag_engine import RAGEngine
    from shared.embeddings import embed_text

    qa = load_qa(Path(args.file))
    if not qa:
        print("평가셋이 비어 있습니다.")
        return 1

    engine = RAGEngine()
    # 서버와 동일하게 검색 경로를 예열해 첫 질의의 초기화 지연이 지표에 섞이지 않게 한다
    embed_text("warm-up")
    for q in ("시스템 준비 상태 확인", "문서 검색 준비를 위한 예열 질의입니다"):
        engine.search(q)
    hits, rr, latencies, misses = 0, [], [], []
    chunk_items, chunk_hits, chunk_rr = 0, 0, []
    by_kind: dict[str, list[int]] = {}
    for item in qa:
        answers = set(item["answer_files"])
        t0 = time.perf_counter()
        context, sources = engine.search(item["question"])
        latencies.append(time.perf_counter() - t0)
        if item.get("answer_snippet"):
            chunk_items += 1
            crank = chunk_rank("\n\n" + context, item["answer_snippet"])
            ok = crank is not None and crank <= args.chunk_k
            chunk_hits += int(ok)
            chunk_rr.append(1.0 / crank if crank else 0.0)
            by_kind.setdefault(item.get("kind", "기타"), []).append(int(ok))
        rank = rank_of_answer(sources[: args.k], answers)
        if rank:
            hits += 1
            rr.append(1.0 / rank)
        else:
            rr.append(0.0)
            misses.append((item["question"], [s.file_name for s in sources]))
        if args.verbose:
            mark = f"✓ {rank}위" if rank else "✗"
            print(f"[{mark}] {item['question']} → {[s.file_name for s in sources]}")

    n = len(qa)
    disabled = args.disable or "없음"
    print("\n==== 검색 평가 결과 ====")
    print(f"평가셋: {args.file} ({n}건), 비활성 검색기: {disabled}")
    print(f"hit@{args.k}: {hits / n:.3f} ({hits}/{n})")
    print(f"MRR    : {sum(rr) / n:.3f}")
    if chunk_items:
        print(f"청크 적중@{args.chunk_k}: {chunk_hits / chunk_items:.3f} ({chunk_hits}/{chunk_items}), "
              f"청크 MRR: {sum(chunk_rr) / chunk_items:.3f}")
        for kind, oks in sorted(by_kind.items()):
            print(f"  - {kind}: {sum(oks) / len(oks):.3f} ({sum(oks)}/{len(oks)})")
    print(f"검색 지연: 평균 {statistics.mean(latencies) * 1000:.0f}ms, "
          f"p95 {sorted(latencies)[int(0.95 * (n - 1))] * 1000:.0f}ms, 최대 {max(latencies) * 1000:.0f}ms")
    if misses and not args.verbose:
        print("\n놓친 질문 (최대 10건):")
        for q, got in misses[:10]:
            print(f"  - {q} → {got}")
    engine.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
