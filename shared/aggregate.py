"""집계 질문 처리 ("이번 달 OTP 문의 몇 건?", "지점별로 어디가 많아?", "카드 분실 건 전부 보여줘").

검색(RAG)은 관련도 상위 최대 30건만 가져오므로 건수·순위·전체 목록을 정확히 답할 수 없다.
집계 의도가 보이면 배치가 만든 기록 꼬리표 표(record_index)에서 조건에 맞는 기록을 직접 센다.
자유 SQL을 LLM에 맡기지 않고, 정해진 틀(조건: 날짜/월/지점/포함 단어/동의어, 묶음: 지점/월/일/분류)만 쓴다.
결과는 "[집계 결과]" 블록으로 LLM에 주고, 건수는 그 숫자를 그대로 쓰도록 지시한다.
"""

import re
import sqlite3
from datetime import date

from shared.exact_search import contains_code, exact_targets, loose_text
from shared.text import contains_term, normalize_text
from shared.records import query_filters

_COUNT = re.compile(
    r"몇\s*(?:건|개|번|회|명|곳)|건수|개수|몇건|얼마나\s*(?:많|자주|들어|접수|발생)|통계|현황|합계|총\s*몇|"
    r"많이\s*(?:들어|발생|접수|온|오는|나온)|가장\s*많|제일\s*많|많은\s*(?:순|곳|지점|유형)|순위|비율|추이|"
    r"(?:지점|월|일|날짜|일자|분류|유형|업무|부서|종류|카테고리)\s*(?:별|마다)|어느\s*지점")
_LIST = re.compile(r"전부|모두|전체\s*(?:목록|내역|다)|목록|리스트|다\s*(?:보여|알려|찾아|뽑아)|내역\s*(?:전부|다)")
_GROUPS = [
    ("branch", re.compile(r"지점\s*(?:별|마다)|어느\s*지점|지점\s*순위|많은\s*지점|지점이\s*(?:가장|제일)|(?:가장|제일)\s*많[^\n]{0,12}지점")),
    ("month", re.compile(r"월\s*(?:별|마다)|달\s*(?:별|마다)|추이")),
    ("md", re.compile(r"(?:일|날짜|일자)\s*(?:별|마다)")),
    ("category", re.compile(r"(?:분류|유형|업무|종류|카테고리)\s*(?:별|마다)|(?:어떤|무슨)\s*(?:문의|유형)|많은\s*유형|유형\s*순위|"
                            r"(?:가장|제일)\s*많[^\n]{0,15}(?:유형|분류|업무|종류)")),
]
_GROUP_LABEL = {"branch": "지점별", "month": "월별", "md": "일별", "category": "분류별"}
# 조건 단어에서 뺄 말 (집계 표현, 일반 명사)
_STOP = {
    "문의", "건", "건수", "개수", "몇", "수", "통계", "현황", "지점", "월", "일", "날짜", "일자", "분류", "유형", "업무", "부서",
    "종류", "카테고리", "전체", "전부", "목록", "리스트", "내역", "이번", "달", "지난달", "저번", "오늘", "어제", "올해", "가장",
    "제일", "순위", "기록", "비율", "추이", "처리", "조치", "방법", "관련", "내용", "사례", "개", "년", "주", "번", "회", "명",
    "곳", "총", "합계", "접수", "발생", "어디", "어느", "무슨", "어떤", "별", "마다", "요청",
}


def detect_intent(query: str) -> dict | None:
    """집계 의도 → {"count": bool, "list": bool, "group_by": str|None}. 아니면 None."""
    count = bool(_COUNT.search(query))
    listing = bool(_LIST.search(query))
    if not (count or listing):
        return None
    group_by = next((field for field, p in _GROUPS if p.search(query)), None)
    return {"count": count or group_by is not None, "list": listing, "group_by": group_by}


def _relative_month(query: str, today: date) -> int | None:
    if re.search(r"이번\s*달|금월|당월", query):
        return today.month
    if re.search(r"지난\s*달|저번\s*달|전월", query):
        return 12 if today.month == 1 else today.month - 1
    return None


def _relative_day(query: str, today: date) -> str | None:
    from datetime import timedelta

    if "오늘" in query:
        return today.strftime("%m-%d")
    if "어제" in query:
        return (today - timedelta(days=1)).strftime("%m-%d")
    return None


def _content_keywords(query: str, consumed: list[str]) -> list[str]:
    """조건으로 쓸 내용어 (명사/영문). 집계 표현·날짜·지점·동의어로 처리한 말은 제외."""
    from shared.keyword_search import kiwi_morphs

    text = query
    for c in sorted(consumed, key=len, reverse=True):  # 긴 말부터 지워 짧은 말이 긴 말을 깨지 않게
        text = text.replace(c, " ")
    morphs = kiwi_morphs(text)
    if morphs is None:
        words = re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9]+", text)
    else:
        words = [m.form for m in morphs if m.tag in ("NNG", "NNP", "SL", "SH", "XR")]
    out = []
    for w in words:
        w = w.strip()
        if len(w) < 2 or w in _STOP or w.isdigit():
            continue
        out.append(w)
    return list(dict.fromkeys(out))


def aggregate(conn: sqlite3.Connection, query: str, expansions: list[dict] | None = None,
              today: date | None = None, list_limit: int = 30, condition_query: str | None = None) -> dict | None:
    """query로 집계 의도를 판단하고, condition_query(멀티턴 재작성 질문, 없으면 query)에서 조건을 뽑는다."""
    intent = detect_intent(query)
    if intent is None:
        return None
    today = today or date.today()
    try:
        total_records = conn.execute("SELECT COUNT(*) FROM record_index").fetchone()[0]
    except sqlite3.OperationalError:
        return None
    if not total_records:
        return None

    cq = condition_query or query
    where, params, desc, consumed = [], [], [], []
    f = query_filters(cq)
    md = f.get("date") or _relative_day(cq, today)
    month = None if md else (f.get("month") or _relative_month(cq, today))
    if md:
        where.append("md = ?")
        params.append(md)
        desc.append(f"날짜 {md}")
    elif month:
        where.append("month = ?")
        params.append(month)
        desc.append(f"{month}월")
    if f.get("branch"):
        where.append("branch = ?")
        params.append(f["branch"])
        desc.append(f"지점 {f['branch']}")
        consumed.append(f["branch"])
    consumed += [m.group(0) for m in re.finditer(r"(?<![A-Za-z0-9\-_])\d{1,4}\s*[./년월](?:\s*\d{1,2}\s*일?)?", cq)]

    # 포함 조건은 정확 일치 검색·검색 가산점과 같은 비교 규칙(shared.exact_search / shared.text)을 SQLite 함수로 쓴다.
    # (LIKE는 "_"/"%"를 와일드카드로 해석해 "ERR_502" 같은 코드가 과다 집계되고, 규칙이 다르면 안내 블록끼리 숫자가 어긋난다)
    conn.create_function("has_code", 2, lambda norm, needle: contains_code(loose_text(norm), needle), deterministic=True)
    conn.create_function("has_term", 2, contains_term, deterministic=True)
    for t in exact_targets(cq):  # 오류코드·문서번호·조항·따옴표 문구는 글자 그대로 포함 조건
        where.append("has_code(norm_text, ?)" if t.kind == "code" else "instr(norm_text, ?) > 0")
        params.append(t.needle)
        desc.append(f"'{t.text}' 포함")
        consumed.append(t.text)
    for e in expansions or []:
        names = [e["term"], *e["aliases"]]
        where.append("(" + " OR ".join("has_term(norm_text, ?)" for _ in names) + ")")
        params += [normalize_text(n) for n in names]
        desc.append(f"'{e['term']}'(또는 {', '.join(e['aliases'])}) 포함")
        consumed.append(e["term"])
    for kw in _content_keywords(cq, consumed):
        where.append("instr(norm_text, ?) > 0")
        params.append(normalize_text(kw))
        desc.append(f"'{kw}' 포함")

    # 조건은 한 번만 평가해 임시 표에 담고, 건수·묶음·목록은 그 표에서 계산한다
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    conn.execute("DROP TABLE IF EXISTS temp.agg_hits")
    conn.execute(f"CREATE TEMP TABLE agg_hits AS SELECT chunk_id, date, md, month, branch, category, text "
                 f"FROM record_index{clause}", params)
    try:
        total = conn.execute("SELECT COUNT(*) FROM agg_hits").fetchone()[0]
        result = {"conditions": desc or ["조건 없음 (전체 기록)"], "total": total, "all_records": total_records,
                  "group_by": intent["group_by"], "groups": [], "items": []}
        listing = intent["list"] or total <= 10
        if intent["group_by"] and total:
            field = intent["group_by"]
            rows = conn.execute(f"SELECT COALESCE({field}, '(미상)') AS k, COUNT(*) AS n FROM agg_hits "
                                f"GROUP BY k ORDER BY n DESC, k LIMIT 15").fetchall()
            result["groups"] = [(str(r[0]), r[1]) for r in rows]
            unknown = sum(n for k, n in result["groups"] if k == "(미상)")
            if field == "category" and unknown > total / 2:
                # txt 기록처럼 분류 정보가 없으면 유형별로 셀 수 없다 → 기록 목록을 주고 LLM이 유형을 정리하게 한다
                result["groups"] = []
                result["note"] = ("분류 정보가 없는 기록이 많아 유형별 건수 대신 기록 목록을 제공합니다. "
                                  "목록을 보고 유형을 정리하되 건수는 대략임을 밝히세요.")
                listing = True
        if listing and total:
            rows = conn.execute("SELECT date, branch, category, text FROM agg_hits "
                                "ORDER BY month DESC, md DESC, chunk_id LIMIT ?", (list_limit,)).fetchall()
            result["items"] = [{"date": r[0], "branch": r[1], "category": r[2], "text": r[3]} for r in rows]
    finally:
        conn.execute("DROP TABLE IF EXISTS temp.agg_hits")
    return result


def describe_aggregate(result: dict | None) -> str:
    if not result:
        return ""
    lines = ["[집계 결과] 문의 기록 표에서 조건에 맞는 기록을 직접 센 값입니다. 건수·순위는 이 숫자를 그대로 쓰세요.",
             f"- 조건: {', '.join(result['conditions'])}",
             f"- 조건에 맞는 기록: {result['total']}건 (전체 기록 {result['all_records']}건 중)"]
    if result.get("note"):
        lines.append(f"- 참고: {result['note']}")
    if result["groups"]:
        label = _GROUP_LABEL.get(result["group_by"], "묶음별")
        lines.append(f"- {label}: " + ", ".join(f"{k} {n}건" for k, n in result["groups"]))
    if result["items"]:
        shown = len(result["items"])
        lines.append(f"- 기록 목록 (최근 순 {shown}건" + (f", 전체 {result['total']}건 중 일부" if result["total"] > shown else "") + "):")
        for it in result["items"]:
            head = " · ".join(str(x) for x in (it["date"], it["branch"], it["category"]) if x)
            body = " / ".join(line.strip() for line in it["text"].splitlines() if line.strip() and not line.startswith("["))
            lines.append(f"  - {head}: {body[:120]}")
    return "\n".join(lines)
