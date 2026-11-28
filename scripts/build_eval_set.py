"""검색 평가셋 자동 생성 (내부망 서버에서 실행, 사내 LLM 사용).

임베딩된 청크(기록/문서)를 고르게 뽑아, 사내 LLM이 "이 청크를 보고 답할 수 있는 실제 사용자 질문"을 만든다.
정답은 질문을 만든 청크 자체이므로, 검색이 그 청크를 컨텍스트에 넣는지(청크 단위 적중)로 채점할 수 있다.
(기록 문서는 수백 건이 한 파일에 있어 "정답 파일이 나왔는가"로는 의미가 없다)

사용법:
  python -m scripts.build_eval_set                         # 200문항 → tests/eval/qa_auto.jsonl
  python -m scripts.build_eval_set --n 300 --seed 7
  python -m scripts.build_eval_set --dry-run               # LLM 호출 없이 뽑힌 청크와 프롬프트만 확인
  python -m scripts.eval_retrieval --file tests/eval/qa_auto.jsonl --verbose

👎 피드백 사례도 평가셋에 넣으려면: python -m scripts.export_feedback --rating down --as-eval --out tests/eval/qa_feedback.jsonl
"""

import argparse
import json
import random
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PROMPT = """당신은 금융기관 직원입니다. 아래 사내 문서 조각(또는 업무 문의 기록)을 보고, 동료가 사내 검색 챗봇에 실제로 물어볼 법한 질문을
조각마다 하나씩 만드세요.
- 그 조각의 내용으로 답할 수 있는 질문이어야 합니다.
- 원문 문장을 그대로 베끼지 말고, 실제 직원 말투로 바꿔 쓰세요 (구어체, 줄임말, 다른 표현 사용).
- 기록이면 절반 정도는 날짜나 지점을 넣고("12/7 강남지점 …"), 나머지는 "보통 어떻게 처리해?"처럼 일반적으로 물으세요.
- 질문만 쓰고 답은 쓰지 마세요.

{chunks}

JSON 배열로만 답하세요: [{{"id": 1, "question": "..."}}, ...]"""


def _body(doc: str, meta: dict) -> str:
    return (doc or "")[int(meta.get("prefix_len", 0) or 0):].strip()


def sample_chunks(chroma, n: int, seed: int) -> list[dict]:
    """문서별로 고르게 (문서마다 최소 1개, 나머지는 청크 수 비례). 너무 짧은 청크는 제외."""
    by_doc: dict[str, list[dict]] = defaultdict(list)
    for batch in chroma.iter_all(include=["documents", "metadatas"]):
        for cid, doc, meta in zip(batch["ids"], batch["documents"], batch["metadatas"]):
            meta = meta or {}
            body = _body(doc, meta)
            if len(body) < 30:
                continue
            by_doc[meta.get("doc_id", "")].append({"id": cid, "body": body, "meta": meta})
    rnd = random.Random(seed)
    total = sum(len(v) for v in by_doc.values())
    picked = []
    for doc_id, items in by_doc.items():
        k = max(1, round(n * len(items) / max(total, 1)))
        picked += rnd.sample(items, min(k, len(items)))
    rnd.shuffle(picked)
    return picked[:n]


def generate(chunks: list[dict], batch_size: int = 5, workers: int = 2) -> list[dict]:
    from batch.embedding import get_llm_client
    from shared.config import OPENAI_CHAT_MODEL
    from shared.llm_text import parse_llm_items

    client = get_llm_client()

    def run(group):
        text = "\n\n".join(f"[조각 {i}]\n{c['body'][:700]}" for i, c in enumerate(group, start=1))
        try:
            resp = client.chat.completions.create(
                model=OPENAI_CHAT_MODEL, temperature=0.7, max_tokens=2048,
                messages=[{"role": "user", "content": PROMPT.format(chunks=text)}])
            items = parse_llm_items(resp.choices[0].message.content or "")
        except Exception as e:
            print(f"  LLM 호출 실패 ({len(group)}개 건너뜀): {type(e).__name__}: {str(e)[:120]}")
            return []
        out = []
        for it in items:
            idx = int(it.get("id", 0)) - 1
            q = str(it.get("question", "")).strip()
            if 0 <= idx < len(group) and len(q) >= 5:
                c = group[idx]
                out.append({
                    "question": q,
                    "answer_files": [c["meta"].get("file_name", "")],
                    "answer_chunks": [c["id"]],
                    "answer_snippet": c["body"][:60],
                    "kind": "record" if c["meta"].get("record") else "doc",
                    "source": "auto",
                })
        return out

    groups = [chunks[i:i + batch_size] for i in range(0, len(chunks), batch_size)]
    results = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, out in enumerate(ex.map(run, groups), start=1):
            results += out
            print(f"  {i}/{len(groups)} 묶음 완료 (누적 {len(results)}문항)", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description="검색 평가셋 자동 생성")
    parser.add_argument("--n", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default=str(ROOT / "tests" / "eval" / "qa_auto.jsonl"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from shared.config import LLM_CONCURRENCY
    from shared.db import ChromaRepository

    chunks = sample_chunks(ChromaRepository(), args.n, args.seed)
    kinds = defaultdict(int)
    for c in chunks:
        kinds["기록" if c["meta"].get("record") else "문서"] += 1
    print(f"청크 {len(chunks)}개 선택 ({dict(kinds)})")
    if args.dry_run:
        print(PROMPT.format(chunks="\n\n".join(f"[조각 {i}]\n{c['body'][:200]}" for i, c in enumerate(chunks[:3], 1))))
        return 0
    items = generate(chunks, workers=max(1, min(LLM_CONCURRENCY, 4)))
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("# 자동 생성 평가셋 (scripts/build_eval_set.py). 정답 = 질문을 만든 청크\n")
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    print(f"\n{len(items)}문항 → {args.out}")
    print(f"평가: python -m scripts.eval_retrieval --file {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
