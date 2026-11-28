/** DocViewer 컴포넌트 - 출처 원문 보기 패널 (오른쪽에서 열림, 모바일은 전체 화면).
 *
 * 문서 텍스트는 textContent로만 렌더링한다(XSS 방지).
 * 발췌 위치를 <mark>로 강조하고 그 위치로 스크롤한다. Esc/배경 클릭/닫기 버튼으로 닫는다.
 */

import { icon } from "../icons.js";
import { createElement } from "../utils.js";
import { fetchDocumentText } from "./api.js";

let current = null;

export async function openDocViewer(source, opener) {
    closeDocViewer();

    const overlay = createElement("div", { className: "doc-viewer-overlay" });
    const dialog = createElement("div", {
        className: "doc-viewer",
        role: "dialog",
        "aria-modal": "true",
        "aria-label": `원문 보기: ${source.file_name}`,
    });
    const header = createElement("div", { className: "doc-viewer-header" });
    header.insertAdjacentHTML("afterbegin", icon("file"));
    const titles = createElement("div", { className: "doc-viewer-titles" });
    titles.append(
        createElement("div", { className: "doc-viewer-title", textContent: source.file_name, title: source.file_name }),
        createElement("div", {
            className: "doc-viewer-sub",
            // 하위 폴더에 있는 문서만 경로를 보여준다 (파일명과 같으면 생략)
            textContent: [source.index ? `출처 ${source.index}` : "", source.page ? `p.${source.page}` : "",
                source.doc_id && source.doc_id !== source.file_name ? source.doc_id : ""]
                .filter(Boolean).join(" · "),
        }),
    );
    const closeBtn = createElement("button", { className: "icon-btn doc-viewer-close", title: "닫기 (Esc)", "aria-label": "닫기" });
    closeBtn.innerHTML = icon("x");
    const body = createElement("div", { className: "doc-viewer-body", tabIndex: 0 });
    body.textContent = "불러오는 중...";
    header.append(titles, closeBtn);
    dialog.append(header, body);
    overlay.appendChild(dialog);
    document.body.appendChild(overlay);

    const onKey = (e) => {
        if (e.key === "Escape") closeDocViewer();
        if (e.key === "Tab") {
            // 포커스를 패널 안에 가둔다
            const focusables = [closeBtn, body];
            const idx = focusables.indexOf(document.activeElement);
            e.preventDefault();
            focusables[(idx + (e.shiftKey ? -1 : 1) + focusables.length) % focusables.length].focus();
        }
    };
    overlay.addEventListener("click", (e) => { if (e.target === overlay) closeDocViewer(); });
    closeBtn.addEventListener("click", closeDocViewer);
    document.addEventListener("keydown", onKey);
    current = { overlay, onKey, opener };
    closeBtn.focus();

    try {
        const data = await fetchDocumentText(source.doc_id);
        if (!current || current.overlay !== overlay) return;
        renderText(body, data.text, source.excerpt);
        if (data.truncated) {
            body.appendChild(createElement("div", { className: "doc-viewer-note", textContent: "※ 문서가 길어 일부만 표시합니다." }));
        }
    } catch (e) {
        body.textContent = e.message;
    }
}

function renderText(body, text, excerpt) {
    body.textContent = "";
    const pre = createElement("pre", { className: "doc-text" });
    const { idx, len } = locateExcerpt(text, (excerpt || "").trim());
    if (idx === -1) {
        pre.textContent = text;
        body.appendChild(pre);
        return;
    }
    const mark = createElement("mark", { textContent: text.slice(idx, idx + len) });
    pre.append(
        document.createTextNode(text.slice(0, idx)),
        mark,
        document.createTextNode(text.slice(idx + mark.textContent.length)),
    );
    body.appendChild(pre);
    mark.scrollIntoView({ block: "center" });
}

/**
 * 원문에서 발췌 위치를 찾는다. 앞부분 그대로 일치 → 실패하면 공백 차이(줄바꿈, 연속 공백)를 무시하고 찾는다.
 * PDF/HWP처럼 추출 시 줄바꿈이 달라지는 문서도 강조되도록 하기 위함.
 */
function locateExcerpt(text, excerpt) {
    if (!excerpt) return { idx: -1, len: 0 };
    const direct = text.indexOf(excerpt.slice(0, 80));
    if (direct !== -1) return { idx: direct, len: excerpt.length };

    const words = excerpt.split(/\s+/).filter(Boolean).slice(0, 12);
    if (words.length < 2) return { idx: -1, len: 0 };
    const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const m = new RegExp(words.map(escapeRe).join("\\s+")).exec(text);
    if (!m) return { idx: -1, len: 0 };
    // 발췌 전체 길이만큼(공백 차이 감안) 강조
    const extra = excerpt.length - words.join(" ").length;
    return { idx: m.index, len: Math.max(m[0].length, m[0].length + extra) };
}

function closeDocViewer() {
    if (!current) return;
    document.removeEventListener("keydown", current.onKey);
    current.overlay.remove();
    current.opener?.focus?.();
    current = null;
}
