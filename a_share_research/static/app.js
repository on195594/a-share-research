// Progressive enhancement only: every page works without this script.
"use strict";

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

for (const editor of document.querySelectorAll(".response-edit")) {
  const form = editor.querySelector("form");
  const { response, note } = form.elements;
  const noteRule = () => {
    note.required = response.value === "other";
    note.setCustomValidity(note.required && !note.value.trim() ? "请写明其他原因" : "");
  };
  noteRule();
  editor.addEventListener("toggle", noteRule);
  form.addEventListener("input", noteRule);
  form.addEventListener("reset", () => {
    editor.open = false;
    editor.querySelector("summary").focus();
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

// Long portfolio answers use the same sticky chapter navigation as reports.
// Treat model headings as text only; fragment names are generated locally.
const index = document.querySelector(".answer-index");
if (index) {
  const sections = document.querySelectorAll("#analysis article > h2");
  if (sections.length > 1) {
    sections.forEach((heading, i) => {
      heading.id = "answer-section-" + (i + 1);
      heading.tabIndex = -1;
      const entry = document.createElement("li");
      const link = document.createElement("a");
      link.href = "#" + heading.id;
      const label = document.createElement("span");
      label.textContent = heading.textContent;
      link.append(label);
      entry.append(link);
      index.firstElementChild.append(entry);
    });
    index.hidden = false;
  }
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

// Shortcuts only edit the local question. Never attach the ledger to a research form.
for (const el of document.querySelectorAll(".suggestions, .row-ask")) el.hidden = false;
for (const button of document.querySelectorAll("button[data-draft]")) {
  button.addEventListener("click", () => {
    const field = button.form?.elements.question || document.getElementById("analysis-ask");
    const draft = button.dataset.draft;
    if (!field.value.includes(draft)) {
      const next = field.value.trim() ? field.value + "\n" + draft : draft;
      if (next.length <= field.maxLength) {
        field.setRangeText(next, 0, field.value.length, "end");
      } else {
        field.setCustomValidity("问题太长，无法追加。请先精简已有内容。");
        field.reportValidity();
        field.setCustomValidity("");
      }
    }
    field.focus();
    field.scrollIntoView({ block: "center" });
  });
}

// The signed parent form moves to the claim and back. Escape preserves the draft and reading position.
const dialog = document.getElementById("question-dialog");
if (dialog?.showModal) {
  const form = document.getElementById("followup-form");
  const field = form.elements.question;
  const status = document.getElementById("followup-status");
  dialog.querySelector("button").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.before(form));
  for (const link of document.querySelectorAll("[data-followup-location]")) {
    link.addEventListener("click", (event) => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (field.value.trim()) {
        status.textContent = "已保留草稿，未添加新段落。清空问题后可重新选取。";
      } else {
        const prefix = "请用最新披露核查这段判断。有哪些相反证据？什么情况下需要改判？";
        const draft = `${prefix}\n\n报告原文：${link.dataset.followupText}`;
        field.value = draft.length <= field.maxLength ? draft : prefix + "\n原报告位置：" + link.dataset.followupLocation;
        status.textContent = draft.length <= field.maxLength ? "已带入原文，可修改后提交。" : "原文较长，仅带入段落位置。";
      }
      dialog.append(form);
      dialog.showModal();
      field.focus();
    });
  }
}

// Scope is a view of the server's groups, not a second implementation of eligibility.
const scopes = document.querySelector(".group-links");
if (scopes) {
  const table = document.querySelector(".library-table");
  const title = document.getElementById("results");
  const all = title.firstChild.textContent;
  const select = (button) => {
    const scope = button.dataset.scope;
    for (const option of scopes.children) option.setAttribute("aria-pressed", String(option === button));
    let total = 0;
    for (const group of table.tBodies) {
      let shown = 0;
      for (const row of group.querySelectorAll("tr[id]")) {
        row.hidden = !!scope && !row.classList.contains(scope);
        if (!row.hidden) shown++;
      }
      group.hidden = !shown;
      const count = group.querySelector(".group .count");
      if (count) count.textContent = shown;
      total += shown;
    }
    title.firstChild.textContent = scope ? "筛选结果 " : all;
    title.lastElementChild.textContent = total + " 家";
    for (const link of document.querySelectorAll(".library-sort a")) link.hash = scope ? "show-" + scope : "";
  };
  scopes.hidden = false;
  for (const button of scopes.children) {
    if (location.hash === "#show-" + button.dataset.scope) select(button);
    button.addEventListener("click", () => {
      select(button);
      const scope = button.dataset.scope;
      history.replaceState(history.state, "", location.pathname + location.search + (scope ? "#show-" + scope : ""));
    });
  }
  // A company shortcut can point outside the selected group, even at the current hash.
  for (const link of document.querySelectorAll('a[href^="#company-"]')) {
    link.addEventListener("click", () => {
      if (document.getElementById(link.hash.slice(1))?.hidden) select(scopes.firstElementChild);
    });
  }
}
