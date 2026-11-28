"""사용자 피드백(👍/👎) 내보내기.

사용법:
  python -m scripts.export_feedback                       # 전체 → feedback_export.jsonl
  python -m scripts.export_feedback --rating down         # 👎만
  python -m scripts.export_feedback --rating down --as-eval --out tests/eval/qa_candidates.jsonl

--as-eval: 평가셋(qa.jsonl) 형식의 후보로 내보낸다. answer_files에는 당시 출처가 들어가므로
           👎 사례는 실제 정답 문서로 고친 뒤 tests/eval/qa.jsonl에 추가하세요.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description="NH-RAG 피드백 내보내기")
    parser.add_argument("--rating", choices=["up", "down"], default=None)
    parser.add_argument("--as-eval", action="store_true", help="평가셋 후보 형식으로 내보내기")
    parser.add_argument("--out", default="feedback_export.jsonl")
    args = parser.parse_args()

    from backend.session_store import SessionStore

    store = SessionStore()
    rows = store.export_feedback(args.rating)
    store.close()

    with open(args.out, "w", encoding="utf-8") as f:
        for r in rows:
            if args.as_eval:
                item = {
                    "question": r["question"],
                    "answer_files": [s.get("file_name") for s in r["sources"] if s.get("file_name")],
                    "rating": r["rating"],
                    "comment": r["comment"],
                }
            else:
                item = dict(r, created_at=datetime.fromtimestamp(r["created_at"]).isoformat())
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    print(f"{len(rows)}건 → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
