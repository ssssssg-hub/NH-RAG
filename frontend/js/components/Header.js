/** Header 컴포넌트 - 새 대화, 테마 전환 (기본: 라이트) */

import { icon } from "../icons.js";

const THEME_KEY = "nh-rag-theme";

export function initHeader({ onNewChat }) {
    document.getElementById("newChatBtn").addEventListener("click", onNewChat);

    const themeBtn = document.getElementById("themeToggleBtn");
    renderThemeButton(themeBtn);
    themeBtn.addEventListener("click", () => {
        const next = isDark() ? "light" : "dark";
        if (next === "dark") document.documentElement.setAttribute("data-theme", "dark");
        else document.documentElement.removeAttribute("data-theme");
        try { localStorage.setItem(THEME_KEY, next); } catch { /* 저장 불가 시 무시 */ }
        renderThemeButton(themeBtn);
    });
}

function isDark() {
    return document.documentElement.getAttribute("data-theme") === "dark";
}

function renderThemeButton(btn) {
    const dark = isDark();
    btn.innerHTML = icon(dark ? "sun" : "moon");
    const label = dark ? "라이트 테마로 전환" : "다크 테마로 전환";
    btn.title = label;
    btn.setAttribute("aria-label", label);
}
