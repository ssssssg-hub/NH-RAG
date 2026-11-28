/** Sources 컴포넌트 - 답변 위에 출처 카드로 표시.
 *
 * 카드의 번호는 답변 속 [문서 n] 인용 칩과 대응된다.
 * 카드를 누르면 원문 보기 패널이 열리고 발췌 위치가 강조된다.
 * "발췌 펼치기"로 각 출처의 발췌 전체를 볼 수 있다.
 */

import { icon } from "../icons.js";
import { createElement } from "../utils.js";
import { openDocViewer } from "./DocViewer.js";

/** 카드 표시용 발췌: 마크다운 기호(#, *, `, >, 목록 기호)와 연속 공백을 걷어낸 평문 */
function plainExcerpt(text) {
    return (text || "")
        .replace(/^\s*(#{1,6}|[-*+]|\d+\.|>)\s+/gm, "")
        .replace(/[*_`]{1,3}/g, "")
        .replace(/\s+/g, " ")
        .trim();
}

export function renderSources(bodyEl, sources) {
    bodyEl.querySelector(".sources")?.remove();

    const container = createElement("section", {
        className: "sources",
        "data-testid": "sources-container",
        "aria-label": `출처 ${sources.length}건`,
    });
    const header = createElement("div", { className: "sources-header" });
    const label = createElement("span", { className: "sources-label" });
    label.innerHTML = `${icon("file")}<span>출처 ${sources.length}</span>`;

    const list = createElement("div", { className: "sources-list", id: `sources-${Math.random().toString(36).slice(2)}` });
    const toggle = createElement("button", {
        className: "sources-toggle",
        "data-testid": "sources-toggle",
        "aria-expanded": "false",
        "aria-controls": list.id,
    });
    const renderToggle = (open) => {
        toggle.innerHTML = `<span>${open ? "발췌 접기" : "발췌 펼치기"}</span>${icon(open ? "chevronUp" : "chevronDown")}`;
        toggle.setAttribute("aria-expanded", String(open));
    };
    renderToggle(false);
    toggle.addEventListener("click", () => renderToggle(container.classList.toggle("expanded")));

    sources.forEach((src, i) => {
        const index = src.index || i + 1;
        const item = createElement("div", { className: "source-item" });
        const name = createElement(src.doc_id ? "button" : "div", { className: "source-name" });
        name.append(
            createElement("span", { className: "source-index", textContent: String(index) }),
            createElement("span", { className: "source-file", textContent: src.file_name }),
        );
        if (src.page) name.append(createElement("span", { className: "source-page", textContent: `p.${src.page}` }));
        // 기록 문서는 한 파일에서 여러 기록이 근거로 쓰일 수 있다 → 관련 기록 수 표시
        if (src.hits > 1) name.append(createElement("span", { className: "source-page", textContent: `관련 ${src.hits}건` }));
        if (src.doc_id) {
            name.title = `${src.file_name} 원문 보기`;
            name.setAttribute("aria-label", `출처 ${index}: ${src.file_name} 원문 보기`);
            name.addEventListener("click", () => openDocViewer({ ...src, index }, name));
        }
        const excerpt = createElement("div", { className: "source-excerpt", textContent: plainExcerpt(src.excerpt) });
        item.append(name, excerpt);
        list.appendChild(item);
    });

    header.append(label, toggle);
    container.append(header, list);
    // 답변 라벨 바로 아래(본문 위)에 둔다
    const content = bodyEl.querySelector(".message-content");
    bodyEl.insertBefore(container, content);
}
