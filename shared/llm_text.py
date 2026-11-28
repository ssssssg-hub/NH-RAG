"""LLM 응답 텍스트 후처리 (추론형 모델 대응).

GLM, Qwen, DeepSeek 계열 일부 모델은 답변 앞에 `<think>…</think>` 추론 과정을 붙여 보낸다.
(서버가 reasoning_content로 분리해 주면 문제없지만, 설정에 따라 본문에 섞여 올 수 있다)
- strip_reasoning: 완성된 응답에서 추론 블록 제거 (JSON 파싱 전에 사용)
- ThinkFilter: 스트리밍 토큰에서 추론 블록을 걸러 사용자 화면에 노출되지 않게 한다
"""

import json
import re

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_OPEN, _CLOSE = "<think>", "</think>"


def strip_reasoning(text: str) -> str:
    text = _THINK_BLOCK.sub("", text or "")
    # 닫는 태그 없이 잘린 추론(출력 한도 소진)은 통째로 버린다
    low = text.lower()
    if _OPEN in low:
        text = text[:low.index(_OPEN)]
    # 여는 태그 없이 닫는 태그만 오는 경우(서버가 여는 태그를 생략): 닫는 태그 앞은 추론
    low = text.lower()
    if _CLOSE in low:
        text = text[low.rindex(_CLOSE) + len(_CLOSE):]
    return text.strip()


class ThinkFilter:
    """스트리밍 토큰에서 응답 첫머리의 <think>…</think> 블록을 제거한다.

    응답 시작 부분만 검사한다 (본문 중간의 "<think>" 문자열은 그대로 둔다).
    """

    def __init__(self):
        self._buf = ""
        self._state = "start"  # start → (think) → body

    def feed(self, token: str) -> str:
        if self._state == "body":
            return token
        self._buf += token
        if self._state == "start":
            stripped = self._buf.lstrip()
            if not stripped:
                return ""
            if _OPEN.startswith(stripped[:len(_OPEN)].lower()) and len(stripped) < len(_OPEN):
                return ""  # "<thi" 처럼 여는 태그가 아직 다 오지 않음
            if stripped.lower().startswith(_OPEN):
                self._state = "think"
            else:
                self._state = "body"
                out, self._buf = self._buf, ""
                return out
        if self._state == "think":
            low = self._buf.lower()
            if _CLOSE in low:
                rest = self._buf[low.index(_CLOSE) + len(_CLOSE):].lstrip()
                self._state = "body"
                self._buf = ""
                return rest
            return ""
        return ""

    def flush(self) -> str:
        """스트림 종료 시: 추론 블록이 닫히지 않았으면 버린다."""
        if self._state == "start":
            out, self._buf = self._buf, ""
            return out
        return ""


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
_OBJECT = re.compile(r"\{[^{}]*\}")


def parse_llm_json(content: str, expect: str | None = None):
    """LLM 응답에서 JSON을 꺼낸다 (추론 블록·코드블록·앞뒤 설명문이 섞여도 동작).

    expect: "object" → {…}, "array" → […], None → 객체 우선, 없으면 배열.
    배열이 깨져 있으면(일부 항목 누락·잘림) 온전한 {…} 항목만 살려서 돌려준다.
    Raises: ValueError - JSON을 찾지 못함
    """
    text = strip_reasoning(content or "")
    fence = _FENCE.search(text)
    if fence:
        text = fence.group(1).strip()
    pairs = {"object": [("{", "}")], "array": [("[", "]")]}.get(expect, [("{", "}"), ("[", "]")])
    for open_ch, close_ch in pairs:
        start, end = text.find(open_ch), text.rfind(close_ch)
        if start == -1 or end <= start:
            continue
        body = text[start:end + 1]
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            if open_ch == "[":
                items = []
                for raw in _OBJECT.findall(body):
                    try:
                        items.append(json.loads(raw))
                    except json.JSONDecodeError:
                        continue
                if items:
                    return items
    raise ValueError("응답에서 JSON을 찾을 수 없습니다")


def parse_llm_items(content: str) -> list[dict]:
    """JSON 배열 응답의 객체 항목들. 찾지 못하면 빈 목록 (판정·질문 생성처럼 일부 실패를 건너뛰는 호출용)."""
    try:
        data = parse_llm_json(content, expect="array")
    except (ValueError, json.JSONDecodeError):
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
