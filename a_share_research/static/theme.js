// Runs before first paint (no defer) so a stored appearance never flashes the other theme.
// The stylesheet follows the system unless <html data-theme> pins light or dark; app.js offers the switch.
"use strict";
try {
  const mode = localStorage.getItem("asr-theme");
  if (mode === "light" || mode === "dark") document.documentElement.dataset.theme = mode;
} catch { /* storage blocked: follow the system */ }
