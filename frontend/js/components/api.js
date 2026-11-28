/** API 통신 + SSE 스트림 처리 모듈.
 *
 * 백엔드의 SSE(Server-Sent Events) 응답을 ReadableStream으로 읽어
 * event/data 쌍을 파싱한 뒤 콜백으로 전달한다.
 *
 * 무응답 감시(watchdog): 첫 이벤트를 FIRST_EVENT_TIMEOUT_MS, 이후 이벤트 간격을
 * IDLE_TIMEOUT_MS 동안 받지 못하면 요청을 중단한다. (서버의 ": ping" 주석은 이벤트로 치지 않음)
 * 백엔드 타임아웃(보조 LLM 15초, 스트림 60초)보다 길게 잡아 서버가 보내는 오류 안내를 우선한다.
 */

const API = {
    CHAT: "/api/chat",
    NEW_SESSION: "/api/chat/new",
    HISTORY: "/api/chat/history",
    FEEDBACK: "/api/feedback",
    DOCUMENT: "/api/documents/text",
    STATUS: "/api/status",
};

/** 검색 데이터 상태 {documents, last_updated, notice}. 실패하면 null. */
export async function fetchStatus() {
    try {
        const res = await fetch(API.STATUS);
        return res.ok ? await res.json() : null;
    } catch {
        return null;
    }
}

// window.__NH_RAG_TIMEOUTS__ = {first, idle} 로 덮어쓸 수 있다 (UI 자동 테스트용)
const _timeouts = globalThis.__NH_RAG_TIMEOUTS__ || {};
export const FIRST_EVENT_TIMEOUT_MS = _timeouts.first ?? 90_000;
// 서버 스트림 타임아웃(NH_RAG_LLM_STREAM_TIMEOUT 60초) × (1 + 재시도 1회)보다 길어야 서버의 지연 안내가 먼저 도착한다
export const IDLE_TIMEOUT_MS = _timeouts.idle ?? 130_000;

/** 새 세션을 발급받는다. 실패하면 null (서버 연결 불가). */
export async function createSession() {
    try {
        const res = await fetch(API.NEW_SESSION, { method: "POST" });
        if (!res.ok) return null;
        return (await res.json()).session_id;
    } catch {
        return null;
    }
}

/**
 * 세션 이력을 조회한다.
 * @returns {{ok: boolean, notFound?: boolean, data?: object}}
 */
export async function fetchHistory(sessionId) {
    if (!sessionId) return { ok: false, notFound: true };
    try {
        const res = await fetch(`${API.HISTORY}?session_id=${encodeURIComponent(sessionId)}`);
        if (res.status === 404) return { ok: false, notFound: true };
        if (!res.ok) return { ok: false };
        return { ok: true, data: await res.json() };
    } catch {
        return { ok: false };
    }
}

export async function sendFeedback(sessionId, messageId, rating, comment = null) {
    try {
        const res = await fetch(API.FEEDBACK, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_id: sessionId, message_id: messageId, rating, comment }),
        });
        return res.ok;
    } catch {
        return false;
    }
}

export async function fetchDocumentText(docId) {
    const res = await fetch(`${API.DOCUMENT}?doc_id=${encodeURIComponent(docId)}`);
    if (!res.ok) {
        let detail = "";
        try {
            detail = (await res.json()).detail || "";
        } catch {
            /* ignore */
        }
        throw new Error(detail || `문서를 불러오지 못했습니다 (${res.status})`);
    }
    return res.json();
}

/**
 * 채팅 요청을 시작한다.
 *
 * @param {string} message
 * @param {string|null} sessionId
 * @param {(event: string, data: string) => void} onEvent
 * @param {{retry?: boolean}} [options] retry: [다시 시도] 요청 (서버가 직전 실패 턴을 지우고 다시 답함)
 * @returns {{ abort: (reason?: string) => void, done: Promise<ChatResult> }}
 *
 * ChatResult: {
 *   text: string,            // 누적 토큰
 *   completed: boolean,      // done 이벤트 수신 여부
 *   errorMessage: string|null, // error 이벤트 메시지
 *   abortReason: "user"|"timeout"|null,
 *   networkError: boolean,   // 서버 연결 불가
 *   httpStatus: number|null, // 비정상 HTTP 상태
 *   detail: string,          // HTTP 오류 상세
 * }
 */
export function startChat(message, sessionId, onEvent, { retry = false } = {}) {
    const controller = new AbortController();
    let abortReason = null;
    let timer = null;

    const abort = (reason = "user") => {
        if (!abortReason) abortReason = reason;
        controller.abort();
    };
    const arm = (ms) => {
        clearTimeout(timer);
        timer = setTimeout(() => abort("timeout"), ms);
    };

    const result = {
        text: "", completed: false, errorMessage: null, abortReason: null,
        networkError: false, httpStatus: null, detail: "",
    };

    const done = (async () => {
        arm(FIRST_EVENT_TIMEOUT_MS);
        try {
            const res = await fetch(API.CHAT, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                // retry: 서버가 직전의 같은 질문(+ 끊긴 답변)을 지우고 다시 답한다 (이력 중복 방지)
                body: JSON.stringify({ message, session_id: sessionId, retry }),
                signal: controller.signal,
            });
            if (!res.ok) {
                result.httpStatus = res.status;
                try {
                    result.detail = (await res.json()).detail || "";
                } catch {
                    /* ignore */
                }
                return result;
            }
            await readSSE(res, (event, data) => {
                arm(IDLE_TIMEOUT_MS);
                if (event === "token") result.text += data;
                else if (event === "error") result.errorMessage = data || "응답 생성에 실패했습니다. 다시 시도해주세요.";
                else if (event === "done") result.completed = true;
                onEvent(event, data);
            });
        } catch (e) {
            if (!abortReason) {
                // 응답 시작 전 실패는 네트워크 오류, 스트리밍 중 실패는 연결 끊김(completed=false)으로 판정
                if (!result.text && result.httpStatus === null) result.networkError = true;
            }
        } finally {
            clearTimeout(timer);
            result.abortReason = abortReason;
        }
        return result;
    })();

    return { abort, done };
}

/**
 * SSE 스트림을 청크 단위로 읽어 이벤트를 파싱한다.
 *
 * SSE 프로토콜: "event: <type>\ndata: <payload>\n\n" 형식.
 * 네트워크 청크 경계가 줄 중간에 올 수 있으므로 buffer로 불완전한 줄을 보관한다.
 * ":"로 시작하는 줄(ping 주석)은 무시한다.
 */
async function readSSE(response, onEvent) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let eventType = "";
    let dataLines = [];

    const dispatch = () => {
        if (eventType || dataLines.length) {
            onEvent(eventType || "message", dataLines.join("\n"));
        }
        eventType = "";
        dataLines = [];
    };

    while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";

        for (const line of lines) {
            const trimmed = line.replace(/\r$/, "");
            if (trimmed.startsWith(":")) continue;
            if (trimmed.startsWith("event:")) {
                eventType = trimmed.slice(6).trim();
            } else if (trimmed.startsWith("data:")) {
                // SSE 스펙: "data:" 뒤 첫 공백은 선택적 구분자이므로 제거
                const val = trimmed.slice(5);
                dataLines.push(val.startsWith(" ") ? val.slice(1) : val);
            } else if (trimmed === "") {
                // 빈 줄 = 이벤트 디스패치 (SSE 스펙)
                dispatch();
            }
        }
    }
    dispatch();
}
