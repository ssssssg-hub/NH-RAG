"""정확 일치 검색 (grep).

오류코드·문서번호·조항 번호처럼 글자 그대로 맞아야 하는 질문은 형태소 분석이 문자열을 쪼개("E-1023" → E / 1023)
키워드 검색 순위가 밀릴 수 있다. 질문에서 이런 문자열을 뽑아 청크 원문(공백 제거·소문자)에서 그대로 찾고,
맞는 청크를 모두 돌려준다. 맞은 건수와 "문서에 없음"도 LLM에 알려 지어내기를 막는다.

대상 문자열
- 따옴표로 묶은 문구: "보안카드 재발급", '원장 불일치'
- 코드/번호: E-1023, ERR_502, KB2024-113, v2.3, 2024-113호
- 조항 번호: 제12조, 제3조의2, 제5항
"""

import re
import threading
from typing import NamedTuple

from shared.text import normalize_text

_QUOTED = re.compile(r"[\"“”'‘’「『]([^\"“”'‘’「」『』]{2,40})[\"“”'‘’」』]")
_CODE = re.compile(r"(?<![A-Za-z0-9가-힣])("
                   r"[A-Za-z]{1,10}[-_./]?\d[A-Za-z0-9\-_./]*"       # E-1023, ERR_502, KB2024-113, v2.3
                   r"|\d{2,}[-_]\d[A-Za-z0-9\-_]*"                    # 2024-113, 01-123-4567
                   r"|[A-Za-z]+\d+[A-Za-z0-9]*"                       # A12B
                   r")(?:호)?(?![A-Za-z0-9])")
_ARTICLE = re.compile(r"제\s*\d+\s*(?:조(?:\s*의\s*\d+)?|항|호|장|절)")
_DATE_LIKE = re.compile(r"^(?:\d{4}[-./])?\d{1,2}[-./]\d{1,2}$")


_LOOSE_DROP = re.compile(r"[\s\-_./·]+")


class ExactTarget(NamedTuple):
    """정확 일치 대상. kind: "code"(코드·조항 - 구분 기호·대소문자 무시, 앞뒤 경계 확인) / "phrase"(따옴표 문구 - 공백만 무시)"""
    text: str
    kind: str

    @property
    def needle(self) -> str:
        return loose_text(self.text) if self.kind == "code" else normalize_text(self.text)

    def found_in(self, norm: str, loose: str) -> bool:
        """norm=normalize_text(원문), loose=loose_text(원문)"""
        return contains_code(loose, self.needle) if self.kind == "code" else self.needle in norm


def loose_text(text: str) -> str:
    """코드 비교용: 공백·하이픈·밑줄·점 제거 + 소문자 ("E-1023", "e1023", "E 1023" → "e1023")."""
    return _LOOSE_DROP.sub("", text or "").lower()


def exact_targets(query: str) -> list[ExactTarget]:
    """질문에서 정확 일치 대상(따옴표 문구, 조항, 코드)을 뽑는다."""
    found = [ExactTarget(m.group(1).strip(), "phrase") for m in _QUOTED.finditer(query)]
    found += [ExactTarget(re.sub(r"\s+", "", m.group(0)), "code") for m in _ARTICLE.finditer(query)]
    for m in _CODE.finditer(query):
        t = m.group(1).strip("./-_")
        if len(t) >= 2 and not _DATE_LIKE.match(t) and re.search(r"\d", t):
            found.append(ExactTarget(t, "code"))
    seen, out = set(), []
    for target in found:
        if len(normalize_text(target.text)) >= 2 and target.text not in seen:
            seen.add(target.text)
            out.append(target)
    return out


def extract_exact_targets(query: str) -> list[str]:
    return [t.text for t in exact_targets(query)]


def _as_target(t: "ExactTarget | str") -> ExactTarget:
    """문자열로 받은 대상의 종류: 코드/조항 모양이면 code, 아니면 phrase."""
    if isinstance(t, ExactTarget):
        return t
    is_code = _ARTICLE.fullmatch(t) or (_CODE.fullmatch(t) and re.search(r"\d", t))
    return ExactTarget(t, "code" if is_code else "phrase")


def contains_code(loose: str, needle: str) -> bool:
    """코드가 다른 코드의 일부로 걸리지 않게 앞뒤가 영문/숫자가 아닌 위치만 인정 (E1023 ≠ E10235, 제12조 ≠ 제12조의2)."""
    start = loose.find(needle)
    while start != -1:
        before = loose[start - 1] if start > 0 else ""
        end = start + len(needle)
        after = loose[end] if end < len(loose) else ""
        prefix_ok = not (needle[0].isascii() and needle[0].isalnum() and before.isascii() and before.isalnum())
        suffix_ok = not (needle[-1].isascii() and needle[-1].isalnum() and after.isascii() and after.isalnum())
        if needle.endswith("조") and after == "의":
            suffix_ok = False
        if prefix_ok and suffix_ok:
            return True
        start = loose.find(needle, start + 1)
    return False


class ExactMatcher:
    """청크 원문의 정규화 텍스트를 메모리에 두고 부분 문자열로 찾는다 (청크 5만 개에서 수십 ms)."""

    def __init__(self):
        self._rows: list[tuple[str, str, str]] = []
        self._lock = threading.Lock()

    def load(self, rows):
        """rows: (chunk_id, doc_id, text)"""
        data = [(cid, normalize_text(text), loose_text(text)) for cid, _, text in rows if text]
        with self._lock:
            self._rows = data

    def __len__(self):
        return len(self._rows)

    def find(self, targets: "list[ExactTarget | str]", limit: int = 200) -> tuple[list[str], dict[str, int]]:
        """Returns: (맞은 chunk_id 목록 - 여러 대상이 맞을수록 앞, 대상별 맞은 청크 수)"""
        with self._lock:
            rows = self._rows
        items = [_as_target(t) for t in targets]
        counts = {t.text: 0 for t in items}
        hits = []
        for cid, norm, loose in rows:
            n = 0
            for t in items:
                if t.found_in(norm, loose):
                    counts[t.text] += 1
                    n += 1
            if n:
                hits.append((-n, len(hits), cid))
        hits.sort()
        return [cid for _, _, cid in hits[:limit]], counts


def describe_exact(counts: dict[str, int]) -> str:
    if not counts:
        return ""
    lines = []
    for t, n in counts.items():
        lines.append(f"- '{t}': 문서에서 {n}개 청크에 그대로 나옵니다." if n else
                     f"- '{t}': 문서에서 찾을 수 없습니다. 이 값에 대한 내용은 추측하지 마세요.")
    return "[정확 일치 검색]\n" + "\n".join(lines)
