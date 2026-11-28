"""NH-RAG 화면 시나리오 스모크 테스트 (Playwright + 설치된 Chrome, 개발 PC 전용).

정상 흐름은 실행 중인 서버와 실제 LLM으로, 장애 상황(네트워크 실패/500/끊김/무응답/오류/세션 만료)은
요청을 가로채 재현한다. 문서가 1건 이상 임베딩된 서버가 필요하다.

사용법:
  pip install -r requirements-dev.txt
  python -m backend.app                                   # 다른 터미널
  python scripts/ui_smoke_test.py http://localhost:8080 ./ui_shots
"""
import asyncio
import json
import os
import sys

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
SHOTS = sys.argv[2] if len(sys.argv) > 2 else "ui_shots"
os.makedirs(SHOTS, exist_ok=True)
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""), flush=True)


def sse(*events):
    body = ""
    for ev, data in events:
        body += f"event: {ev}\r\n" + "".join(f"data: {line}\r\n" for line in data.split("\n")) + "\r\n"
    return body


async def new_page(browser, timeouts=None):
    ctx = await browser.new_context(viewport={"width": 1100, "height": 800})
    if timeouts:
        await ctx.add_init_script(f"window.__NH_RAG_TIMEOUTS__ = {json.dumps(timeouts)};")
    page = await ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await page.goto(BASE)
    await page.wait_for_function("sessionStorage.getItem('nh-rag-session-id')")
    return ctx, page, errors


async def send(page, text):
    await page.fill("#messageInput", text)
    await page.press("#messageInput", "Enter")


async def wait_idle(page, timeout=90000):
    await page.wait_for_function("!document.querySelector('#sendBtn').classList.contains('stop-mode')", timeout=timeout)


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome", headless=True)

        # 1. 정상 흐름: 상태 표시 → 출처 → 답변 → 복사/피드백
        ctx, page, errors = await new_page(browser)
        check("로드 시 연결 배너 숨김", await page.is_hidden("#connBanner"))
        await send(page, "외부 반출 승인자는 누구야?")
        await page.wait_for_selector(".status-indicator", timeout=5000)
        status_text = await page.inner_text(".status-indicator")
        check("진행 상태 표시(검색 중/생성 중)", "검색 중" in status_text or "생성 중" in status_text, status_text.strip()[:30])
        await wait_idle(page)
        ai = page.locator(".message-row.ai").last
        content = await ai.locator(".message-content").inner_text()
        check("답변 렌더링", len(content) > 5, content[:60].replace("\n", " "))
        src_count = await ai.locator(".source-item").count()
        check("출처 렌더링 [n] 번호", src_count > 0 and (await ai.locator(".source-index").first.inner_text()) == "1")
        has_actions = await ai.locator(".message-actions .copy-message-btn").count() == 1
        has_feedback = await ai.locator(".feedback-btn").count() == 2
        has_failure = await ai.locator(".failure-notice").count() > 0
        check("완료 후 복사 버튼", has_actions or has_failure)
        if has_feedback:
            await ai.locator(".feedback-btn").nth(1).click()
            await page.wait_for_selector(".feedback-form input")
            await page.fill(".feedback-form input", "자동 테스트 의견")
            await page.click(".feedback-form button")
            await page.wait_for_selector(".feedback-thanks")
            check("👎 피드백 + 의견 전송", "감사" in await page.inner_text(".feedback-thanks"))
        else:
            check("피드백 버튼 (LLM 정상 응답 시)", has_failure, "LLM 실패로 피드백 대상 없음")
        await page.screenshot(path=f"{SHOTS}/1_answer.png", full_page=False)

        # 2. 원문 보기 모달
        await ai.locator(".sources-toggle").click()
        await ai.locator("button.source-name").first.click()
        await page.wait_for_selector(".doc-viewer .doc-text", timeout=10000)
        mark = await page.locator(".doc-viewer mark").count()
        check("원문 보기 모달 + 발췌 강조", mark == 1)
        await page.screenshot(path=f"{SHOTS}/2_docviewer.png")
        await page.keyboard.press("Escape")
        check("Esc로 모달 닫기", await page.locator(".doc-viewer").count() == 0)

        # 3. 새로고침 복원
        rows_before = await page.locator(".message-row").count()
        await page.reload()
        await page.wait_for_selector(".message-row", timeout=10000)
        rows_after = await page.locator(".message-row").count()
        check("새로고침 시 대화 복원", rows_before == rows_after, f"{rows_before}→{rows_after}")
        fb_restored = await page.locator(".feedback-btn.active").count()
        check("새로고침 후 피드백 상태 복원", fb_restored == 1 or not has_feedback)

        # 4. 2000자 초과 차단
        await page.fill("#messageInput", "가" * 2001)
        check("2000자 초과 시 전송 버튼 비활성", await page.is_disabled("#sendBtn"))
        hint = await page.inner_text(".input-hint")
        check("2000자 초과 안내", "넘으면 전송할 수 없습니다" in hint, hint)
        await page.fill("#messageInput", "")

        # 5. XSS 방지
        html = await page.evaluate("""async () => {
            const m = await import('/js/utils.js');
            return m.renderMarkdown('<img src=x onerror=alert(1)> [a](javascript:alert(1))\\n```html\\n<script>x</script>\\n```');
        }""")
        check("마크다운 XSS 차단", "<img" not in html and "javascript:" not in html and "&lt;script&gt;" in html, html[:120])
        check("페이지 JS 오류 없음", not errors, "; ".join(errors))
        await ctx.close()

        # 6. 네트워크 실패 → 안내 + 다시 시도
        ctx, page, errors = await new_page(browser)
        await page.route("**/api/chat", lambda route: route.abort("connectionrefused"))
        await send(page, "네트워크 실패 테스트")
        await wait_idle(page)
        notice = await page.inner_text(".failure-notice")
        body = await page.locator(".message-row.ai .message-content").last.inner_text()
        check("네트워크 실패: 스펙 문구 + 사유", "응답 생성에 실패했습니다" in body and "연결할 수 없습니다" in notice, notice)
        check("다시 시도 버튼", await page.locator(".retry-btn").count() >= 1)
        await page.unroute("**/api/chat")
        await page.route("**/api/chat", lambda route: route.fulfill(
            status=200, headers={"content-type": "text/event-stream"},
            body=sse(("session", json.dumps({"session_id": "x"})), ("token", "재시도 성공"), ("done", ""))))
        await page.click(".failure-notice .retry-btn")
        await wait_idle(page)
        ai_rows = await page.locator(".message-row.ai").count()
        user_rows = await page.locator(".message-row.user").count()
        last = await page.locator(".message-row.ai .message-content").last.inner_text()
        check("다시 시도: 실패 행 교체, 질문 중복 없음", ai_rows == 1 and user_rows == 1 and "재시도 성공" in last, f"ai={ai_rows} user={user_rows}")
        await ctx.close()

        # 7. HTTP 500
        ctx, page, _ = await new_page(browser)
        await page.route("**/api/chat", lambda route: route.fulfill(status=500, body="err"))
        await send(page, "500 테스트")
        await wait_idle(page)
        check("HTTP 500 안내", "서버 오류" in await page.inner_text(".failure-notice"))
        await ctx.close()

        # 8. 부분 토큰 후 연결 끊김 (done 없음)
        ctx, page, _ = await new_page(browser)
        await page.route("**/api/chat", lambda route: route.fulfill(
            status=200, headers={"content-type": "text/event-stream"},
            body=sse(("session", json.dumps({"session_id": "x"})), ("token", "부분 답변입니다"))))
        await send(page, "끊김 테스트")
        await wait_idle(page)
        notice = await page.inner_text(".failure-notice")
        body = await page.locator(".message-row.ai .message-content").last.inner_text()
        check("끊김: 부분 답변 유지 + 안내", "부분 답변" in body and "연결이 끊겨" in notice, notice)
        await ctx.close()

        # 9. 부분 토큰 후 error 이벤트 → 에러 문구가 덮이지 않음
        ctx, page, _ = await new_page(browser)
        await page.route("**/api/chat", lambda route: route.fulfill(
            status=200, headers={"content-type": "text/event-stream"},
            body=sse(("session", json.dumps({"session_id": "x"})), ("token", "중간까지"),
                     ("error", "응답 생성에 실패했습니다. 다시 시도해주세요."), ("done", ""))))
        await send(page, "중간 오류 테스트")
        await wait_idle(page)
        notice = await page.inner_text(".failure-notice")
        check("부분 응답 후 오류: 안내 유지", "중단되었습니다" in notice, notice)
        await ctx.close()

        # 10. 무응답 → watchdog
        ctx, page, _ = await new_page(browser, timeouts={"first": 3000, "idle": 3000})

        async def hang(route):
            await asyncio.sleep(10)
            try:
                await route.abort()
            except Exception:
                pass
        await page.route("**/api/chat", hang)
        await send(page, "무응답 테스트")
        await page.wait_for_selector(".failure-notice", timeout=8000)
        check("무응답 감시(watchdog) 중단 안내", "지연되어" in await page.inner_text(".failure-notice"))
        await ctx.close()

        # 11. 세션 만료 배너
        ctx, page, _ = await new_page(browser)
        await page.route("**/api/chat", lambda route: route.fulfill(
            status=200, headers={"content-type": "text/event-stream"},
            body=sse(("session", json.dumps({"session_id": "different-session"})), ("token", "답"), ("done", ""))))
        await send(page, "첫 질문")
        await wait_idle(page)
        await page.evaluate("sessionStorage.setItem('nh-rag-session-id', 'old-session')")
        await page.evaluate("(async()=>{const {state}=await import('/js/state.js'); state.sessionId='old-session';})()")
        await send(page, "두번째 질문")
        await wait_idle(page)
        check("세션 만료 배너", await page.locator(".session-banner").count() == 1)
        await ctx.close()

        # 12. 스트리밍 중 새 대화 → 이전 응답이 새 대화에 섞이지 않음
        ctx, page, _ = await new_page(browser)

        async def slow(route):
            await asyncio.sleep(2)
            try:
                await route.fulfill(status=200, headers={"content-type": "text/event-stream"},
                                    body=sse(("session", json.dumps({"session_id": "stale-session"})), ("token", "늦은 답"), ("done", "")))
            except Exception:
                pass
        await page.route("**/api/chat", slow)
        await send(page, "느린 질문")
        await page.wait_for_selector(".status-indicator")
        await page.click("#newChatBtn")
        await asyncio.sleep(3)
        sid = await page.evaluate("sessionStorage.getItem('nh-rag-session-id')")
        welcome = await page.locator(".welcome").count()
        check("새 대화: 이전 세션 ID가 덮어쓰지 않음", sid != "stale-session" and welcome == 1, f"sid={sid}")
        await ctx.close()

        # 13. 스크롤: 위로 올리면 끌려 내려가지 않고 '최신으로' 버튼
        ctx, page, _ = await new_page(browser)
        long_tokens = [("token", f"줄 {i}\n\n") for i in range(120)]
        await page.route("**/api/chat", lambda route: route.fulfill(
            status=200, headers={"content-type": "text/event-stream"},
            body=sse(("session", json.dumps({"session_id": "x"})), *long_tokens, ("done", ""))))
        await send(page, "긴 답변")
        await wait_idle(page)
        await asyncio.sleep(0.3)
        at_bottom = await page.evaluate("(()=>{const c=document.getElementById('chatArea');return c.scrollHeight-c.scrollTop-c.clientHeight<80})()")
        check("답변 완료 시 하단 따라감", at_bottom)
        await page.evaluate("document.getElementById('chatArea').scrollTop = 0")
        await asyncio.sleep(0.3)
        check("위로 스크롤 시 '최신으로' 버튼", await page.is_visible("#scrollBottomBtn"))
        await page.click("#scrollBottomBtn")
        await asyncio.sleep(0.3)
        check("'최신으로' 클릭 시 하단 이동", await page.is_hidden("#scrollBottomBtn"))
        await ctx.close()

        # 14. 서버 연결 불가 상태로 접속
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.route("**/api/chat/new", lambda route: route.abort("connectionrefused"))
        await page.goto(BASE)
        await page.wait_for_selector("#connBanner:not([hidden])", timeout=5000)
        check("서버 연결 불가 배너", await page.is_visible("#connBanner"))
        await page.screenshot(path=f"{SHOTS}/14_conn_banner.png")
        await ctx.close()

        await browser.close()

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


sys.exit(asyncio.run(main()))
