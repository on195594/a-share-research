// Progressive enhancement only: every page works without this script.
"use strict";

// Local appearance preference (auto / light / dark); theme.js applies the stored choice before paint.
const THEME_KEY = "asr-theme";
function applyTheme(mode) {
  if (mode === "light" || mode === "dark") document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
}

const themeSwitcher = document.getElementById("theme-switcher");
if (themeSwitcher) {
  themeSwitcher.hidden = false;
  const buttons = [...themeSwitcher.querySelectorAll("[data-theme-choice]")];
  const syncTheme = (mode) => {
    buttons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.themeChoice === mode)));
  };
  let initial = "auto";
  try { initial = localStorage.getItem(THEME_KEY) || "auto"; } catch { /* ignore */ }
  syncTheme(initial);
  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.themeChoice;
      applyTheme(mode);
      syncTheme(mode);
      try {
        if (mode === "auto") localStorage.removeItem(THEME_KEY);
        else localStorage.setItem(THEME_KEY, mode);
      } catch { /* ignore */ }
    });
  });
}

const copyMcp = document.getElementById("copy-mcp");
if (copyMcp && navigator.clipboard?.writeText) {
  copyMcp.hidden = false;
  copyMcp.querySelector("button").addEventListener("click", async () => {
    const address = document.getElementById("mcp-address");
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(address.value);
      status.textContent = "已复制 MCP 地址";
    } catch {
      address.focus();
      address.select();
      status.textContent = "请手动复制已选中的 MCP 地址";
    }
  });
}

function release(button) {
  button.disabled = false;
  button.removeAttribute("aria-busy");
}

// Disable the submitter once a form is on its way, so a slow network cannot queue a second tap.
// It comes back after a while in case the user stopped the navigation; the server already
// deduplicates repeated submissions by request_id.
document.addEventListener("submit", (event) => {
  const button = event.submitter;
  if (!button || event.defaultPrevented) return;
  // Deferred so the browser has already captured the form data set.
  setTimeout(() => {
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    setTimeout(() => release(button), 10000);
  });
});

// Returning through history must match the server-rendered results, not the next
// query typed into that page before leaving. Run after native form restoration.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) document.querySelectorAll("button[aria-busy]").forEach(release);
  // Native fragments place new search results; focus without moving the page.
  // Back/forward navigation belongs to the browser's scroll restoration.
  if (!event.persisted && location.hash === "#results"
      && performance.getEntriesByType("navigation")[0]?.type !== "back_forward") {
    document.getElementById("results")?.focus({ preventScroll: true });
  }
  setTimeout(() => {
    const query = document.querySelector('form[data-library-search] input[name="q"]');
    if (query) query.value = query.defaultValue;
  }, 0);
});

// Execution matching and totals belong to the ledger. Only narrow the visible detail rows.
const executionFilter = document.querySelector(".execution-filter");
if (executionFilter?.children.length > 1) {
  const rows = document.querySelectorAll("#score-rows [data-execution]");
  executionFilter.classList.add("filter-group");
  for (const label of [...executionFilter.children]) {
    const status = label.dataset.status;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label.textContent;
    button.setAttribute("aria-controls", "score-rows");
    button.setAttribute("aria-pressed", String(!status));
    button.addEventListener("click", () => {
      for (const item of executionFilter.children) item.setAttribute("aria-pressed", String(item === button));
      for (const row of rows) row.hidden = Boolean(status && status !== row.dataset.execution);
    });
    label.replaceWith(button);
  }
}

// Chart readouts: hovering or tapping a period writes its exact values into the figure caption.
// Every value is also in the folded data table, so this only saves a trip there.
function readout(figure, slot) {
  const out = figure.querySelector(".readout");
  if (!out) return;
  out.dataset.rest ??= out.textContent;
  figure.querySelectorAll(".slot.active").forEach((el) => el.classList.remove("active"));
  if (slot) slot.classList.add("active");
  out.textContent = slot ? slot.dataset.tip : out.dataset.rest;
}
for (const type of ["pointerover", "focusin"]) {
  document.addEventListener(type, (event) => {
    const slot = event.target.closest?.("[data-chart] [data-tip]");
    if (slot) readout(slot.closest("[data-chart]"), slot);
  });
}
document.addEventListener("pointerout", (event) => {
  const figure = event.target.closest?.("[data-chart]");
  // Touch keeps the last tapped reading; a mouse leaving the figure restores the summary.
  if (figure && event.pointerType === "mouse" && !figure.contains(event.relatedTarget)) readout(figure, null);
});

// A library link may open in a new tab. Preserve the referring search or ordering without
// storing search terms in the report URL, and only ever link back to the local library.
const libraryBack = document.querySelector(".library-back");
if (libraryBack && document.referrer) {
  const from = new URL(document.referrer);
  if (from.origin === location.origin && from.pathname === libraryBack.pathname) {
    libraryBack.search = from.search;
    if (from.searchParams.has("q")) {
      libraryBack.querySelector("span").textContent = "返回搜索结果";
      libraryBack.setAttribute("aria-label", "返回搜索结果");
      libraryBack.hash = "results";
    }
  }
}

// The query flags open these disclosures on the server without JS. Stay on this
// document when possible so checking a source never discards a follow-up draft.
for (const link of document.querySelectorAll('.report a[href^="?scope=1#"], .report a[href^="?evidence=1#"]')) {
  link.setAttribute("href", link.hash);
}

// A link to a claim or data block inside a folded <details> opens every fold around it.
function reveal() {
  let id;
  try {
    id = decodeURIComponent(location.hash.slice(1));
  } catch {
    return; // A malformed fragment names nothing; leave the rest of the page enhancements running.
  }
  if (id === "results") return; // Native search anchor; never override history restoration.
  const target = id && document.getElementById(id);
  if (!target) return;
  for (let el = target; el; el = el.parentElement?.closest("details")) {
    if (el.tagName === "DETAILS") el.open = true;
  }
  target.scrollIntoView();
}
window.addEventListener("hashchange", reveal);
if (location.hash) reveal();

// Section-level citation expand/collapse toggle for report chapters with multiple citations.
for (const section of document.querySelectorAll("article > section[id]")) {
  const heading = section.querySelector(":scope > h2");
  const sources = () => [
    ...section.querySelectorAll(":scope > .items details.source, :scope > details.more details.source"),
  ];
  if (!heading || sources().length < 2) continue;
  const head = document.createElement("div");
  head.className = "section-head";
  heading.before(head);
  head.append(heading);
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "cite-toggle";
  const sync = () => {
    const allOpen = sources().every((d) => d.open);
    btn.textContent = allOpen ? "收起本节出处" : "展开本节出处";
    btn.setAttribute("aria-expanded", String(allOpen));
  };
  sync();
  btn.addEventListener("click", () => {
    const next = !sources().every((d) => d.open);
    if (next) section.querySelectorAll(":scope > details.more").forEach((d) => { d.open = true; });
    sources().forEach((d) => { d.open = next; });
    sync();
  });
  section.addEventListener("toggle", sync, true);
  head.append(btn);
}

// Phones scroll the chapter index sideways: fade its right edge while more chapters sit past it.
const tocLists = [...document.querySelectorAll(".toc")];
const markTocOverflow = (toc) => toc.classList.toggle("more-right", toc.scrollLeft + toc.clientWidth < toc.scrollWidth - 2);
tocLists.forEach((toc) => {
  markTocOverflow(toc);
  toc.addEventListener("scroll", () => markTocOverflow(toc), { passive: true });
});
window.addEventListener("resize", () => tocLists.forEach(markTocOverflow));

// Sticky chapter index: highlight the chapter currently in view using scroll position.
const tocLinks = [...document.querySelectorAll(".toc a[href^='#']")];
if (tocLinks.length) {
  const byId = new Map(tocLinks.map((a) => [a.getAttribute("href").slice(1), a]));
  const targets = [...byId.keys()].map((id) => document.getElementById(id)).filter(Boolean);
  let lockedUntil = 0;
  let rafId = 0;
  let active;
  const activate = (id) => {
    const a = byId.get(id);
    if (!a) return;
    if (active !== a) {
      active?.removeAttribute("aria-current");
      a.setAttribute("aria-current", "location");
      active = a;
    }
    const toc = a.closest(".toc");
    if (toc.scrollWidth <= toc.clientWidth) return;
    const left = a.offsetLeft - toc.offsetLeft;
    const fade = left + a.offsetWidth < toc.scrollWidth - 2 ? 32 : 0;
    if (left < toc.scrollLeft) {
      toc.scrollLeft = Math.max(0, left - 20);
    } else if (left + a.offsetWidth > toc.scrollLeft + toc.clientWidth - fade) {
      toc.scrollLeft = Math.min(toc.scrollWidth - toc.clientWidth, left + a.offsetWidth - toc.clientWidth + fade + 12);
    }
    markTocOverflow(toc);
  };
  const syncActive = () => {
    rafId = 0;
    if (!targets.length || performance.now() < lockedUntil) return;
    // A short final chapter never reaches the offset line, so the page bottom selects it.
    if (window.scrollY > 0 && window.innerHeight + Math.ceil(window.scrollY) >= document.documentElement.scrollHeight - 24) {
      return activate(targets[targets.length - 1].id);
    }
    // The report index moves to the side on wide screens. Follow the same inset as native anchors.
    const offset = parseFloat(getComputedStyle(targets[0]).scrollMarginTop) + 12;
    let current = targets[0].id;
    for (const el of targets) {
      if (el.getBoundingClientRect().top <= offset) current = el.id;
      else break;
    }
    activate(current);
  };
  tocLinks.forEach((a) => {
    a.addEventListener("click", () => {
      lockedUntil = performance.now() + 350;
      if (a.hash === location.hash) reveal();
      activate(a.hash.slice(1));
    });
  });
  window.addEventListener("scroll", () => {
    if (!rafId) rafId = requestAnimationFrame(syncActive);
  }, { passive: true });
  window.addEventListener("resize", syncActive);
  syncActive();
}

// Elapsed timers count locally between server updates.
function tick() {
  for (const el of document.querySelectorAll("[data-elapsed]")) {
    if (el.closest('main[data-disconnected="true"]')) continue;
    el.dataset.since ??= String(Date.now() - Number(el.dataset.elapsed) * 1000);
    const seconds = Math.floor((Date.now() - Number(el.dataset.since)) / 1000);
    el.textContent = `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  }
}

// Pages in progress poll themselves instead of reloading: the server-rendered <main> is swapped
// only when its data-key changes, keeping scroll position, opened <details> and keyboard focus.
// Polling pauses while the tab is hidden. The page also carries a plain meta refresh, so it keeps
// updating when this script is disabled or fails to load; once the script is running it cancels
// that refresh. Removing the <meta> does not cancel it; window.stop() does, and is only safe
// after load, when nothing else is in flight.
const main = document.querySelector("main[data-refresh]");
if (main) {
  const every = Number(main.dataset.refresh) * 1000;
  let timer;
  let inflight = false;
  let lastSync = new Date();
  const connection = document.createElement("p");
  connection.className = "hint connection-status";
  connection.setAttribute("role", "status");
  main.before(connection);
  // A live region: speaks only when the state changes, and stays empty while polling is healthy.
  const showConnection = (text) => {
    if (connection.textContent !== text) connection.textContent = text;
  };
  const detailsKeys = (root) => {
    const counts = new Map();
    return [...root.querySelectorAll("details")].map((d) => {
      const summary = d.querySelector(":scope > summary")?.textContent?.trim().replace(/\s+/g, " ") || "";
      const base = d.id ? `id:${d.id}` : d.dataset.key ? `key:${d.dataset.key}` : `summary:${summary}`;
      const seen = counts.get(base) || 0;
      counts.set(base, seen + 1);
      return [`${base}#${seen}`, d];
    });
  };
  const focusKeyMap = (root, detailsByEl) => {
    const counts = new Map();
    const map = new Map();
    for (const el of root.querySelectorAll("a, button, summary, input, select, textarea")) {
      let base;
      if (el.id) base = `id:${el.id}`;
      else if (el.tagName === "SUMMARY" && el.parentElement && detailsByEl.has(el.parentElement)) {
        base = `summary-of:${detailsByEl.get(el.parentElement)}`;
      } else if (el.getAttribute("name")) {
        base = `${el.tagName}:name:${el.getAttribute("name")}`;
      } else if (el.tagName === "A" && el.getAttribute("href")) {
        base = `A:href:${el.getAttribute("href")}`;
      } else {
        base = `${el.tagName}:text:${el.textContent?.trim().replace(/\s+/g, " ") || ""}`;
      }
      const seen = counts.get(base) || 0;
      counts.set(base, seen + 1);
      map.set(el, `${base}#${seen}`);
    }
    return map;
  };

  const swap = (doc, next) => {
    const oldDetails = detailsKeys(main);
    const openByKey = new Map(oldDetails.map(([k, d]) => [k, d.open]));
    const active = document.activeElement;
    const focusedKey = active && main.contains(active)
      ? focusKeyMap(main, new Map(oldDetails.map(([k, d]) => [d, k]))).get(active)
      : undefined;
    // Move the parsed nodes over rather than re-serialising them through innerHTML.
    main.replaceChildren(...document.adoptNode(next).childNodes);
    main.dataset.key = next.dataset.key;
    const newDetails = detailsKeys(main);
    for (const [k, d] of newDetails) {
      if (openByKey.has(k)) d.open = openByKey.get(k);
    }
    if (focusedKey) {
      for (const [el, k] of focusKeyMap(main, new Map(newDetails.map(([k, d]) => [d, k])))) {
        if (k === focusedKey) {
          el.focus({ preventScroll: true });
          break;
        }
      }
    }
    document.title = doc.title;
    tick();
  };

  const schedule = () => {
    clearTimeout(timer);
    timer = document.hidden ? undefined : setTimeout(poll, every);
  };

  async function poll() {
    if (inflight) return;
    inflight = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const res = await fetch(location.href, { cache: "no-store", signal: controller.signal, headers: { accept: "text/html" } });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const doc = new DOMParser().parseFromString(await res.text(), "text/html");
      const next = doc.querySelector("main");
      if (!next) throw new Error("Missing page content");
      if (res.redirected || !next.hasAttribute("data-refresh")) return location.reload();
      const recovered = main.dataset.disconnected === "true";
      lastSync = new Date();
      main.dataset.disconnected = "false";
      showConnection(recovered ? `连接已恢复 · 最后同步 ${lastSync.toLocaleTimeString()}` : "");
      if (recovered || next.dataset.key !== main.dataset.key) swap(doc, next);
    } catch (error) {
      main.dataset.disconnected = "true";
      showConnection(`连接中断或响应异常，正在重连；进度与计时暂停更新 · 最后同步 ${lastSync.toLocaleTimeString()}`);
      console.debug("progress poll failed", error);
    } finally {
      clearTimeout(timeout);
      inflight = false;
    }
    schedule();
  }

  const start = () => {
    window.stop();
    tick();
    setInterval(tick, 1000);
    document.addEventListener("visibilitychange", () => (document.hidden ? schedule() : poll()));
    schedule();
  };
  if (document.readyState === "complete") start();
  else window.addEventListener("load", start, { once: true });
}

// Draft only: retain the saved parent form, require an explicit submit, never overwrite a draft.
document.addEventListener("click", (event) => {
  const link = event.target.closest?.("[data-followup-location]");
  const field = document.getElementById("followup");
  const status = document.getElementById("followup-status");
  if (!link || !field || !status) return;
  event.preventDefault();
  if (field.value.trim()) {
    status.textContent = "已保留你正在编辑的问题；可修改后提交。";
  } else {
    const prefix = `请继续研究原报告 ${link.dataset.followupLocation}，哪些证据会改变判断，还需要核对什么？`;
    const draft = `${prefix}\n原文：${link.dataset.followupText}`;
    field.value = draft.length <= field.maxLength ? draft : prefix;
    status.textContent = "已带入原报告条目。请检查、修改后点击继续追问。";
  }
  field.focus();
});
