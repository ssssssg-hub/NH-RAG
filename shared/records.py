"""문의·조치 기록 단위 분할 (비정형 업무 기록 문서용).

사내 문서의 상당수는 "한 묶음 = 문의 1건 + 조치" 형태의 기록 모음이다.
이런 문서를 1500자 단위로 자르면 서로 무관한 기록 수십 건이 한 청크에 섞여 검색 정확도가 떨어지므로,
기록 경계를 찾아 **기록 1건 = 청크 1개**로 만들고 날짜·지점·문의자·분류를 메타데이터로 뽑는다.

지원 형태
- CSV: 1행 = 기록 1건. 헤더 이름으로 날짜/문의자/분류/문의/조치 열을 자동 인식한다.
- txt/md: 빈 줄로 구분된 묶음 = 기록 1건.
    * 날짜만 있는 줄("12/29", "12월 29일", "2024.12.29(월)", "## 12/29")은 이후 기록들의 날짜가 된다.
    * 빈 줄 없이 이어 쓴 경우에도 "OO지점 OOO과장" 같은 문의자 줄, 날짜로 시작하는 줄,
      "문의:" 라벨이 다시 나오면 새 기록으로 나눈다.
    * 기록 신호(날짜/문의자/문의·조치 라벨)가 거의 없는 일반 문서(규정·매뉴얼)는 None을 돌려
      기존 문단 청킹을 쓰게 한다.
"""

import csv
import io
import re
import statistics
from dataclasses import dataclass, field

# ── 패턴 ──────────────────────────────────────────────────

_MASK = r"ㅇㅁ○◯●□■*xX"  # 익명화 표기 (ㅇㅇ지점, OO지점 등)
# 지점·영업 조직 접미사 (지점 꼬리표·질문의 지점 조건에 공통) / 일반 부서 접미사(문의자 줄 판별에만, 직급과 함께일 때)
_BRANCH_SUFFIX = r"(?:지점|금융센터|센터|지역본부|본부|영업부|영업점|사무소|지사|출장소|본점)"
_ORG_SUFFIX = rf"(?:{_BRANCH_SUFFIX[3:-1]}|부|팀|실|과)"
_ORG = rf"[가-힣A-Za-z0-9{_MASK}]{{1,20}}?{_ORG_SUFFIX}"
_TITLE = (r"(?:부지점장|지점장|센터장|본부장|부장|차장|과장|대리|계장|주임|사원|팀장|실장|선임|책임|수석|"
          r"주무관|매니저|행원|담당자?|고객님?|님)")

# 날짜만 있는 줄 (요일·괄호·마크다운 제목 기호 허용)
_DATE_CORE = (r"(?:(?P<y>\d{4})\s*[./\-년]\s*)?(?P<m>\d{1,2})\s*(?:[./\-]|월)\s*(?P<d>\d{1,2})\s*일?")
_WEEKDAY = r"(?:\(?\s*[월화수목금토일](?:요일)?\s*\)?)?"
_DATE_ONLY_RE = re.compile(rf"^\s*(?:#{{1,6}}\s*)?[\[(<]?\s*{_DATE_CORE}\s*{_WEEKDAY}\s*[\])>]?\s*:?\s*$")
# 줄 맨 앞의 날짜 ("12/29 강남지점 ...")
_DATE_PREFIX_RE = re.compile(rf"^\s*[\[(]?\s*{_DATE_CORE}\s*{_WEEKDAY}\s*[\])]?(?=[\s,]|$)")
# 문장 어디든 있는 날짜 (질의 해석용)
_DATE_ANY_RE = re.compile(rf"(?<!\d){_DATE_CORE}(?!\d)")
_MONTH_ONLY_RE = re.compile(r"(?<!\d)(?P<m>\d{1,2})\s*월(?!\s*\d)")

_REQUESTER_RE = re.compile(
    rf"^\s*(?:#{{1,6}}\s*)?[-*•·]?\s*\[?(?P<org>{_ORG})\]?\s*(?P<name>[가-힣A-Za-z0-9{_MASK}]{{0,6}}?)\s*(?P<title>{_TITLE})?\s*$")
_ORG_ANY_RE = re.compile(rf"(?P<org>[가-힣A-Za-z0-9{_MASK}]{{1,20}}?{_BRANCH_SUFFIX})")
_LABEL_Q_RE = re.compile(r"^\s*[-*•·]?\s*\[?\s*(?:문의|질문|요청|문의\s*내용|문의사항|증상|현상)\s*(?:내용)?\s*\]?\s*[:：\]-]")
_LABEL_A_RE = re.compile(r"^\s*[-*•·]?\s*\[?\s*(?:조치|처리|답변|해결|조치\s*내용|조치\s*방법|처리\s*결과|결과|회신)\s*(?:내용|방법|결과)?\s*\]?\s*[:：\]-]")
_SEPARATOR_RE = re.compile(r"^\s*(?:[-=_*~#]{3,}|<hr\s*/?>)\s*$")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")


@dataclass
class Record:
    text: str                 # 임베딩/LLM에 넣을 텍스트 (필요하면 날짜 문맥 접두어 포함)
    prefix_len: int = 0       # text 앞 접두어 길이 (원문 발췌/강조는 text[prefix_len:] 사용)
    meta: dict = field(default_factory=dict)  # date(MM-DD 또는 YYYY-MM-DD), month, branch, requester, category


# ── 공통 해석 ────────────────────────────────────────────


def _norm_date(m: re.Match) -> tuple[str, int] | None:
    month, day = int(m.group("m")), int(m.group("d"))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    year = m.group("y")
    date = f"{int(year):04d}-{month:02d}-{day:02d}" if year else f"{month:02d}-{day:02d}"
    return date, month


def parse_date_only_line(line: str) -> tuple[str, int] | None:
    m = _DATE_ONLY_RE.match(line)
    return _norm_date(m) if m else None


def _date_prefix(line: str) -> tuple[str, int] | None:
    m = _DATE_PREFIX_RE.match(line)
    return _norm_date(m) if m else None


def _requester(line: str) -> dict | None:
    """문의자 줄("강남지점 김민수 계장", "ㅇㅇ지점 ㅇㅇㅇ계장", "[수원지점]")이면 {branch, requester}."""
    s = line.strip()
    if not s or len(s) > 40:
        return None
    m = _REQUESTER_RE.match(s)
    if not m:
        return None
    org, title = m.group("org"), m.group("title")
    # "부/팀/과" 같은 짧은 접미사만으로 된 일반 단어("내부", "처리팀")는 직급이 있을 때만 인정
    if not title and not re.search(rf"{_BRANCH_SUFFIX}$", org):
        return None
    return {"branch": org, "requester": re.sub(r"\s+", " ", s.strip("#-*•·[] "))}


def _find_branch(text: str) -> str | None:
    m = _ORG_ANY_RE.search(text)
    return m.group("org") if m else None


def _record_signal(lines: list[str]) -> bool:
    return any(_date_prefix(l) or _requester(l) or _LABEL_Q_RE.match(l) or _LABEL_A_RE.match(l) for l in lines[:4])


# ── txt / md ─────────────────────────────────────────────


def _blocks(text: str) -> list[tuple[int, list[str]]]:
    """빈 줄/구분선 기준 묶음. (시작 오프셋, 줄 목록)"""
    blocks, cur, cur_start, pos = [], [], 0, 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        if not line.strip() or _SEPARATOR_RE.match(line):
            if cur:
                blocks.append((cur_start, cur))
            cur = []
        else:
            if not cur:
                cur_start = pos
            cur.append(line)
        pos += len(raw)
    if cur:
        blocks.append((cur_start, cur))
    return blocks


def _split_inline(lines: list[str]) -> list[list[str]]:
    """빈 줄 없이 이어 쓴 여러 기록을 나눈다.

    새 기록 시작: 날짜만 있는 줄 / 날짜로 시작하는 줄 / (본문이 이미 있을 때) 문의자 줄 / 조치 뒤에 다시 나온 문의 라벨
    """
    parts, cur, seen_answer, has_content = [], [], False, False
    for line in lines:
        date_only = parse_date_only_line(line) is not None
        requester = _requester(line) is not None
        starts_new = bool(cur) and (
            date_only
            or (_date_prefix(line) is not None and not date_only and has_content)
            or (requester and has_content)
            or (seen_answer and bool(_LABEL_Q_RE.match(line)))
        )
        if starts_new:
            parts.append(cur)
            cur, seen_answer, has_content = [], False, False
        cur.append(line)
        if _LABEL_A_RE.match(line):
            seen_answer = True
        if not date_only and not requester or _date_prefix(line) and not date_only:
            has_content = True
    if cur:
        parts.append(cur)
    return parts


def split_text_records(text: str) -> list[Record] | None:
    """기록 모음 문서이면 기록 목록, 일반 문서이면 None."""
    blocks = _blocks(text)
    if len(blocks) < 2:
        # 빈 줄이 없는 문서도 문의자/날짜 줄로 나뉘면 기록 문서로 본다
        if not blocks:
            return None
        parts = _split_inline(blocks[0][1])
        if len(parts) < 2:
            return None
        blocks = [(0, p) for p in parts]

    units: list[list[str]] = []
    for _, lines in blocks:
        units.extend(_split_inline(lines))

    records: list[Record] = []
    cur_date: tuple[str, int] | None = None
    pending: list[str] = []  # 내용 없는 문의자 줄 등 다음 묶음에 붙일 줄
    signals = 0
    headings = 0
    for lines in units:
        # 날짜만 있는 첫 줄 → 현재 날짜 갱신 (기록 본문에는 그대로 남겨 원문 발췌와 일치시킴)
        date_line = parse_date_only_line(lines[0])
        if date_line:
            cur_date = date_line
            if len(lines) == 1:
                continue
        if all(_HEADING_RE.match(l) for l in lines):
            headings += 1
        body = pending + lines
        pending = []
        content_lines = [l for l in body if not parse_date_only_line(l)]
        if len(content_lines) == 1 and _requester(content_lines[0]):
            pending = body  # 문의자 줄만 있는 묶음 → 다음 묶음과 합친다
            continue
        if _record_signal(content_lines) or date_line:
            signals += 1

        meta: dict = {}
        own_date = date_line or next((d for d in (_date_prefix(l) for l in body[:2]) if d), None)
        date = own_date or cur_date
        if date:
            meta["date"], meta["month"] = date
        req = next((r for r in (_requester(l) for l in body[:3]) if r), None)
        if req:
            meta.update(req)
        else:
            branch = _find_branch(" ".join(body[:2]))
            if branch:
                meta["branch"] = branch

        block_text = "\n".join(body).strip()
        prefix = ""
        if date and not own_date:
            prefix = f"[{date[0]}]\n"  # 상위 날짜 줄에서 물려받은 날짜를 기록에 붙인다
        records.append(Record(prefix + block_text, len(prefix), meta))
    if pending and records:
        last = records[-1]
        records[-1] = Record(last.text + "\n" + "\n".join(pending), last.prefix_len, last.meta)

    if len(records) < 2:
        return None
    ratio = signals / len(records)
    if ratio >= 0.3:
        return records
    # 신호가 약해도 "짧은 묶음(문의+조치 몇 줄)"이 반복되는 문서는 기록 문서로 본다. 제목이 많은 문서는 일반 문서
    lengths = [len(r.text) for r in records]
    multi_line = sum(1 for r in records if "\n" in r.text[r.prefix_len:]) / len(records)
    if len(records) >= 3 and headings == 0 and statistics.median(lengths) <= 400 and multi_line >= 0.6:
        return records
    return None


# ── CSV ──────────────────────────────────────────────────

_ROLE_KEYWORDS = {
    "date": ("날짜", "일자", "일시", "접수일", "등록일", "문의일", "처리일", "date"),
    "requester": ("문의자", "요청자", "작성자", "신청자", "접수자", "고객", "담당자", "성명", "이름", "소속", "지점", "부서", "영업점"),
    "category": ("대분류", "중분류", "소분류", "분류", "유형", "구분", "카테고리", "category", "업무"),
    "question": ("문의내용", "문의 내용", "문의", "질문", "요청내용", "요청사항", "내용", "제목", "증상", "현상"),
    "answer": ("조치", "처리", "답변", "해결", "결과", "회신", "방법"),
}


def _column_roles(headers: list[str]) -> dict[str, list[int]]:
    roles: dict[str, list[int]] = {k: [] for k in _ROLE_KEYWORDS}
    for i, h in enumerate(headers):
        name = (h or "").strip().lower()
        # 우선순위: 분류 > 날짜 > 문의자 > 조치 > 문의
        # ("문의 대분류"는 분류, "처리일"은 날짜, "문의자"는 문의자, "조치내용"은 조치로 잡히도록)
        for role in ("category", "date", "requester", "answer", "question"):
            if any(k in name for k in _ROLE_KEYWORDS[role]):
                roles[role].append(i)
                break
    return roles


def read_csv_rows(raw: str) -> tuple[list[str], list[list[str]]]:
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(raw), dialect) if any(c.strip() for c in r)]
    if not rows:
        return [], []
    headers = [h.strip() or f"열{i + 1}" for i, h in enumerate(rows[0])]
    return headers, rows[1:]


def csv_records(raw: str) -> list[Record]:
    """CSV 원문 → 행 단위 기록. 텍스트는 "헤더: 값" 줄(빈 값 제외)로 만든다."""
    headers, rows = read_csv_rows(raw)
    roles = _column_roles(headers)
    records = []
    for row in rows:
        cells = [(headers[i] if i < len(headers) else f"열{i + 1}", (v or "").strip()) for i, v in enumerate(row)]
        text = "\n".join(f"{h}: {v}" for h, v in cells if v)
        if not text:
            continue
        meta: dict = {}
        for i in roles["date"]:
            if i < len(row):
                m = _DATE_ANY_RE.search(row[i])
                d = _norm_date(m) if m else None
                if d:
                    meta["date"], meta["month"] = d
                    break
        req_values = [row[i].strip() for i in roles["requester"] if i < len(row) and row[i].strip()]
        if req_values:
            meta["requester"] = " ".join(req_values)[:60]
            branch = _find_branch(" ".join(req_values))
            if branch:
                meta["branch"] = branch
        cat_values = [row[i].strip() for i in roles["category"] if i < len(row) and row[i].strip()]
        if cat_values:
            meta["category"] = " > ".join(cat_values)[:80]
        records.append(Record(text, 0, meta))
    return records


# ── 질의 해석 ────────────────────────────────────────────


def query_filters(query: str) -> dict:
    """질문 속 날짜/월/지점을 메타데이터 조건으로 바꾼다. 예: "12/29 강남지점 문의" → {date: "12-29", branch: "강남지점"}"""
    filters: dict = {}
    m = _DATE_ANY_RE.search(query)
    d = _norm_date(m) if m else None
    if d:
        date, month = d
        filters["date"] = date[-5:]  # 연도 없는 기록과도 맞도록 MM-DD로 비교
        filters["month"] = month
    else:
        mm = _MONTH_ONLY_RE.search(query)
        if mm and 1 <= int(mm.group("m")) <= 12:
            filters["month"] = int(mm.group("m"))
    branch = _find_branch(query)
    if branch:
        filters["branch"] = branch
    return filters
