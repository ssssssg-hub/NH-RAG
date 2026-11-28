/** 유틸리티 함수 */

import { marked } from "./lib/marked.esm.js";
import { icon } from "./icons.js";

/** textContent를 이용한 XSS-safe HTML 이스케이프 */
function escapeHtml(str) {
    const div = document.createElement("div");
    div.textContent = str ?? "";
    return div.innerHTML;
}

const SAFE_URL = /^(https?:|mailto:|\/|#|\.\/|\.\.\/)/i;

function safeHref(href) {
    const value = (href || "").trim();
    return SAFE_URL.test(value) ? value : null;
}

// marked 설정 (XSS 방지):
// - 원문 HTML 태그는 렌더링하지 않고 이스케이프해 텍스트로 표시 (문서/LLM 출력의 HTML 실행 차단)
// - 코드블록 내용은 이스케이프하고 복사 버튼을 붙임
// - javascript: 등 위험한 링크/이미지 주소는 텍스트로만 표시
const renderer = new marked.Renderer();
renderer.html = function ({ text }) {
    return escapeHtml(text);
};
renderer.code = function ({ text, lang }) {
    const langLabel = lang ? `<span class="code-lang">${escapeHtml(lang)}</span>` : "";
    return `<div class="code-block-wrapper">${langLabel}<button class="copy-code-btn" title="코드 복사" aria-label="코드 복사">${icon("copy")}</button><pre><code>${escapeHtml(text)}</code></pre></div>`;
};
renderer.link = function ({ href, title, tokens }) {
    const text = this.parser.parseInline(tokens);
    const url = safeHref(href);
    if (!url) return text;
    const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
    return `<a href="${escapeHtml(url)}"${titleAttr} target="_blank" rel="noopener noreferrer">${text}</a>`;
};
renderer.image = function ({ href, text }) {
    const url = safeHref(href);
    if (!url) return escapeHtml(text || "");
    return `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">🖼 ${escapeHtml(text || "이미지")}</a>`;
};
marked.setOptions({ renderer, breaks: true });

/** 마크다운 → HTML 변환 (marked 라이브러리 사용) */
export function renderMarkdown(text) {
    return marked.parse(text || "");
}

/** 코드블록 복사 버튼 이벤트를 바인딩한다. */
export function bindCopyButtons(container) {
    container.querySelectorAll(".copy-code-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
            const code = btn.parentElement.querySelector("code").textContent;
            copyToClipboard(code, btn);
        });
    });
}

/** [data-icon="이름"] 요소에 아이콘을 채운다 (정적 HTML용). */
export function hydrateIcons(root = document) {
    root.querySelectorAll("[data-icon]").forEach((el) => {
        el.innerHTML = icon(el.getAttribute("data-icon"));
        el.removeAttribute("data-icon");
        el.classList.add("icon-slot");
    });
}

/** 메시지 전체 복사 버튼을 만든다. */
export function createCopyButton(text) {
    const btn = createElement("button", { className: "action-btn copy-message-btn", title: "답변 복사" });
    btn.innerHTML = `${icon("copy")}<span>복사</span>`;
    btn.addEventListener("click", () => copyToClipboard(text, btn));
    return btn;
}

/**
 * 클립보드 복사. 내부망 HTTP 주소에서는 navigator.clipboard를 쓸 수 없으므로
 * 숨긴 textarea + execCommand("copy")로 폴백한다.
 * 버튼에 텍스트 라벨이 있으면 "복사됨"/"복사 실패"로, 아이콘만 있으면 아이콘으로 결과를 보여준다.
 */
async function copyToClipboard(text, btn) {
    const original = btn.innerHTML;
    let ok = false;
    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            ok = true;
        } catch {
            ok = false;
        }
    }
    if (!ok) ok = legacyCopy(text);
    const hasLabel = !!btn.querySelector("span");
    btn.innerHTML = icon(ok ? "check" : "alert") + (hasLabel ? `<span>${ok ? "복사됨" : "복사 실패"}</span>` : "");
    btn.setAttribute("aria-label", ok ? "복사됨" : "복사 실패");
    setTimeout(() => {
        btn.innerHTML = original;
        btn.removeAttribute("aria-label");
    }, 1500);
}

function legacyCopy(text) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-1000px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
        ok = document.execCommand("copy");
    } catch {
        ok = false;
    }
    ta.remove();
    return ok;
}

/** DOM 엘리먼트 생성 헬퍼. data-*, aria-*, role 속성은 setAttribute로, 나머지는 프로퍼티로 설정. */
export function createElement(tag, props = {}) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
        if (key === "className") el.className = value;
        else if (key.startsWith("data-") || key.startsWith("aria-") || key === "role") el.setAttribute(key, value);
        else el[key] = value;
    }
    return el;
}
