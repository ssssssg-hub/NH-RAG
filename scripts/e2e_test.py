"""NH-RAG E2E 테스트 실행기 (개발 PC 전용). 테스트 케이스: tests/e2e/TEST_CASES.md

임시 디렉토리에 시험 문서/데이터를 만들고 모의 LLM(scripts/mock_llm.py)을 띄운 뒤
배치(B) → 서버 API(S) → 실제 Chrome 화면(U) 순으로 진행한다. 실제 data/, documents/는 건드리지 않는다.

사용법:
  pip install -r requirements-dev.txt
  python scripts/e2e_test.py              # Chrome 창이 열려 화면 케이스를 진행
  python scripts/e2e_test.py --headless   # 창 없이
결과: logs/e2e_report.md (+ 스크린샷 경로가 보고서에 표시됨)
"""

import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
RESULTS: list[tuple[str, str, bool, str]] = []


def check(case_id: str, name: str, ok, detail: str = ""):
    ok = bool(ok)
    RESULTS.append((case_id, name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'} {case_id} {name}" + (f" — {detail}" if detail else ""), flush=True)
    return ok


def guard(case_id: str, name: str):
    """케이스 실행 중 예외가 나면 FAIL로 기록하고 다음 케이스로 진행한다."""
    def deco(fn):
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                check(case_id, name, False, f"예외: {type(e).__name__}: {str(e)[:200]}")
        return wrapper
    return deco


# ── 환경 ──────────────────────────────────────────────────


class Env:
    def __init__(self, args):
        self.work = Path(tempfile.mkdtemp(prefix="nh_rag_e2e_"))
        self.docs = self.work / "docs"
        self.data = self.work / "data"
        self.logs = self.work / "logs"
        self.shots = self.work / "shots"
        for d in (self.docs, self.data, self.logs, self.shots):
            d.mkdir(parents=True, exist_ok=True)
        self.port = args.port
        self.llm_port = args.llm_port
        self.base = f"http://127.0.0.1:{self.port}"
        self.server: subprocess.Popen | None = None
        self.mock: subprocess.Popen | None = None
        self.env = dict(os.environ)
        self.env.update({
            "NH_RAG_DOCUMENTS_DIR": str(self.docs),
            "NH_RAG_DATA_DIR": str(self.data),
            "NH_RAG_LOG_DIR": str(self.logs),
            "NH_RAG_PORT": str(self.port),
            "NH_RAG_DATA_VERSION_CHECK_INTERVAL": "3",
            "NH_RAG_LLM_STREAM_TIMEOUT": "5",
            "NH_RAG_LLM_STREAM_MAX_RETRIES": "0",
            "COLUMNS": "140",
            "PYTHONIOENCODING": "utf-8",
        })
        if not args.real_llm:
            self.env.update({
                "NH_RAG_OPENAI_API_BASE": f"http://127.0.0.1:{self.llm_port}/v1",
                "NH_RAG_OPENAI_API_KEY": "mock",
                "NH_RAG_CHAT_MODEL": "mock",
            })

    # 모의 LLM
    def start_mock(self):
        self.mock = subprocess.Popen([PY, str(ROOT / "scripts" / "mock_llm.py"), "--port", str(self.llm_port)],
                                     cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                httpx.get(f"http://127.0.0.1:{self.llm_port}/stats", timeout=1)
                return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("모의 LLM 기동 실패")

    def stop_mock(self):
        if self.mock:
            self.mock.terminate()
            self.mock.wait(10)
            self.mock = None

    def llm_stats(self) -> dict:
        return httpx.get(f"http://127.0.0.1:{self.llm_port}/stats", timeout=5).json()

    # 서버
    def start_server(self, **extra):
        env = dict(self.env, **{k: str(v) for k, v in extra.items()})
        log = open(self.work / "server.out", "a")
        self.server = subprocess.Popen([PY, "-m", "backend.app"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + 240
        while time.time() < deadline:
            if self.server.poll() is not None:
                raise RuntimeError("서버가 종료됨: " + (self.work / "server.out").read_text()[-500:])
            try:
                if httpx.get(self.base + "/", timeout=1).status_code == 200:
                    return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("서버 기동 시간 초과")

    def stop_server(self, kill=False):
        if self.server:
            if kill:
                self.server.kill()
            else:
                self.server.terminate()
            try:
                self.server.wait(15)
            except subprocess.TimeoutExpired:
                self.server.kill()
            self.server = None

    def pause_server(self):
        os.kill(self.server.pid, signal.SIGSTOP)

    def resume_server(self):
        os.kill(self.server.pid, signal.SIGCONT)

    # 배치
    def batch(self, *args, **extra) -> tuple[int, str]:
        env = dict(self.env, **{k: str(v) for k, v in extra.items()})
        p = subprocess.run([PY, "-m", "batch.batch", *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
        return p.returncode, p.stdout + p.stderr

    def batch_async(self, *args) -> subprocess.Popen:
        return subprocess.Popen([PY, "-m", "batch.batch", *args], cwd=ROOT, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_batch_locked(self, proc: subprocess.Popen, timeout: float = 120) -> bool:
        """비동기로 띄운 배치가 잠금(data/batch.lock)을 실제로 잡을 때까지 기다린다 (고정 대기 대신)."""
        import fcntl

        lock = self.data / "batch.lock"
        deadline = time.time() + timeout
        while time.time() < deadline and proc.poll() is None:
            if lock.exists():
                with open(lock, "a+") as f:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        return True  # 다른 프로세스(첫 배치)가 잡고 있음
            time.sleep(0.1)
        return False

    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.data / "nh_rag.db")
        conn.row_factory = sqlite3.Row
        return conn

    def statuses(self) -> dict[str, str]:
        with self.db() as c:
            return {r["doc_id"]: r["status"] for r in c.execute("SELECT doc_id, status FROM document_meta")}

    def server_log(self) -> str:
        path = self.logs / "server.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""


def _under_rosetta() -> bool:
    """x86_64 Python이 Apple Silicon에서 Rosetta 에뮬레이션으로 실행 중인지."""
    import platform

    if sys.platform != "darwin" or platform.machine() != "x86_64":
        return False
    r = subprocess.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True)
    return r.stdout.strip() == "1"


def table_value(output: str, label: str) -> int | None:
    m = re.search(re.escape(label) + r"\s*│\s*(\d+)", output)
    return int(m.group(1)) if m else None


# ── 시험 문서 ─────────────────────────────────────────────


def make_documents(d: Path):
    (d / "인사").mkdir(exist_ok=True)
    (d / "knowledge.txt").write_text(
        "# 축구 뉴스 자동화 프로젝트\n\n카카오톡 메시지 전송은 scripts/kakao/message.py 모듈이 담당한다.\n"
        "뉴스 크롤러는 real_madrid_news.py 파일이다.\n", encoding="utf-8")
    (d / "인사" / "휴가규정.md").write_text(
        "# 휴가 규정\n\n## 연차 휴가\n- 1년 이상 근속한 직원은 연차 휴가 15일을 받는다.\n"
        "- 연차 신청은 인사팀에 휴가 시작 3일 전까지 HR-포털로 제출한다.\n\n## 경조 휴가\n- 본인 결혼: 5일\n- 부모 사망: 5일\n",
        encoding="utf-8")
    (d / "출장비.csv").write_bytes("항목,한도,비고\n숙박비,120000원,1박 기준\n식비,40000원,1일 기준\n교통비,실비,KTX 일반실\n".encode("cp949"))
    ns = 'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"'
    cell = lambda t: f"<hp:tc><hp:subList><hp:p><hp:run><hp:t>{t}</hp:t></hp:run></hp:p></hp:subList></hp:tc>"  # noqa: E731
    xml = (f"<hs:sec {ns}><hp:p><hp:run><hp:t>보안 규정 제12조: 사내 문서의 외부 반출은 정보보호팀 승인 후에만 가능하다.</hp:t></hp:run></hp:p>"
           f"<hp:p><hp:run><hp:tbl><hp:tr>{cell('등급')}{cell('승인자')}</hp:tr><hp:tr>{cell('대외비')}{cell('정보보호팀장')}</hp:tr>"
           "</hp:tbl></hp:run></hp:p></hs:sec>")
    with zipfile.ZipFile(d / "보안규정.hwpx", "w") as z:
        z.writestr("mimetype", "application/hwp+zip")
        z.writestr("Contents/section0.xml", xml)
    (d / "DRM문서.hwpx").write_bytes(b"\x00DRMONE-ENCRYPTED" * 50)
    (d / "보고서.docx").write_bytes(b"PK\x03\x04")
    (d / "~$잠금.txt").write_text("lock", encoding="utf-8")
    (d / "임시.txt").write_text("삭제 테스트용 임시 문서입니다. 곧 삭제됩니다.", encoding="utf-8")
    (d / "travel.pdf").write_bytes(_pdf("Travel policy 2026: overnight hotel limit is 120000 KRW per night. Approval by finance team."))
    (d / "scan.pdf").write_bytes(_pdf(""))


def _pdf(text: str) -> bytes:
    stream = (f"BT /F1 12 Tf 40 700 Td ({text}) Tj ET" if text else "").encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    return out


# ── API 헬퍼 ──────────────────────────────────────────────


def chat(env: Env, message: str, session_id: str | None = None, stop_after_tokens: int | None = None, timeout=120):
    events, etype, data = [], None, []
    tokens = 0
    with httpx.stream("POST", env.base + "/api/chat", json={"message": message, "session_id": session_id}, timeout=timeout) as r:
        if r.status_code != 200:
            return [("http", str(r.status_code))]
        for line in r.iter_lines():
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                etype = line[6:].strip()
            elif line.startswith("data:"):
                v = line[5:]
                data.append(v[1:] if v.startswith(" ") else v)
            elif line == "" and (etype or data):
                events.append((etype, "\n".join(data)))
                if etype == "token":
                    tokens += 1
                    if stop_after_tokens and tokens >= stop_after_tokens:
                        return events
                etype, data = None, []
    return events


def names(events):
    return [e for e, _ in events]


def first_source(events) -> str | None:
    for e, d in events:
        if e == "sources":
            return json.loads(d)[0]["file_name"]
    return None


def session_of(events) -> str | None:
    for e, d in events:
        if e == "session":
            return json.loads(d)["session_id"]
    return None


def history(env: Env, sid: str):
    return httpx.get(env.base + "/api/chat/history", params={"session_id": sid}, timeout=10)


# ── B. 배치 ───────────────────────────────────────────────


def run_batch_cases(env: Env):
    print("\n== B. 배치 ==", flush=True)
    make_documents(env.docs)

    code, out = env.batch()
    st = env.statuses()
    expected = {"knowledge.txt", "인사/휴가규정.md", "출장비.csv", "보안규정.hwpx", "travel.pdf", "임시.txt"}
    with env.db() as c:
        ents = c.execute("SELECT COUNT(*) FROM graph_entity").fetchone()[0]
        rels = c.execute("SELECT COUNT(*) FROM graph_relation").fetchone()[0]
    check("B-01", "신규 임베딩 + 형식별 파서", code == 0 and all(st.get(d) == "embedded" for d in expected) and ents > 0 and rels > 0,
          f"code={code} embedded={sorted(d for d in st if st[d] == 'embedded')} 엔티티/관계={ents}/{rels}")
    check("B-02", "미지원 형식 경고(BR-01)", "보고서.docx" in out and "복호화 후" in out and table_value(out, "미지원 형식 (건너뜀)") == 1)
    with env.db() as c:
        reasons = {r["doc_id"]: r["error_message"] for r in c.execute("SELECT doc_id, error_message FROM document_meta WHERE status='unsupported'")}
    check("B-03", "DRM/스캔 문서 처리 + 잠금 파일 무시",
          set(reasons) == {"DRM문서.hwpx", "scan.pdf"} and all(reasons.values()) and "~$잠금.txt" not in st, json.dumps(reasons, ensure_ascii=False)[:150])

    code, out = env.batch()
    check("B-04", "증분: 변경 없음", code == 0 and "변경된 문서 없음" in out)

    with open(env.docs / "knowledge.txt", "a", encoding="utf-8") as f:
        f.write("\n일정 알림은 매일 오전 8시에 전송된다.\n")
    first = env.batch_async()
    env.wait_batch_locked(first)
    code2, out2 = env.batch()
    out1, _ = first.communicate(timeout=900)
    check("B-05", "증분: 수정 감지", first.returncode == 0 and table_value(out1, "처리 완료") == 1, f"처리={table_value(out1, '처리 완료')}")
    check("B-07", "동시 실행 차단", code2 == 2 and "다른 배치가 실행 중" in out2, f"code={code2}")

    (env.docs / "임시.txt").unlink()
    code, out = env.batch()
    with env.db() as c:
        left = c.execute("SELECT COUNT(*) FROM chunk_tokens WHERE doc_id='임시.txt'").fetchone()[0]
    check("B-06", "증분: 삭제 정리", code == 0 and table_value(out, "삭제") == 1 and "임시.txt" not in env.statuses() and left == 0)

    env.stop_mock()
    (env.docs / "장애.txt").write_text("LLM 장애 중 추가된 문서입니다. 비상 연락망은 총무팀이 관리한다.", encoding="utf-8")
    code, out = env.batch()
    partial = env.statuses().get("장애.txt")
    env.start_mock()
    code_b, _ = env.batch()
    recovered = env.statuses().get("장애.txt")
    check("B-08", "LLM 장애 시 partial → 재실행 시 회복", partial == "partial" and recovered == "embedded" and code_b == 0,
          f"1차={partial} 2차={recovered}")

    code, out = env.batch("--status")
    check("B-09", "--status 출력", code == 0 and "문서 상태" in out and "최근 실행 이력" in out and "unsupported" in out)

    before = env.statuses()
    code, out = env.batch(NH_RAG_EMBEDDING_MODEL_PATH=str(ROOT / "models" / "other-model"))
    check("B-10", "임베딩 모델 불일치 가드", code == 2 and "--full" in out and env.statuses() == before, f"code={code}")


# ── S. 서버 / API ─────────────────────────────────────────


def run_api_cases(env: Env):
    print("\n== S. 서버 / API ==", flush=True)
    env.start_server()

    r = httpx.get(env.base + "/")
    check("S-14", "정적 파일 Cache-Control", r.headers.get("cache-control") == "no-cache")

    ev = chat(env, "외부 반출 승인자는 누구야?")
    n = names(ev)
    done = [d for e, d in ev if e == "done"]
    check("S-01", "SSE 이벤트 순서", n[:2] == ["session", "sources"] and n.count("token") > 3 and n[-1] == "done"
          and json.loads(done[0]).get("message_id"), f"{n[:3]}…{n[-1]} (token {n.count('token')}개)")

    cases = [("외부 반출 승인자는 누구야?", "보안규정.hwpx"), ("숙박비 한도가 얼마야?", "출장비.csv"),
             ("연차 휴가는 며칠이야?", "휴가규정.md"), ("카카오톡 메시지 전송 모듈은?", "knowledge.txt"),
             ("hotel limit per night", "travel.pdf")]
    got = [(q, first_source(chat(env, q))) for q, _ in cases]
    ok = all(g == a for (_, g), (_, a) in zip(got, cases))
    check("S-02", "검색 정확도 (1번 출처 = 정답)", ok, ", ".join(f"{q[:8]}→{g}" for q, g in got))

    totals = [int(m) for m in re.findall(r"검색 완료 (?!rewrite).*?total=(\d+)ms", env.server_log())][-5:]
    note = ""
    if _under_rosetta():
        note = " ※ x86_64 Python이 Apple Silicon에서 Rosetta로 실행 중: 임베딩이 네이티브 대비 약 10배 느려 판정 불가"
    check("S-05", "단일 질문 검색 지연 < 1초", totals and max(totals) < 1000, f"최근 5건 total(ms)={totals}{note}")

    codes = [httpx.post(env.base + "/api/chat", json={"message": m}).status_code for m in ("", "   ", "가" * 2001)]
    check("S-03", "입력 검증 400", codes == [400, 400, 400], str(codes))

    results, probes = [], []

    def worker(q):
        results.append(names(chat(env, q)))

    threads = [threading.Thread(target=worker, args=(f"연차 휴가 신청 방법 {i}",)) for i in range(5)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    while any(t.is_alive() for t in threads):
        t0 = time.perf_counter()
        httpx.post(env.base + "/api/chat/new", timeout=10)
        probes.append((time.perf_counter() - t0) * 1000)
        time.sleep(0.3)
    for t in threads:
        t.join()
    check("S-04", "동시 5건 + 스트리밍 중 응답성", len(results) == 5 and all(r[-1] == "done" for r in results)
          and probes and max(probes) < 300, f"/api/chat/new 최대 {max(probes or [0]):.0f}ms ({len(probes)}회)")

    before = env.llm_stats()["rewrite"]
    ev1 = chat(env, "숙박비 한도가 얼마야?")
    sid = session_of(ev1)
    ev2 = chat(env, "그럼 식비는?", sid)
    rewrites = env.llm_stats()["rewrite"] - before
    check("S-06", "멀티턴 재작성", rewrites == 1 and first_source(ev2) == "출장비.csv", f"재작성 {rewrites}회, 출처={first_source(ev2)}")

    msgs = history(env, sid).json()["messages"]
    roles = [m["role"] for m in msgs]
    check("S-07", "이력 정합성", roles == ["user", "assistant", "user", "assistant"]
          and [m["content"] for m in msgs if m["role"] == "user"] == ["숙박비 한도가 얼마야?", "그럼 식비는?"])

    ev = chat(env, "[[error]] 오류 테스트", sid)
    after = [m["role"] for m in history(env, sid).json()["messages"]]
    check("S-08", "LLM 오류 시 error 이벤트 + 롤백", "error" in names(ev) and after == roles, f"{names(ev)}")

    before = env.llm_stats()["stream_cancelled"]
    chat(env, "[[slow]] 연차 휴가는 며칠이야?", sid, stop_after_tokens=3)
    time.sleep(2.5)
    cancelled = env.llm_stats()["stream_cancelled"] - before
    last = history(env, sid).json()["messages"][-1]
    check("S-09", "중단 시 LLM 스트림 종료 + 부분 응답 저장", cancelled >= 1 and last["role"] == "assistant" and last["content"],
          f"중단 스트림 +{cancelled}, 저장된 부분 응답 {len(last['content'])}자")

    bad = [httpx.get(env.base + "/api/documents/text", params={"doc_id": d}).status_code for d in ("../../.env", "없음.txt", "DRM문서.hwpx")]
    good = httpx.get(env.base + "/api/documents/text", params={"doc_id": "보안규정.hwpx"})
    check("S-10", "원문 API 보안", bad == [404, 404, 404] and good.status_code == 200 and "정보보호팀장" in good.json()["text"], str(bad))

    mid = json.loads([d for e, d in ev2 if e == "done"][0])["message_id"]
    fb = httpx.post(env.base + "/api/feedback", json={"session_id": sid, "message_id": mid, "rating": "down", "comment": "e2e"})
    fb_state = [m.get("feedback") for m in history(env, sid).json()["messages"] if m["id"] == mid]
    check("S-11", "피드백 API", fb.status_code == 200 and fb_state == ["down"])

    (env.docs / "재택근무.md").write_text("# 재택근무 지침\n\n- 재택근무는 주 2회까지 가능하다.\n- 신청은 팀장 승인 후 근태 시스템에 등록한다.\n", encoding="utf-8")
    code, _ = env.batch()
    time.sleep(4)
    src = first_source(chat(env, "재택근무는 주 몇 회까지 가능해?"))
    check("S-13", "서버 실행 중 배치 반영 (재시작 없음)", code == 0 and src == "재택근무.md", f"출처={src}")

    count = len(history(env, sid).json()["messages"])
    env.stop_server()
    env.start_server()
    r = history(env, sid)
    check("S-12", "서버 재시작 후 세션 유지", r.status_code == 200 and len(r.json()["messages"]) == count, f"{count}건")


# ── U. 화면 ───────────────────────────────────────────────


def run_ui_cases(env: Env, headless: bool):
    from playwright.sync_api import sync_playwright

    print("\n== U. 화면 (Chrome) ==", flush=True)
    shots = env.shots
    if env.server is None:
        env.start_server()

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=headless, slow_mo=0 if headless else 60)
        ctx = browser.new_context(viewport={"width": 1200, "height": 820})
        page = ctx.new_page()
        js_errors = []
        page.on("pageerror", lambda e: js_errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())

        def send(text):
            page.fill("#messageInput", text)
            page.press("#messageInput", "Enter")

        def streaming():
            return page.evaluate("document.querySelector('#sendBtn').classList.contains('stop-mode')")

        def wait_idle(timeout=60000):
            page.wait_for_function("!document.querySelector('#sendBtn').classList.contains('stop-mode')", timeout=timeout)

        last_ai = lambda: page.locator(".message-row.ai").last  # noqa: E731

        @guard("U-01", "첫 화면")
        def u01():
            page.goto(env.base)
            page.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            check("U-01", "첫 화면", page.is_visible(".welcome") and page.is_hidden("#connBanner"))
            page.screenshot(path=str(shots / "U-01_welcome.png"))

        @guard("U-02", "진행 상태 / 실시간 스트리밍 / 출처 선표시")
        def u02_04():
            # 페이지 안에서 직접 측정: 완료 전 본문 재렌더 횟수, 완료 전 출처 표시 여부
            page.evaluate("""(() => {
                window.__renders = 0; window.__sourcesEarly = false;
                const mo = new MutationObserver(() => {
                    const r = [...document.querySelectorAll('.message-row.ai')].pop();
                    if (!r || !document.querySelector('#sendBtn').classList.contains('stop-mode')) return;
                    if (r.querySelector('.source-item')) window.__sourcesEarly = true;
                    const c = r.querySelector('.message-content');
                    if (!r.querySelector('.status-indicator') && c.innerText.length && c.innerText.length !== window.__lastLen) {
                        window.__lastLen = c.innerText.length; window.__renders++;
                    }
                });
                mo.observe(document.getElementById('chatArea'), {childList: true, subtree: true, characterData: true});
            })()""")
            send("외부 반출 승인자는 누구야?")
            page.wait_for_selector(".status-indicator", timeout=5000)
            status = page.inner_text(".status-indicator")
            check("U-02", "진행 상태 표시", ("검색 중" in status or "생성 중" in status) and page.locator(".typing-indicator").count() == 1, status.strip()[:20])
            wait_idle()
            distinct = page.evaluate("window.__renders")
            sources_early = page.evaluate("window.__sourcesEarly")
            check("U-03", "실시간 스트리밍 (완료 전 갱신)", distinct >= 3, f"완료 전 본문 재렌더 {distinct}회")
            check("U-04", "출처 선표시 (완료 전)", sources_early and last_ai().locator(".source-index").first.inner_text() == "1")
            page.screenshot(path=str(shots / "U-04_answer.png"))
            check("U-05", "완료 후 액션 (복사/👍/👎)", last_ai().locator(".copy-message-btn").count() == 1 and last_ai().locator(".feedback-btn").count() == 2)

        @guard("U-06", "원문 보기")
        def u06():
            last_ai().locator(".sources-toggle").click()
            opener = last_ai().locator("button.source-name").first
            opener.click()
            page.wait_for_selector(".doc-viewer .doc-text", timeout=10000)
            marked = page.locator(".doc-viewer mark").count() == 1
            page.screenshot(path=str(shots / "U-06_docviewer.png"))
            page.keyboard.press("Escape")
            focused = page.evaluate("document.activeElement && document.activeElement.classList.contains('source-name')")
            check("U-06", "원문 보기 모달 + 강조 + Esc/포커스 복귀", marked and page.locator(".doc-viewer").count() == 0 and focused)

        @guard("U-08", "피드백")
        def u08():
            last_ai().locator(".feedback-btn").nth(1).click()
            page.fill(".feedback-form input", "E2E 의견")
            page.click(".feedback-form button")
            page.wait_for_selector(".feedback-thanks")
            page.reload()
            page.wait_for_selector(".message-row.ai")
            check("U-08", "피드백 저장 + 새로고침 후 유지", last_ai().locator(".feedback-btn.active").count() == 1)

        @guard("U-09", "새로고침 복원 / 새 탭")
        def u09():
            rows = page.locator(".message-row").count()
            page.reload()
            page.wait_for_selector(".message-row")
            restored = page.locator(".message-row").count() == rows
            tab = ctx.new_page()
            tab.goto(env.base)
            tab.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            fresh = tab.locator(".welcome").count() == 1 and tab.locator(".message-row").count() == 0
            tab.close()
            check("U-09", "같은 탭 복원 / 새 탭은 새 대화", restored and fresh, f"{rows}행 복원")

        @guard("U-07", "복사 (HTTP 내부망 주소)")
        def u07():
            ip = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
            if not ip:
                check("U-07", "복사 (HTTP 내부망 주소)", True, "LAN IP 없음 → 건너뜀")
                return
            lan = ctx.new_page()
            lan.goto(f"http://{ip}:{env.port}")
            lan.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            secure = lan.evaluate("window.isSecureContext")
            lan.fill("#messageInput", "연차 휴가는 며칠이야?")
            lan.press("#messageInput", "Enter")
            lan.wait_for_function("!document.querySelector('#sendBtn').classList.contains('stop-mode')", timeout=60000)
            btn = lan.locator(".message-row.ai .copy-message-btn").last
            btn.click()
            text = btn.inner_text()
            lan.close()
            check("U-07", "복사 (HTTP 내부망 주소, clipboard API 없음)", not secure and "복사됨" in text, f"http://{ip} secure={secure} → '{text}'")

        @guard("U-10", "중지")
        def u10():
            send("[[slow]] 연차 휴가는 며칠이야?")
            page.wait_for_function("(() => { const r=[...document.querySelectorAll('.message-row.ai')].pop(); return r && !r.querySelector('.status-indicator') && r.querySelector('.message-content').innerText.length > 5; })()", timeout=30000)
            page.click("#sendBtn")
            wait_idle()
            note = last_ai().locator(".message-note")
            check("U-10", "중지: 부분 답변 유지 + 안내", note.count() == 1 and "중지" in note.inner_text()
                  and len(last_ai().locator(".message-content").inner_text()) > 5 and not streaming())

        @guard("U-11", "LLM 오류 + 다시 시도")
        def u11():
            q = f"[[error-once]] 숙박비 한도 {time.time():.0f}"
            send(q)
            wait_idle()
            body = last_ai().locator(".message-content").inner_text()
            notice = last_ai().locator(".failure-notice")
            ok1 = "응답 생성에 실패했습니다" in body and notice.count() == 1
            notice_text = notice.inner_text() if ok1 else body
            page.screenshot(path=str(shots / "U-11_error.png"))
            users_before = page.locator(".message-row.user").count()
            notice.locator(".retry-btn").click()
            wait_idle()
            ok2 = last_ai().locator(".failure-notice").count() == 0 and "모의 LLM" in last_ai().locator(".message-content").inner_text()
            check("U-11", "오류 안내 → 다시 시도 성공", ok1 and ok2 and page.locator(".message-row.user").count() == users_before,
                  notice_text.strip()[:60])

        @guard("U-12", "LLM 무응답")
        def u12():
            send("[[hang]] 응답 없는 질문")
            wait_idle(timeout=40000)
            notice = last_ai().locator(".failure-notice")
            check("U-12", "LLM 무응답 → 서버 타임아웃 안내", notice.count() == 1 and notice.locator(".retry-btn").count() == 1, notice.inner_text()[:60] if notice.count() else "")

        @guard("U-13", "서버 멈춤 (watchdog)")
        def u13():
            wp = ctx.new_page()
            wp.add_init_script("window.__NH_RAG_TIMEOUTS__ = {first: 5000, idle: 4000};")
            wp.goto(env.base)
            wp.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            wp.fill("#messageInput", "[[slow]] 휴가 규정 알려줘")
            wp.press("#messageInput", "Enter")
            wp.wait_for_function("(() => { const r=[...document.querySelectorAll('.message-row.ai')].pop(); return r && r.querySelector('.message-content').innerText.length > 5 && !r.querySelector('.status-indicator'); })()", timeout=30000)
            env.pause_server()
            try:
                wp.wait_for_selector(".failure-notice", timeout=15000)
                text = wp.inner_text(".failure-notice")
            finally:
                env.resume_server()
            wp.screenshot(path=str(shots / "U-13_watchdog.png"))
            wp.close()
            check("U-13", "서버 멈춤 → 무응답 감시 안내", "지연되어" in text, text[:50])

        @guard("U-14", "서버 종료 중 끊김")
        def u14():
            send("[[slow]] 출장비 기준 알려줘")
            page.wait_for_function("(() => { const r=[...document.querySelectorAll('.message-row.ai')].pop(); return r && r.querySelector('.message-content').innerText.length > 5 && !r.querySelector('.status-indicator'); })()", timeout=30000)
            env.stop_server(kill=True)
            wait_idle()
            notice = last_ai().locator(".failure-notice").inner_text()
            partial = len(last_ai().locator(".message-content").inner_text()) > 5
            check("U-14", "서버 종료 → 부분 답변 + 끊김 안내", partial and "연결이 끊겨" in notice, notice[:50])

        @guard("U-15", "연결 불가 / 다시 연결")
        def u15():
            # 서버가 꺼지면 페이지 자체를 받을 수 없으므로: 페이지를 연 뒤 서버를 내리고 새 대화 → 세션 발급 실패
            if env.server is None:
                env.start_server()
            cp = ctx.new_page()
            cp.goto(env.base)
            cp.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            env.stop_server()
            cp.click("#newChatBtn")
            cp.wait_for_selector("#connBanner:not([hidden])", timeout=8000)
            shown = cp.is_visible("#connBanner")
            cp.screenshot(path=str(shots / "U-15_conn_banner.png"))
            env.start_server()
            cp.click("#connRetryBtn")
            cp.wait_for_selector("#connBanner[hidden]", state="attached", timeout=8000)
            hidden = cp.is_hidden("#connBanner")
            cp.close()
            check("U-15", "연결 불가 배너 → 다시 연결", shown and hidden)

        @guard("U-17", "새 대화 경쟁")
        def u17():
            send("[[slow]] 보안 규정 알려줘")
            page.wait_for_selector(".status-indicator")
            old = page.evaluate("sessionStorage.getItem('nh-rag-session-id')")
            page.click("#newChatBtn")
            time.sleep(4)
            new = page.evaluate("sessionStorage.getItem('nh-rag-session-id')")
            check("U-17", "응답 중 새 대화 → 섞이지 않음", page.locator(".welcome").count() == 1 and page.locator(".message-row").count() == 0
                  and new and new != old and not streaming())

        @guard("U-18", "입력 제한")
        def u18():
            page.fill("#messageInput", "가" * 2001)
            over = page.is_disabled("#sendBtn") and "넘으면 전송할 수 없습니다" in page.inner_text(".input-hint")
            page.fill("#messageInput", "")
            send("[[slow]] 연차는 며칠?")
            time.sleep(0.5)
            page.fill("#messageInput", "다음 질문")
            page.press("#messageInput", "Enter")
            hint = page.inner_text(".input-hint")
            page.click("#sendBtn")  # 중지
            wait_idle()
            page.fill("#messageInput", "")
            check("U-18", "2000자 차단 / 스트리밍 중 Enter 안내", over and "응답이 끝난 뒤" in hint, hint)

        @guard("U-19", "스크롤")
        def u19():
            send("[[long]] 긴 답변 주세요")
            page.wait_for_function("(() => { const c=document.getElementById('chatArea'); return c.scrollHeight > c.clientHeight + 400; })()", timeout=30000)
            page.evaluate("document.getElementById('chatArea').scrollTop = 0")
            time.sleep(1.0)
            still_top = page.evaluate("document.getElementById('chatArea').scrollTop") < 50
            btn_visible = page.is_visible("#scrollBottomBtn")
            page.screenshot(path=str(shots / "U-19_scroll.png"))
            wait_idle()
            page.click("#scrollBottomBtn")
            time.sleep(0.3)
            at_bottom = page.evaluate("(() => { const c=document.getElementById('chatArea'); return c.scrollHeight - c.scrollTop - c.clientHeight < 80; })()")
            check("U-19", "스크롤: 끌려가지 않음 + 최신으로", still_top and btn_visible and at_bottom)

        @guard("U-20", "XSS")
        def u20():
            send("[[xss]] 결과 보여줘")
            wait_idle()
            time.sleep(0.5)
            flag = page.evaluate("window.__xss")
            content = last_ai().locator(".message-content")
            html = content.inner_html()
            check("U-20", "XSS 차단", flag is None and "&lt;img" in html and content.locator("img, script").count() == 0, f"__xss={flag}")

        @guard("U-21", "관련 문서 없음")
        def u21():
            send("zxqv plmok 1937 ㅁㄴㅇㄹ")
            wait_idle()
            banner = last_ai().locator(".no-results-banner").count() == 1
            check("U-21", "관련 문서 없음 안내", banner and last_ai().locator(".sources").count() == 0)

        @guard("U-16", "세션 만료 안내")
        def u16():
            env.stop_server()
            env.start_server(NH_RAG_SESSION_TTL=4)
            sp = ctx.new_page()
            sp.goto(env.base)
            sp.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            sp.fill("#messageInput", "숙박비 한도가 얼마야?")
            sp.press("#messageInput", "Enter")
            sp.wait_for_function("!document.querySelector('#sendBtn').classList.contains('stop-mode')", timeout=60000)
            time.sleep(6)
            sp.fill("#messageInput", "그럼 식비는?")
            sp.press("#messageInput", "Enter")
            sp.wait_for_function("!document.querySelector('#sendBtn').classList.contains('stop-mode')", timeout=60000)
            ok = sp.locator(".session-banner").count() == 1
            sp.screenshot(path=str(shots / "U-16_session_expired.png"))
            sp.close()
            env.stop_server()
            env.start_server()
            check("U-16", "세션 만료 배너", ok)

        @guard("U-22", "라이트 테마 / 모바일")
        def u22():
            page.goto(env.base)
            page.wait_for_selector(".message-row, .welcome")
            page.click("#themeToggleBtn")
            send("외부 반출 승인자는 누구야?")
            wait_idle()
            page.screenshot(path=str(shots / "U-22_dark.png"))
            mp = browser.new_context(viewport={"width": 390, "height": 760}, is_mobile=True).new_page()
            mp.goto(env.base)
            mp.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
            input_box = mp.locator(".input-card").bounding_box()
            mp.screenshot(path=str(shots / "U-22_mobile.png"))
            visible = input_box and input_box["y"] + input_box["height"] <= 760
            mp.close()
            page.click("#themeToggleBtn")
            check("U-22", "다크 테마 / 모바일 입력창 노출", visible, "스크린샷: U-22_dark.png, U-22_mobile.png")

        @guard("U-24", "웰컴 문서 현황 + Esc 중지")
        def u24():
            page.click("#newChatBtn")
            page.wait_for_function("(document.querySelector('.welcome-status')?.innerText || '').length > 0", timeout=10000)
            status_text = page.locator(".welcome-status").inner_text()
            send("[[slow]] 연차 휴가는 며칠이야?")
            page.wait_for_function("(() => { const r=[...document.querySelectorAll('.message-row.ai')].pop(); return r && !r.querySelector('.status-indicator') && r.querySelector('.message-content').innerText.length > 5; })()", timeout=30000)
            page.keyboard.press("Escape")
            wait_idle()
            note = last_ai().locator(".message-note")
            check("U-24", "웰컴 문서 현황 + Esc 중지",
                  "검색 가능한 문서" in status_text and note.count() == 1 and not streaming(), status_text)

        @guard("U-23", "접근성 속성")
        def u23():
            attrs = page.evaluate("""(() => ({
                log: document.getElementById('chatArea').getAttribute('role'),
                alert: document.getElementById('connBanner').getAttribute('role'),
                send: document.getElementById('sendBtn').getAttribute('aria-label'),
                input: document.getElementById('messageInput').getAttribute('aria-label'),
            }))()""")
            check("U-23", "접근성 속성", attrs == {"log": "log", "alert": "alert", "send": "전송", "input": "질문 입력"}, json.dumps(attrs, ensure_ascii=False))

        for case in (u01, u02_04, u06, u08, u09, u07, u10, u11, u12, u13, u14, u15, u17, u18, u19, u20, u21, u16, u22, u24, u23):
            case()
        check("U-00", "전체 진행 중 페이지 JS 오류 없음", not js_errors, "; ".join(js_errors)[:200])
        browser.close()


# ── 보고서 ────────────────────────────────────────────────


def write_report(env: Env, elapsed: float) -> Path:
    passed = sum(1 for r in RESULTS if r[2])
    lines = [
        "# NH-RAG E2E 테스트 결과", "",
        f"- 실행: {time.strftime('%Y-%m-%d %H:%M:%S')} / 소요 {elapsed / 60:.1f}분",
        f"- 결과: **{passed}/{len(RESULTS)} 통과**",
        f"- 작업 디렉토리: `{env.work}` (스크린샷: `{env.shots}`)", "",
        "| ID | 케이스 | 결과 | 상세 |", "|---|---|---|---|",
    ]
    for cid, name, ok, detail in sorted(RESULTS, key=lambda r: (r[0][0], r[0])):
        lines.append(f"| {cid} | {name} | {'✅' if ok else '❌'} | {detail.replace('|', '/')} |")
    out = ROOT / "logs" / "e2e_report.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main():
    parser = argparse.ArgumentParser(description="NH-RAG E2E 테스트")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--real-llm", action="store_true", help=".env의 실제 LLM 사용 (장애 재현 케이스 제외)")
    parser.add_argument("--port", type=int, default=8098)
    parser.add_argument("--llm-port", type=int, default=8199)
    parser.add_argument("--only", default="BSU", help="실행할 그룹 (예: U)")
    parser.add_argument("--keep", action="store_true", help="작업 디렉토리 보존")
    args = parser.parse_args()

    env = Env(args)
    t0 = time.time()
    print(f"작업 디렉토리: {env.work}", flush=True)
    try:
        env.start_mock()
        if "B" in args.only:
            guard("B-00", "배치 그룹")(run_batch_cases)(env)
        elif "S" in args.only or "U" in args.only:
            make_documents(env.docs)
            env.batch()
        if "S" in args.only:
            guard("S-00", "API 그룹")(run_api_cases)(env)
        if "U" in args.only:
            guard("U-00", "화면 그룹")(run_ui_cases)(env, args.headless)
    finally:
        env.stop_server()
        env.stop_mock()
    report = write_report(env, time.time() - t0)
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 통과 → {report}")
    if not args.keep and not failed:
        shutil.rmtree(env.work / "data", ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
