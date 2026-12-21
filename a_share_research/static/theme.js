// Apply the saved preference before first paint. Without a pin, CSS follows the system.
"use strict";
const THEME_KEY = "asr-theme";
const appearance = document.documentElement.dataset;
try {
  const mode = localStorage.getItem(THEME_KEY);
  if (mode === "light" || mode === "dark") appearance.theme = mode;
} catch { /* storage blocked: follow the system */ }

document.addEventListener("DOMContentLoaded", () => {
  const switcher = document.getElementById("theme-switcher");
  if (!switcher) return;
  const buttons = switcher.querySelectorAll("[data-theme-choice]");
  const sync = () => {
    const mode = appearance.theme || "auto";
    buttons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.themeChoice === mode)));
  };
  buttons.forEach((button) => button.addEventListener("click", () => {
    const mode = button.dataset.themeChoice;
    if (mode === "auto") delete appearance.theme;
    else appearance.theme = mode;
    sync();
    try {
      if (mode === "auto") localStorage.removeItem(THEME_KEY);
      else localStorage.setItem(THEME_KEY, mode);
    } catch { /* The current page still reflects the choice. */ }
  }));
  sync();
  switcher.hidden = false;
});
