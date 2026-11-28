"""공통 텍스트 비교 규칙.

용어 사전·그래프·집계·정확 일치·검색 가산점이 모두 같은 규칙으로 비교해야 서로 어긋나지 않는다.
- normalize_text: 공백 제거 + 소문자 ("휴가 규정" = "휴가규정", "E - 1023" = "e-1023")
- contains_term: 정규화된 텍스트에 용어가 있는지. 영문/숫자 약어는 영문/숫자 경계에서만 인정
  ("ib"가 "library" 안에서, "gw"가 "gw2" 안에서 잡히지 않게)
"""

import re

_WS = re.compile(r"\s+")
_ASCII_TERM = re.compile(r"^[a-z0-9][a-z0-9&+\-]*$")


def normalize_text(text: str) -> str:
    return _WS.sub("", text or "").lower()


def is_ascii_term(norm_term: str) -> bool:
    return bool(_ASCII_TERM.match(norm_term))


def contains_term(norm_text: str, norm_term: str) -> bool:
    """norm_text/norm_term은 normalize_text를 거친 값."""
    if not norm_term:
        return False
    if not is_ascii_term(norm_term):
        return norm_term in norm_text
    start = norm_text.find(norm_term)
    while start != -1:
        before = norm_text[start - 1] if start else ""
        end = start + len(norm_term)
        after = norm_text[end] if end < len(norm_text) else ""
        if not (before.isascii() and before.isalnum()) and not (after.isascii() and after.isalnum()):
            return True
        start = norm_text.find(norm_term, start + 1)
    return False
