/** MessageInput 컴포넌트 - 입력 영역.
 *
 * textarea 자동 높이 조절, Enter/Shift+Enter 키 처리,
 * 스트리밍 중 Stop 버튼 전환, 2000자 초과 전송 차단을 담당한다.
 */

import { icon } from "../icons.js";
import { state } from "../state.js";

const MAX_HEIGHT = 150;
const MAX_LENGTH = 2000;
const DEFAULT_HINT = "Enter로 전송 · Shift+Enter로 줄바꿈";

let inputEl;
let sendBtnEl;
let hintEl;
let onSendCallback;
let onStopCallback;
let isComposing = false;
let hintTimer = null;

const SEND_ICON = icon("send");
const STOP_ICON = icon("stop");

export function initMessageInput({ onSend, onStop }) {
    inputEl = document.getElementById("messageInput");
    sendBtnEl = document.getElementById("sendBtn");
    hintEl = document.querySelector(".input-hint");
    onSendCallback = onSend;
    onStopCallback = onStop;

    inputEl.addEventListener("input", updateState);
    inputEl.addEventListener("keydown", handleKeyDown);
    inputEl.addEventListener("compositionstart", () => { isComposing = true; });
    inputEl.addEventListener("compositionend", () => { isComposing = false; updateState(); });
    sendBtnEl.addEventListener("click", handleClick);
    updateState();
}

function isOverLimit() {
    return inputEl.value.length > MAX_LENGTH;
}

/** 입력값과 스트리밍 상태에 따라 전송/Stop 버튼 전환 + textarea 높이 자동 조절 */
export function updateState() {
    if (state.isStreaming) {
        sendBtnEl.disabled = false;
        sendBtnEl.innerHTML = STOP_ICON;
        sendBtnEl.title = "중지";
        sendBtnEl.setAttribute("aria-label", "응답 중지");
        sendBtnEl.classList.add("stop-mode");
    } else {
        sendBtnEl.innerHTML = SEND_ICON;
        sendBtnEl.title = "전송";
        sendBtnEl.setAttribute("aria-label", "전송");
        sendBtnEl.classList.remove("stop-mode");
        sendBtnEl.disabled = !inputEl.value.trim() || isOverLimit();
    }
    autoResize();
    updateCharCount();
}

export function reset() {
    inputEl.value = "";
    inputEl.style.height = "auto";
    sendBtnEl.disabled = true;
    updateCharCount();
}

export function focus() {
    inputEl.focus();
}

export function getValue() {
    return inputEl.value.trim();
}

function trySend() {
    const text = getValue();
    if (!text) return;
    if (isOverLimit()) {
        flashHint(`질문은 ${MAX_LENGTH.toLocaleString()}자 이내로 입력해 주세요.`, true);
        return;
    }
    onSendCallback(text);
}

/** Enter: 전송, Shift+Enter: 줄바꿈 */
function handleKeyDown(e) {
    if (e.key === "Enter" && !e.shiftKey) {
        if (isComposing || e.isComposing || e.keyCode === 229) return; // IME 조합 중
        e.preventDefault();
        if (state.isStreaming) {
            if (inputEl.value.trim()) flashHint("응답이 끝난 뒤 전송할 수 있습니다 (중지: ■ 버튼 또는 Esc)");
            return;
        }
        trySend();
    }
}

function handleClick() {
    if (state.isStreaming) onStopCallback();
    else trySend();
}

function autoResize() {
    inputEl.style.height = "auto";
    inputEl.style.height = Math.min(inputEl.scrollHeight, MAX_HEIGHT) + "px";
    inputEl.style.overflowY = inputEl.scrollHeight > MAX_HEIGHT ? "auto" : "hidden";
}

function updateCharCount() {
    if (!hintEl || hintTimer) return;
    const len = inputEl.value.length;
    if (len > MAX_LENGTH) {
        hintEl.textContent = `${len.toLocaleString()} / ${MAX_LENGTH.toLocaleString()}자 · ${MAX_LENGTH.toLocaleString()}자를 넘으면 전송할 수 없습니다`;
        hintEl.classList.add("char-warning");
    } else if (len > MAX_LENGTH * 0.9) {
        hintEl.textContent = `${len.toLocaleString()} / ${MAX_LENGTH.toLocaleString()}자`;
        hintEl.classList.add("char-warning");
    } else {
        hintEl.textContent = DEFAULT_HINT;
        hintEl.classList.remove("char-warning");
    }
}

function flashHint(text, warning = false) {
    if (!hintEl) return;
    clearTimeout(hintTimer);
    hintEl.textContent = text;
    hintEl.classList.toggle("char-warning", warning);
    hintEl.classList.add("hint-flash");
    hintTimer = setTimeout(() => {
        hintTimer = null;
        hintEl.classList.remove("hint-flash");
        updateCharCount();
    }, 2500);
}
