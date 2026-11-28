/** NH-RAG 앱 진입점.
 *
 * 각 컴포넌트를 초기화하고 콜백으로 연결하는 조합(composition) 레이어.
 * - 로드 시: 같은 탭의 세션이 있으면 대화를 복원하고, 없으면 새 세션을 발급(서버 연결 확인 겸용)
 * - 새 대화: 진행 중인 스트림을 먼저 중단한 뒤 새 세션 발급 (지난 요청 이벤트는 무시)
 */

import { state } from "./state.js";
import { initHeader } from "./components/Header.js";
import { handleSend, initChatArea, restoreHistory, showWelcome, stopStreaming } from "./components/ChatArea.js";
import { focus, initMessageInput, reset, updateState } from "./components/MessageInput.js";
import { createSession, fetchHistory } from "./components/api.js";
import { hydrateIcons } from "./utils.js";

const connBanner = document.getElementById("connBanner");

async function run(text, { retry = false } = {}) {
    if (state.isStreaming) return;
    if (!retry) reset();
    state.isStreaming = true;
    updateState();
    try {
        await handleSend(text, { retry });
        hideConnectionError();
    } finally {
        state.isStreaming = false;
        updateState();
        focus();
    }
}

function onStop() {
    stopStreaming();
    updateState();
    focus();
}

async function onNewChat() {
    stopStreaming();
    state.requestSeq++; // 진행 중이던 요청의 늦은 이벤트(session 등)를 무시
    state.isStreaming = false;
    state.sessionId = null;
    showWelcome();
    reset();
    updateState();
    focus();
    const sid = await createSession();
    if (sid) {
        state.sessionId = sid;
        hideConnectionError();
    } else {
        showConnectionError();
    }
}

/** 세션 확보: 같은 탭 세션이면 이력 복원, 아니면 새 세션 발급. 서버 연결 확인을 겸한다. */
async function ensureSession() {
    if (state.sessionId) {
        const res = await fetchHistory(state.sessionId);
        if (res.ok) {
            hideConnectionError();
            // 연결 재확인(다시 연결/네트워크 복구)일 때 이미 그려진 대화를 중복으로 그리지 않는다
            if (!document.querySelector("#chatArea .message-row")) restoreHistory(res.data.messages);
            return;
        }
        if (!res.notFound) {
            showConnectionError();
            return;
        }
        state.sessionId = null; // 만료된 세션
    }
    const sid = await createSession();
    if (sid) {
        state.sessionId = sid;
        hideConnectionError();
    } else {
        showConnectionError();
    }
}

function showConnectionError() {
    if (connBanner) connBanner.hidden = false;
}

function hideConnectionError() {
    if (connBanner) connBanner.hidden = true;
}

// 답변 생성 중 새로고침/창 닫기 시 확인 (나가면 답변 생성이 중단됨)
window.addEventListener("beforeunload", (e) => {
    if (!state.isStreaming) return;
    e.preventDefault();
    e.returnValue = "";
});

// Esc: 답변 생성 중이면 중지 (원문 보기 패널이 열려 있으면 패널 닫기가 우선)
document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !state.isStreaming || e.isComposing) return;
    if (document.querySelector(".doc-viewer-overlay")) return;
    e.preventDefault();
    onStop();
});

// 네트워크 단절/복구를 즉시 알린다 (복구 시 세션을 다시 확인)
window.addEventListener("offline", showConnectionError);
window.addEventListener("online", ensureSession);

hydrateIcons();
initHeader({ onNewChat });
initChatArea({ onSend: (text) => run(text), onRetry: (text) => run(text, { retry: true }) });
initMessageInput({ onSend: (text) => run(text), onStop });
document.getElementById("connRetryBtn")?.addEventListener("click", ensureSession);
showWelcome();
ensureSession();
