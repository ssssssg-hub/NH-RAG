"""개발/테스트용 OpenAI 호환 모의 LLM 서버.

실제 LLM 없이 서버·배치·화면을 끝까지 테스트하기 위한 도구다. 내부망 LLM(vLLM 등)처럼
토큰을 하나씩 스트리밍하며, 질문에 넣은 키워드로 장애 상황을 재현할 수 있다.

  [[error]]       스트림 요청에 500 오류
  [[error-once]]  같은 질문의 첫 요청만 500 오류 (재시도 테스트)
  [[hang]]        첫 토큰 전에 응답 없이 대기 (타임아웃 테스트)
  [[cut]]         몇 토큰 보낸 뒤 연결을 끊음
  [[long]]        긴 답변 (스크롤 테스트)
  [[slow]]        토큰 간격을 느리게 (중지 버튼 테스트)
  [[xss]]         HTML/스크립트가 섞인 답변 (XSS 테스트)

사용법:
  python scripts/mock_llm.py --port 8199
  NH_RAG_OPENAI_API_BASE=http://127.0.0.1:8199/v1 python -m backend.app

상태 확인: GET /stats → 요청 수, 클라이언트가 중간에 끊은 스트림 수 등
"""

import argparse
import asyncio
import json
import re
import time
import uuid

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock-llm")
STATS = {"chat": 0, "stream": 0, "stream_completed": 0, "stream_cancelled": 0, "extraction": 0, "rewrite": 0, "keywords": 0}
_seen_once: set[str] = set()
TOKEN_DELAY = 0.02


def _last_user(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return m.get("content", "")
    return ""


def _system(messages: list[dict]) -> str:
    return next((m.get("content", "") for m in messages if m.get("role") == "system"), "")


def _completion(content: str) -> dict:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
        "model": "mock", "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _entities_from_text(text: str) -> dict:
    """엔티티 추출 요청에 대한 응답: 텍스트의 한글 명사구(2~8자) 몇 개와 그 사이 관계."""
    words = []
    for w in re.findall(r"[가-힣A-Za-z0-9]{2,8}", text):
        w = re.sub(r"(은|는|이|가|을|를|의|에|에서|으로|로|와|과|도|만)$", "", w)
        if len(w) >= 2 and w not in words:
            words.append(w)
    words = words[:6]
    entities = [{"name": w, "type": "CONCEPT"} for w in words]
    relations = [{"source": words[i], "target": words[i + 1], "type": "RELATED_TO"} for i in range(len(words) - 1)]
    return {"entities": entities, "relations": relations}


def _answer_for(question: str, system: str) -> str:
    if "[[xss]]" in question:
        return '결과: <img src=x onerror="window.__xss=1"> 그리고 <script>window.__xss=2</script> [링크](javascript:window.__xss=3)'
    if "[[long]]" in question:
        return "\n\n".join(f"{i}. 긴 답변의 {i}번째 문단입니다. 스크롤 동작을 확인하기 위한 내용입니다." for i in range(1, 81))
    if "\n[참조 문서]\n" in system:
        ref = system.split("\n[참조 문서]\n", 1)[1].strip()
        first_doc = ref.split("\n\n[문서", 1)[0]
        label = first_doc.splitlines()[0] if first_doc else "[문서 1]"
        body = " ".join(first_doc.splitlines()[1:])[:160]
        return f"### 답변\n\n{label} 에 따르면 다음과 같습니다.\n\n- {body}\n\n(모의 LLM 응답)"
    return "사내 문서에서 관련 내용을 찾지 못했습니다. (모의 LLM 응답)"


@app.get("/stats")
async def stats():
    return STATS


@app.post("/stats/reset")
async def reset_stats():
    for k in STATS:
        STATS[k] = 0
    _seen_once.clear()
    return STATS


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    messages = body.get("messages", [])
    question = _last_user(messages)
    STATS["chat"] += 1

    if not body.get("stream"):
        if "JSON 형식으로만 응답" in question and "entities" in question:
            STATS["extraction"] += 1
            text = question.split("텍스트:", 1)[-1].split("JSON 형식으로만", 1)[0]
            return JSONResponse(_completion(json.dumps(_entities_from_text(text), ensure_ascii=False)))
        if "[현재 질문]" in question:
            STATS["rewrite"] += 1
            current = question.split("[현재 질문]", 1)[1].strip()
            rewritten = re.sub(r"^(그럼|그러면|그리고|그래서)\s*", "", current)
            return JSONResponse(_completion(rewritten))
        STATS["keywords"] += 1
        return JSONResponse(_completion('["키워드"]'))

    STATS["stream"] += 1
    system = _system(messages)
    if "[[error]]" in question or ("[[error-once]]" in question and question not in _seen_once):
        _seen_once.add(question)
        return JSONResponse({"error": {"message": "mock internal error", "type": "server_error"}}, status_code=500)

    answer = _answer_for(question, system)
    delay = 0.25 if "[[slow]]" in question else TOKEN_DELAY

    async def gen():
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        completed = False
        try:
            if "[[hang]]" in question:
                await asyncio.sleep(3600)
            for i in range(0, len(answer), 3):
                if "[[cut]]" in question and i >= 30:
                    raise ConnectionResetError("mock cut")
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": "mock",
                         "choices": [{"index": 0, "delta": {"content": answer[i:i + 3]}, "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                await asyncio.sleep(delay)
            yield "data: [DONE]\n\n"
            completed = True
        finally:
            STATS["stream_completed" if completed else "stream_cancelled"] += 1

    return StreamingResponse(gen(), media_type="text/event-stream")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8199)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
