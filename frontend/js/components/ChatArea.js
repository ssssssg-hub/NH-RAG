/** ChatArea 컴포넌트 - 대화 목록 + 웰컴 화면.
 *
 * 한 턴의 구성: 질문(제목) → 답변 라벨 → 출처 카드 → 답변 본문(인용 칩) → 안내 → 액션(복사/피드백)
 *
 * SSE 이벤트 타입별 처리:
 * - session: 서버가 할당한 세션 ID 저장 (검색 완료 신호 → "답변 생성 중"으로 전환)
 * - no_results: 관련 문서 없음 안내
 * - sources: 참조 문서 출처 카드 (생성 전에 도착)
 * - token: 스트리밍 토큰을 실시간 렌더링
 * - error / done: 종료 신호
 *
 * 종료 상태(정상/오류/끊김/타임아웃/중지/네트워크/HTTP)마다 일관된 안내와 [다시 시도]를 제공한다.
 */

import { icon } from "../icons.js";
import { state } from "../state.js";
import { bindCopyButtons, createCopyButton, createElement, renderMarkdown } from "../utils.js";
import { fetchStatus, sendFeedback, startChat } from "./api.js";
import { openDocViewer } from "./DocViewer.js";
import { renderSources } from "./Sources.js";

const SUGGESTIONS = [
    { icon: "shield", title: "사내 규정", desc: "보안·인사 규정의 내용을 찾아봅니다", q: "사내 규정에 대해 알려줘" },
    { icon: "listChecks", title: "업무 프로세스", desc: "신청·승인 절차를 단계별로 정리합니다", q: "업무 프로세스를 설명해줘" },
    { icon: "search", title: "최근 문서", desc: "최근 업데이트된 문서를 확인합니다", q: "최근 업데이트된 문서가 있어?" },
];

const STATUS_MESSAGES = {
    searching: "문서 검색 중",
    generating: "답변 생성 중",
};
const SLOW_AFTER_SEC = 15;
const SPEC_ERROR_MESSAGE = "응답 생성에 실패했습니다. 다시 시도해주세요.";
const STICKY_THRESHOLD_PX = 80;
// 답변 속 인용 표기 → 인용 칩. 지원 형태:
// [문서 1], [문서 1: 파일명], (문서 1: 파일명), (참조: 문서 1), (출처: [문서 1]), [문서 1, 2], [문서 1, 문서 3]
const CITATION_RE = /[[(]\s*(?:(?:참조|출처|근거)\s*[:：]?\s*\[?\s*)?문서\s*(\d+(?:\s*[,，]\s*(?:문서\s*)?\d+)*)\s*(?:[:：][^\])\n]*)?\]?\s*[\])]/g;

let chatArea;
let scrollBtn;
let onSendCallback;
let onRetryCallback;
let currentHandle = null;
/** 하단 따라가기 여부. 사용자가 위로 스크롤하면 false가 되어 스트리밍 중에도 끌려 내려가지 않는다. */
let followBottom = true;

export function initChatArea({ onSend, onRetry }) {
    chatArea = document.getElementById("chatArea");
    scrollBtn = document.getElementById("scrollBottomBtn");
    onSendCallback = onSend;
    onRetryCallback = onRetry;
    chatArea.addEventListener("scroll", () => {
        followBottom = isNearBottom();
        updateScrollButton();
    }, { passive: true });
    scrollBtn?.addEventListener("click", () => scrollToBottom(true));
}

/** 내용이 바뀐 뒤 호출: 따라가기 상태면 하단으로, 아니면 '최신으로' 버튼만 갱신 */
function afterContentChange() {
    if (followBottom) scrollToBottom(true);
    else updateScrollButton();
}

export function showWelcome() {
    const welcome = createElement("div", { className: "welcome", "data-testid": "welcome-message" });
    const mark = createElement("div", { className: "welcome-mark" });
    mark.innerHTML = icon("logo");
    const title = createElement("h2", { textContent: "무엇을 찾고 계신가요?" });
    const desc = createElement("p", { textContent: "사내 문서를 근거로 답하고, 참고한 문서를 함께 보여드려요." });
    const grid = createElement("div", { className: "suggestions" });
    for (const s of SUGGESTIONS) {
        const chip = createElement("button", { className: "suggestion-chip", "data-q": s.q });
        chip.innerHTML = icon(s.icon);
        chip.append(
            createElement("span", { className: "suggestion-title", textContent: s.title }),
            createElement("span", { className: "suggestion-desc", textContent: s.desc }),
        );
        chip.addEventListener("click", () => onSendCallback(s.q));
        grid.appendChild(chip);
    }
    const info = createElement("div", { className: "welcome-status", role: "status" });
    welcome.append(mark, title, desc, info, grid);
    chatArea.replaceChildren(welcome);
    updateScrollButton();
    fillWelcomeStatus(info);
}

/** 웰컴 화면에 "검색 가능한 문서 N건 · 마지막 갱신" 안내를 채운다. 문서가 없거나 검색이 제한되면 경고로 표시. */
async function fillWelcomeStatus(info) {
    const st = await fetchStatus();
    if (!st || !info.isConnected || st.documents == null) return;
    const parts = [];
    if (st.documents === 0) {
        parts.push("아직 검색할 수 있는 문서가 없습니다. 관리자가 문서를 등록하면 답변에 활용됩니다.");
        info.classList.add("warn");
    } else {
        parts.push(`검색 가능한 문서 ${st.documents.toLocaleString()}건`);
        if (st.last_updated) parts.push(`마지막 갱신 ${formatDate(st.last_updated)}`);
    }
    if (st.notice) {
        parts.push(st.notice);
        info.classList.add("warn");
    }
    info.textContent = parts.join(" · ");
}

function formatDate(value) {
    const d = new Date(String(value).replace(" ", "T"));
    if (Number.isNaN(d.getTime())) return String(value);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}.${pad(d.getMonth() + 1)}.${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 스트리밍 중이면 취소한다. */
export function stopStreaming() {
    if (currentHandle) {
        currentHandle.abort("user");
        currentHandle = null;
    }
}

/**
 * 질문을 전송하고 응답을 스트리밍한다.
 * @param {string} text
 * @param {{retry?: boolean}} options retry면 질문 행을 다시 그리지 않는다
 */
export async function handleSend(text, { retry = false } = {}) {
    removeWelcome();
    if (!retry) appendMessage("user", text);

    const requestId = ++state.requestSeq;
    const isCurrent = () => requestId === state.requestSeq;
    const hadConversation = chatArea.querySelectorAll(".message-row.ai").length > 0;
    const sentSessionId = state.sessionId;

    const aiRow = appendMessage("ai", "");
    const bodyEl = aiRow.querySelector(".message-body");
    const contentEl = aiRow.querySelector(".message-content");
    const status = showStatusIndicator(contentEl);
    followBottom = true; // 새 질문을 보내면 항상 하단으로
    scrollToBottom(true);

    // 스트리밍 렌더링: requestAnimationFrame으로 프레임당 1회만 마크다운을 다시 그린다 (throttle)
    let rawText = "";
    let sources = [];
    let renderPending = false;
    let messageId = null;
    const render = () => {
        contentEl.innerHTML = renderMarkdown(rawText);
        linkCitations(contentEl, sources);
    };
    const scheduleRender = () => {
        if (renderPending) return;
        renderPending = true;
        requestAnimationFrame(() => {
            renderPending = false;
            if (!isCurrent() || !rawText) return;
            render();
            afterContentChange();
        });
    };

    const onEvent = (event, data) => {
        if (!isCurrent()) return;
        switch (event) {
            case "session": {
                let sid = null;
                let terms = [];
                try {
                    const parsed = JSON.parse(data);
                    sid = parsed.session_id;
                    terms = parsed.terms || [];
                } catch { /* ignore */ }
                if (terms.length) showTermNote(bodyEl, terms);
                if (sid) {
                    if (sentSessionId && sid !== sentSessionId && hadConversation) showSessionExpiredBanner(bodyEl);
                    state.sessionId = sid;
                }
                status.setPhase("generating");
                break;
            }
            case "no_results":
                showBanner(bodyEl, "no-results-banner", "alert",
                    "사내 문서에서 관련 내용을 찾지 못했습니다. 이 답변은 문서 근거 없이 작성되었으니 사내 규정·수치는 담당 부서에 확인해 주세요.");
                break;
            case "sources":
                try {
                    sources = JSON.parse(data);
                    if (sources.length) renderSources(bodyEl, sources);
                    afterContentChange();
                } catch { /* ignore */ }
                break;
            case "token":
                if (!rawText) status.remove();
                rawText += data;
                scheduleRender();
                break;
            case "done":
                try { messageId = data ? JSON.parse(data).message_id : null; } catch { messageId = null; }
                break;
        }
    };

    const handle = startChat(text, sentSessionId, onEvent, { retry });
    currentHandle = handle;
    let result;
    try {
        result = await handle.done;
    } finally {
        if (currentHandle === handle) currentHandle = null;
        status.remove();
    }
    if (!isCurrent()) return; // 새 대화로 전환됨

    if (rawText) {
        render();
        bindCopyButtons(contentEl);
    }
    // 종료 처리(안내/버튼 추가) 후 스크롤 상태 반영
    queueMicrotask(afterContentChange);

    // ── 종료 상태 판정 ──
    if (result.abortReason === "user") {
        if (rawText) {
            showBanner(bodyEl, "message-note", "pause", "응답을 중지했습니다. 여기까지의 답변만 표시됩니다.");
            addActions(bodyEl, rawText, null);
        } else {
            contentEl.textContent = "응답이 취소되었습니다.";
            aiRow.classList.add("message-cancelled");
        }
        return;
    }

    const failure = describeFailure(result, rawText);
    if (!failure) {
        addActions(bodyEl, rawText, messageId);
        return;
    }

    if (!rawText) {
        contentEl.textContent = SPEC_ERROR_MESSAGE;
        aiRow.classList.add("message-error");
    }
    showFailureNotice(bodyEl, failure, () => {
        aiRow.remove();
        onRetryCallback?.(text);
    });
    if (rawText) addActions(bodyEl, rawText, null);
}

/** 실패 사유와 재시도 가능 여부를 반환한다. 정상 완료면 null. */
function describeFailure(result, rawText) {
    if (result.networkError) {
        return { reason: "서버에 연결할 수 없습니다. 네트워크나 서버 상태를 확인해 주세요.", retry: true };
    }
    if (result.httpStatus === 400 || result.httpStatus === 422) {
        return { reason: result.detail || "질문은 2000자 이내로 입력해 주세요.", retry: false };
    }
    if (result.httpStatus) {
        return { reason: `서버 오류가 발생했습니다 (${result.httpStatus}).`, retry: true };
    }
    if (result.abortReason === "timeout") {
        return { reason: "서버 응답이 지연되어 요청을 중단했습니다.", retry: true };
    }
    if (result.errorMessage) {
        const reason = rawText
            ? "응답 생성 중 오류가 발생해 답변이 중단되었습니다."
            : (result.errorMessage === SPEC_ERROR_MESSAGE ? "LLM 서버에서 응답을 받지 못했습니다." : result.errorMessage);
        return { reason, retry: true };
    }
    if (!result.completed) {
        return {
            reason: rawText ? "서버와의 연결이 끊겨 답변이 완료되지 않았습니다." : "서버와의 연결이 끊겼습니다.",
            retry: true,
        };
    }
    if (!rawText) {
        return { reason: "LLM이 빈 응답을 반환했습니다.", retry: true };
    }
    return null;
}

/** 답변 본문의 [문서 n] 표기를 출처 칩으로 바꾼다 (코드 블록 제외). 누르면 해당 문서 원문이 열린다. */
function linkCitations(root, sources) {
    if (!sources?.length) return;
    const byIndex = new Map(sources.map((s, i) => [String(s.index || i + 1), s]));
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
        acceptNode: (node) => (node.parentElement.closest("pre, code, .cite") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    const targets = [];
    while (walker.nextNode()) {
        if (CITATION_RE.test(walker.currentNode.nodeValue)) targets.push(walker.currentNode);
        CITATION_RE.lastIndex = 0;
    }
    for (const node of targets) {
        const text = node.nodeValue;
        const frag = document.createDocumentFragment();
        let last = 0;
        for (const m of text.matchAll(CITATION_RE)) {
            const nums = [...new Set(m[1].match(/\d+/g))].filter((n) => byIndex.has(n));
            if (!nums.length) continue;
            // 칩 앞의 공백은 정리한다 ("내용입니다 [문서 1]" → "내용입니다¹" 형태로 붙여 보이게)
            frag.append(document.createTextNode(text.slice(last, m.index).replace(/\s+$/, "")));
            for (const n of nums) {
                const src = byIndex.get(n);
                const chip = createElement("button", {
                    className: "cite",
                    textContent: n,
                    title: `${src.file_name}${src.page ? ` (p.${src.page})` : ""}`,
                    "aria-label": `출처 ${n}: ${src.file_name} 원문 보기`,
                });
                if (src.doc_id) chip.addEventListener("click", () => openDocViewer({ ...src, index: Number(n) }, chip));
                frag.append(chip);
            }
            last = m.index + m[0].length;
            // "[문서 1: a.txt (p.3)]"처럼 파일명 안의 괄호로 매치가 일찍 끝나면 남은 "]"도 함께 정리
            if (m[0][0] === "[" && text[last] === "]") last += 1;
        }
        if (last === 0) continue;
        frag.append(document.createTextNode(text.slice(last)));
        node.replaceWith(frag);
    }
}

/** 메시지 행(row)을 생성하여 대화 영역에 추가한다. */
function appendMessage(role, text) {
    const isUser = role === "user";
    const row = createElement("div", { className: `message-row ${role}`, "data-testid": `${role}-message` });
    const inner = createElement("div", { className: "message-inner" });
    const body = createElement("div", { className: "message-body" });
    const roleName = createElement("div", { className: "message-role" });
    roleName.innerHTML = isUser ? "<span class=\"sr-only\">질문</span>" : `${icon("sparkles")}<span>답변</span>`;
    const content = createElement(isUser ? "h2" : "div", { className: "message-content" });
    if (isUser) content.textContent = text;

    body.append(roleName, content);
    inner.append(body);
    row.appendChild(inner);
    chatArea.appendChild(row);
    return row;
}

/** 진행 상태 표시 (점 애니메이션 + 단계 문구 + 경과 시간 + 지연 안내). */
function showStatusIndicator(contentEl) {
    const el = createElement("div", { className: "status-indicator", role: "status", "aria-live": "polite" });
    const dots = createElement("span", { className: "typing-indicator", "aria-hidden": "true" });
    dots.append(createElement("span"), createElement("span"), createElement("span"));
    const label = createElement("span", { className: "status-text", textContent: STATUS_MESSAGES.searching });
    const elapsed = createElement("span", { className: "status-elapsed" });
    const slow = createElement("div", {
        className: "status-slow",
        textContent: "평소보다 오래 걸리고 있습니다. 중지(■) 후 다시 시도할 수 있습니다.",
    });
    slow.hidden = true;
    el.append(dots, label, elapsed, slow);
    contentEl.replaceChildren(el);

    const started = Date.now();
    const timer = setInterval(() => {
        const sec = Math.floor((Date.now() - started) / 1000);
        elapsed.textContent = sec > 0 ? `${sec}초` : "";
        if (sec >= SLOW_AFTER_SEC) slow.hidden = false;
    }, 1000);

    return {
        setPhase(phase) {
            label.textContent = STATUS_MESSAGES[phase] || "";
        },
        remove() {
            clearInterval(timer);
            el.remove();
        },
    };
}

/** "함께 찾은 용어" 안내: 질문 속 사내 용어를 다른 이름(약어/별칭)으로도 검색했음을 보여준다. */
function showTermNote(bodyEl, terms) {
    bodyEl.querySelector(".term-note")?.remove();
    const note = createElement("div", { className: "term-note" });
    note.innerHTML = icon("search");
    const text = createElement("span");
    text.append("함께 찾은 용어 ");
    terms.forEach((t, i) => {
        if (i) text.append(" · ");
        text.append(createElement("strong", { textContent: t.term }), ` → ${t.aliases.join(", ")}`);
    });
    note.append(text);
    note.title = "사내에서 같은 대상을 부르는 다른 이름으로도 함께 찾았습니다";
    bodyEl.insertBefore(note, bodyEl.querySelector(".message-content"));
}

/** 본문 아래(액션 위)에 안내를 넣는다. */
function showBanner(bodyEl, className, iconName, text, role = "status") {
    const banner = createElement("div", { className: `banner ${className}`, role });
    banner.innerHTML = icon(iconName);
    const textEl = createElement("div", { className: "banner-text", textContent: text });
    banner.append(textEl);
    bodyEl.insertBefore(banner, bodyEl.querySelector(".message-actions"));
    return { banner, textEl };
}

function showSessionExpiredBanner(bodyEl) {
    const { textEl } = showBanner(bodyEl, "session-banner", "info",
        "이전 대화 세션이 만료되어(서버 재시작 또는 1시간 미사용) 이번 답변은 이전 대화 맥락 없이 생성됩니다. ");
    const btn = createElement("button", { className: "link-btn", textContent: "새 대화 시작" });
    btn.addEventListener("click", () => document.getElementById("newChatBtn")?.click());
    textEl.appendChild(btn);
}

function showFailureNotice(bodyEl, failure, onRetry) {
    const { banner } = showBanner(bodyEl, "failure-notice", "alert", failure.reason, "alert");
    if (failure.retry) {
        const btn = createElement("button", { className: "retry-btn" });
        btn.innerHTML = `${icon("retry")}<span>다시 시도</span>`;
        btn.addEventListener("click", () => {
            if (state.isStreaming) return;
            onRetry();
        });
        banner.append(btn);
    }
}

/** 답변 하단 액션: 복사 + 피드백(👍/👎). */
function addActions(bodyEl, text, messageId, currentFeedback = null) {
    bodyEl.querySelector(".message-actions")?.remove();
    const actions = createElement("div", { className: "message-actions" });
    actions.append(createCopyButton(text));
    if (messageId) actions.append(...createFeedbackButtons(actions, messageId, currentFeedback));
    bodyEl.appendChild(actions);
}

function createFeedbackButtons(actions, messageId, currentFeedback) {
    const up = createElement("button", { className: "action-btn feedback-btn", title: "도움이 됐어요", "aria-label": "도움이 됐어요", "aria-pressed": "false" });
    up.innerHTML = icon("thumbsUp");
    const down = createElement("button", { className: "action-btn feedback-btn", title: "부족해요", "aria-label": "부족해요", "aria-pressed": "false" });
    down.innerHTML = icon("thumbsDown");
    const mark = (rating) => {
        up.setAttribute("aria-pressed", String(rating === "up"));
        down.setAttribute("aria-pressed", String(rating === "down"));
        up.classList.toggle("active", rating === "up");
        down.classList.toggle("active", rating === "down");
    };
    if (currentFeedback) mark(currentFeedback);

    const submit = async (rating, comment = null) => {
        const ok = await sendFeedback(state.sessionId, messageId, rating, comment);
        if (ok) {
            mark(rating);
        } else {
            // 실패를 알린다 (세션 만료 후 이전 답변에 평가한 경우 등)
            const btn = rating === "up" ? up : down;
            btn.classList.add("failed");
            btn.title = "평가를 저장하지 못했습니다";
            setTimeout(() => {
                btn.classList.remove("failed");
                btn.title = rating === "up" ? "도움이 됐어요" : "부족해요";
            }, 2500);
        }
        return ok;
    };
    up.addEventListener("click", () => {
        actions.querySelector(".feedback-form")?.remove();
        submit("up");
    });
    down.addEventListener("click", async () => {
        if (!(await submit("down"))) return;
        if (actions.querySelector(".feedback-form")) return;
        const form = createElement("form", { className: "feedback-form" });
        const input = createElement("input", {
            type: "text", maxLength: 1000, placeholder: "무엇이 부족했나요? (선택)", "aria-label": "피드백 의견",
        });
        const send = createElement("button", { type: "submit", className: "action-btn", textContent: "보내기" });
        form.append(input, send);
        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            const ok = await submit("down", input.value.trim() || null);
            form.replaceChildren(createElement("span", { className: "feedback-thanks", textContent: ok ? "의견 감사합니다." : "전송 실패" }));
        });
        actions.appendChild(form);
        input.focus();
    });
    return [up, down];
}

function removeWelcome() {
    chatArea.querySelector(".welcome")?.remove();
}

function isNearBottom() {
    return chatArea.scrollHeight - chatArea.scrollTop - chatArea.clientHeight < STICKY_THRESHOLD_PX;
}

function scrollToBottom(force = false) {
    if (force || isNearBottom()) chatArea.scrollTop = chatArea.scrollHeight;
    updateScrollButton();
}

function updateScrollButton() {
    if (!scrollBtn) return;
    scrollBtn.hidden = isNearBottom();
}

/** 서버에서 받은 대화 이력을 화면에 복원한다 (새로고침 시). */
export function restoreHistory(messages) {
    if (!messages || messages.length === 0) return;
    removeWelcome();
    for (const msg of messages) {
        const role = msg.role === "assistant" ? "ai" : "user";
        const row = appendMessage(role, msg.content);
        if (role === "ai") {
            const bodyEl = row.querySelector(".message-body");
            const contentEl = row.querySelector(".message-content");
            contentEl.innerHTML = renderMarkdown(msg.content);
            linkCitations(contentEl, msg.sources || []);
            bindCopyButtons(contentEl);
            if (msg.sources?.length) renderSources(bodyEl, msg.sources);
            addActions(bodyEl, msg.content, msg.id, msg.feedback || null);
        }
    }
    scrollToBottom(true);
}
