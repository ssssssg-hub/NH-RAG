/** 전역 상태 관리.
 *
 * 세션 ID는 sessionStorage에 보관한다:
 * - 같은 탭에서 새로고침하면 대화를 복원한다.
 * - 탭/브라우저를 닫으면 사라져 새 대화로 시작한다 (US-05, BR-F03).
 */

const SESSION_KEY = "nh-rag-session-id";

function readSession() {
    try {
        return sessionStorage.getItem(SESSION_KEY);
    } catch {
        return null;
    }
}

export const state = {
    _sessionId: readSession(),
    isStreaming: false,
    /** 요청 순번. 새 요청/새 대화마다 증가하며, 지난 요청의 이벤트는 무시한다. */
    requestSeq: 0,

    get sessionId() {
        return this._sessionId;
    },
    set sessionId(value) {
        this._sessionId = value || null;
        try {
            if (value) sessionStorage.setItem(SESSION_KEY, value);
            else sessionStorage.removeItem(SESSION_KEY);
        } catch {
            /* 저장소 사용 불가 시 메모리에만 유지 */
        }
    },
};
