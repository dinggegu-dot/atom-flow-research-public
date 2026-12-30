"use strict";

// 资料、问题、表格和模型文字一律作为文本节点插入。按钮回调保留原始对象的身份。
const $ = id => document.getElementById(id);
const paper = $("readingSheet"), rail = $("navRail"), drawer = $("evidenceSheet");
const radar = $("radarPopover"), searchBox = $("searchModal"), paperHead = $("readingStage");
const small = matchMedia("(max-width: 900px)"), overlay = matchMedia("(max-width: 1220px)");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const ui = {
  boot: null, route: "daily", book: null, lens: "all", seq: 0, anchor: "",
  previews: new Set(), depths: new Map(), drafts: new Map(), saving: new Set(), notes: [], history: [],
  pendingRoute: "", drawerSeq: 0, drawerParent: null, returnTo: null, lastFocus: null, latest: new Map()
};
const evidencePageSize = 8;
const number = n => String(n).padStart(2, "0");
const join = (...pieces) => pieces.filter(Boolean).join(" · ");
const linkLabel = p => p.action === "falsify" ? "更正" : p.has_dispute ? "分歧" : "";
const tick = () => new Promise(resolve => requestAnimationFrame(resolve));

function node(tag, css, ...parts) {
  const el = document.createElement(tag);
  if (css) el.className = css;
  for (const part of parts.flat()) {
    if (part != null && part !== false) el.append(part instanceof Node ? part : String(part));
  }
  return el;
}
function btn(css, label, fn, title) {
  const b = node("button", css, label);
  b.type = "button";
  if (title) b.title = title;
  b.addEventListener("click", e => run(() => fn(b, e)));
  return b;
}
const quiet = (text, fn) => btn("quiet-link", text, fn);
const hint = text => node("p", "small-hint", text);
function describe(error) {
  return ({forbidden: "当前许可未覆盖这些资料，请在本机核对目的地与版本。",
    not_found: "未找到这条记录。", note_changed: "这条笔记已更新，请关闭并重新打开悬念本，核对内容。",
    dossier_changed: "特刊已更新，重试将从最新一期第一页开始。",
    incomplete_wal_snapshot: "数据库快照不完整。请等待写入程序完成，或换用完整副本再打开。",
    model_busy: "另一项合成尚未结束，稍后再试。", invalid_request: "请核对输入的内容与长度。",
    columns_not_ready: "请先导入书稿，或从已审账本同步专栏。"
  })[error.message] || "本机数据暂时无法读取，请检查阅读台服务后重试。";
}
function run(fn) {
  Promise.resolve().then(fn).catch(error => {
    if (error.name !== "AbortError") tell(describe(error));
  });
}
let statusTimer, returnTimer;
function tell(text) {
  const status = $("statusLine");
  status.textContent = text;
  status.hidden = false;
  clearTimeout(statusTimer);
  statusTimer = setTimeout(() => { status.hidden = true; }, 3600);
}
async function api(url, {data, slot} = {}) {
  const request = new AbortController();
  if (slot) {
    ui.latest.get(slot)?.abort();
    ui.latest.set(slot, request);
  }
  try {
    const options = {signal: request.signal, credentials: "omit", cache: "no-store", mode: "same-origin"};
    if (data !== undefined) Object.assign(options, {method: "POST", body: JSON.stringify(data),
      headers: {"Content-Type": "application/json", "X-AFR-Local": "1"}});
    const response = await fetch("/api/" + url, options);
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || "request_failed");
    return value;
  } finally {
    if (ui.latest.get(slot) === request) ui.latest.delete(slot);
  }
}
function state() {
  return {route: ui.route, lens: ui.lens, scroll: window.scrollY, anchor: ui.anchor,
    expanded: [...ui.depths.entries()], previews: [...ui.previews]};
}
function routeURL(route) {
  return route === "daily" ? "#daily" : "#" + route;
}
function navigationState(pendingRoute = "") {
  ui.pendingRoute = pendingRoute;
  if (pendingRoute) paperHead.setAttribute("aria-busy", "true");
  else paperHead.removeAttribute("aria-busy");
  paper.inert = Boolean(pendingRoute);
  rail.querySelectorAll("[data-route]").forEach(b =>
    b.classList.toggle("is-active", b.dataset.route === (pendingRoute || ui.route)));
}
function selectRoute(route) {
  if (route !== ui.route) return navigate(route);
  if (!ui.pendingRoute) return route === "daily" ? navigate(route) : jump("readingStage");
  // 折返仍在眼前的专栏，保留进行中的阅读和浏览器历史。
  ui.seq++;
  ui.latest.get("navigation")?.abort();
  navigationState();
}
function navigate(route, options = {}) {
  const saved = options.restore;
  const source = !options.start && !saved && route !== ui.route ? state() : null;
  if (!options.keepReturn) clearReturn();
  closeOverlays(false);
  const seq = ++ui.seq;
  navigationState(route);
  return (async () => {
    try {
      let book;
      if (route === "daily") {
        const next = options.start ? ui.boot : await api("bootstrap", {slot: "navigation"});
        if (seq !== ui.seq) return;
        ui.boot = next;
        book = next.daily.lazy ? await api("daily", {slot: "navigation"}) : next.daily;
      } else {
        book = await api("columns/" + route, {slot: "navigation"});
      }
      if (seq !== ui.seq) return;
      if (source) {
        history.replaceState(source, "", routeURL(source.route));
        history.pushState({route}, "", routeURL(route));
      }
      ui.book = book;
      ui.route = route;
      ui.lens = saved?.lens || "all";
      ui.anchor = saved?.anchor || "";
      ui.previews = new Set(saved?.previews || []);
      ui.depths.clear();
      renderRail();
      if (route === "daily") renderDaily(book);
      else renderColumn(book);
      navigationState();
      if (!options.start) paperHead.focus({preventScroll: true});
      if (!saved) window.scrollTo(0, 0);
      if (saved?.expanded) {
        // 逐个恢复，避免同时展开多段时耗尽环回服务的并发槽。
        for (const [key, offset] of saved.expanded) {
          if (seq !== ui.seq) return;
          const button = $(key)?.querySelector(".depth-toggle");
          if (button) await loadDepth(button, $("depth-" + key), key, offset);
        }
      }
      await tick();
      if (seq !== ui.seq) return;
      if (saved) {
        window.scrollTo(0, saved.scroll || 0);
        const origin = options.focus && $(options.focus);
        origin?.querySelector(".cross-link")?.focus({preventScroll: true});
      }
      if (options.target) jump(options.target, true);
      syncChapter();
    } catch (error) {
      if (seq !== ui.seq) return;
      navigationState();
      if (saved) history.replaceState(state(), "", routeURL(ui.route));
      if (error.message === "forbidden") {
        paper.replaceChildren(hint(describe(error)));
        $("railColumnsList").replaceChildren();
      }
      throw error;
    }
  })();
}
function jump(key, flash = false) {
  let target = $(key);
  if (!target) return;
  if (target.hidden || target.closest("[hidden]")) {
    setLens("all");
    target = $(key);
  }
  if (!target) return;
  setMenu(false);
  target.scrollIntoView({block: "start", behavior: reduced.matches || flash ? "instant" : "smooth"});
  if (flash) {
    target.tabIndex = -1;
    target.focus({preventScroll: true});
    target.classList.remove("is-flash");
    requestAnimationFrame(() => target.classList.add("is-flash"));
  }
}
function clearReturn() {
  clearTimeout(returnTimer);
  $("returnPill").hidden = true;
  ui.returnTo = null;
}
async function cross(p, edge) {
  const source = state(), code = ui.book.code;
  source.focus = p.id;
  const next = edge.target_clause_id.split(".")[0];
  await navigate(next, {target: edge.target_clause_id});
  if (ui.route !== next) return;
  ui.returnTo = source;
  const pill = $("returnPill");
  const back = btn("return-link", `← 返回 ${code} · 第 ${number(p.num)} 条`, () => {
    if (!ui.returnTo) return;
    history.back();
  });
  const close = btn("sheet-close", "×", clearReturn);
  close.setAttribute("aria-label", "关闭回程提示");
  pill.replaceChildren(back, close);
  pill.hidden = false;
  returnTimer = setTimeout(clearReturn, 10000);
}
function renderRail() {
  const boot = ui.boot, c = boot.coverage;
  $("vaultMetaLine").textContent = join(c.topics != null ? c.topics + " 母题" : "",
    c.articles ? c.articles + " 篇" : "", boot.mode === "permitted" ? "受限会话" : "本机阅读");
  $("navDailyBtn").classList.toggle("is-active", ui.route === "daily");
  $("navDailyBtn").querySelector(".rail-item-sub").textContent = join(boot.daily.date, "跨栏更新");
  $("mobileActiveTitle").textContent = ui.book.short_name || ui.book.title;
  const list = $("railColumnsList");
  list.replaceChildren();
  for (const col of boot.columns) {
    const active = ui.route === col.id;
    const select = btn("rail-col-btn" + (active ? " is-active" : ""), [
      node("span", "col-num", col.code),
      node("span", "col-name-wrap", node("span", "col-short", col.short_name || col.title),
           node("span", "col-stat", join(col.count + " 段", col.changes ? col.changes + " 段未读" : "")))
    ], () => selectRoute(col.id));
    select.dataset.route = col.id;
    select.disabled = !boot.ready;
    if (active) select.setAttribute("aria-current", "page");
    const wrap = node("div", "rail-col-wrap", select);
    if (active) {
      const toc = node("div", "rail-subtoc");
      for (const ch of ui.book.chapters) {
        const item = btn("subtoc-btn", [node("span", "subtoc-roman", ch.roman), ch.title], () => jump(ch.id));
        item.dataset.chapter = ch.id;
        toc.append(item);
      }
      wrap.append(toc);
    }
    list.append(wrap);
  }
}
function header(kicker, title, subtitle, meta) {
  const el = node("header", "edition-header", node("div", "edition-kicker", kicker),
    node("h1", "edition-title", title));
  if (subtitle) el.append(node("p", "edition-lead", subtitle));
  el.append(node("div", "edition-meta", meta.filter(Boolean).map(t => node("span", "", t))));
  return el;
}
function chapterBlock(ch) {
  const section = node("section", "chapter-block", node("h2", "chapter-heading",
    node("span", "chapter-roman", ch.roman), ch.title || ch.heading));
  section.id = ch.id;
  return section;
}
function renderDaily(book) {
  const stats = ui.boot.coverage;
  const facts = [book.date, book.reading_minutes ? book.reading_minutes + " 分钟" : "",
    stats.events != null ? stats.events + " 条已归位事件" : "",
    stats.sources ? stats.sources + " 份凭据" : ""];
  paper.replaceChildren(header(book.kicker || "AFR　/　总编刊", book.title, book.scope, facts));
  if (!ui.boot.ready || !book.sections?.length) {
    const message = book.restricted ? "仅显示本次许可完整覆盖的专栏。可从检索入口查看已许可的原子证据。"
      : ui.boot.ready ? "这期还没有新增的已审判断。可以先记下想追踪的悬念。"
      : "书架还没有编排。已有书稿可用 columns-import 导入，已有知识账本可用 columns-sync 生成首版。";
    paper.append(node("div", "paper-empty", node("h2", "empty-title",
      book.restricted ? "本次阅读范围" : "等候第一期材料"), hint(message)));
  }
  if (stats.unavailable) paper.append(hint(`资料包声明 ${stats.declared_events} 条事件，仍有 ${stats.unavailable} 条待从原生账本补齐。`));
  for (const ch of book.sections || []) {
    const section = chapterBlock(ch);
    for (const p of ch.paragraphs) section.append(paragraph(p, true));
    paper.append(section);
  }
  if (book.receipt?.coverage_stats) renderReceipt(book.receipt);
}
function renderReceipt(data) {
  const section = node("section", "receipt-section", node("h2", "receipt-title", "本期取舍与归档"),
    node("p", "receipt-lead", data.summary));
  section.append(node("div", "receipt-metrics", data.coverage_stats.map(s =>
    node("div", "", node("div", "metric-val", s.value), node("div", "metric-label", s.label),
      node("div", "metric-note", s.note)))));
  if (data.routed_items?.length) section.append(node("details", "receipt-details",
    node("summary", "", "查看材料去向"), node("ul", "routed-rows", data.routed_items.map(item =>
      node("li", "", node("strong", "", item.source), " → ", item.target, "　", item.note)))));
  paper.append(section);
}

function renderColumn(book) {
  const paragraphs = book.chapters.flatMap(ch => ch.paragraphs);
  const changed = paragraphs.filter(p => p.is_new).length;
  const dispute = paragraphs.filter(p => p.has_dispute).length;
  const controls = node("div", "column-controls"), strip = node("div", "lens-strip");
  for (const [key, label] of [["all", "全文精读"], ["changes", `上次读后变化 (${changed})`],
                               ["dispute", `仅看路线分歧 (${dispute})`]]) {
    const tab = btn("lens-tab", label, () => setLens(key));
    tab.dataset.lens = key;
    strip.append(tab);
  }
  const panel = node("div", "topics-map-panel");
  panel.hidden = true;
  panel.id = "topicsPanel";
  const map = btn("topics-map-btn", `原母题映射 (${book.topic_count}) ▾`, async b => {
    if (!panel.hidden) { panel.hidden = true; b.setAttribute("aria-expanded", "false"); return; }
    b.setAttribute("aria-expanded", "true");
    panel.hidden = false;
    if (panel.childNodes.length) return;
    panel.append(hint("正在读取母题…"));
    try {
      const data = await api("columns/" + book.id + "/topics", {slot: "topics"});
      const grid = node("div", "topics-map-grid");
      for (const item of data.items) grid.append(btn("topic-map-row",
        [node("span", "topic-map-name", item.short_title), node("span", "topic-map-cnt", item.approved_events + " 条")],
        () => item.clause_id ? jump(item.clause_id, true) : tell("这个母题尚无已审事件。"), item.main_judgment));
      panel.replaceChildren(data.items.length ? grid : hint("本栏暂无母题。"));
    } catch (error) {
      panel.replaceChildren();
      panel.hidden = true;
      b.setAttribute("aria-expanded", "false");
      throw error;
    }
  });
  map.setAttribute("aria-expanded", "false");
  map.setAttribute("aria-controls", "topicsPanel");
  const read = btn("topics-map-btn mark-read", changed ? "标记已读至此版" : "已读至此版", async b => {
    if (b.disabled) return;
    b.disabled = true;
    try {
      const mark = await api("watermarks", {data: {column_id: book.id, global_rev: book.global_rev}});
      if (book !== ui.book) return;
      book.read_rev = mark.column_revs[book.id];
      for (const p of paragraphs) p.is_new = p.revision > book.read_rev;
      b.textContent = "已读至此版";
      strip.querySelector('[data-lens="changes"]').textContent = "上次读后变化 (0)";
      const meta = ui.boot.columns.find(c => c.id === book.id);
      meta.changes = 0;
      renderRail();
      paper.querySelectorAll(".entry-item").forEach(el => { el.dataset.changed = "0"; });
      setLens(ui.lens);
      tell(`已读至第 ${book.global_rev} 版`);
    } catch (error) { b.disabled = false; throw error; }
  });
  read.disabled = !changed;
  controls.append(strip, node("div", "control-end", read, map));
  const spine = node("nav", "spine-rail");
  spine.setAttribute("aria-label", "四步脉络");
  book.spine.forEach((step, i) => {
    const ch = book.chapters[i];
    const part = btn("spine-node", [
      node("span", "spine-step", ch.roman, node("span", "spine-arrow", i < 3 ? "→" : "")),
      node("span", "spine-label", step.label),
      node("span", "spine-summary", step.summary || (ch.paragraphs.length ? ch.paragraphs.length + " 段" : "待补材料"))
    ], () => jump(ch.id));
    part.dataset.chapter = ch.id;
    spine.append(part);
  });
  paper.replaceChildren(header("专栏　" + book.code, book.title, book.subtitle,
    [book.updated_at?.slice(0, 10), paragraphs.length + " 段", book.reading_minutes ? book.reading_minutes + " 分钟" : "",
      "第 " + book.global_rev + " 版"]), controls, panel, spine);
  const empty = node("div", "paper-empty");
  empty.id = "emptyLens";
  paper.append(empty);
  for (const ch of book.chapters) {
    const section = chapterBlock(ch);
    for (const p of ch.paragraphs) section.append(paragraph(p, false));
    if (ch.ledger_table) section.append(table(ch.ledger_table));
    if (!ch.paragraphs.length && !ch.ledger_table) section.append(hint("本章等待已审材料。"));
    paper.append(section);
  }
  setLens(ui.lens);
}
function setLens(lens) {
  ui.lens = lens;
  for (const b of paper.querySelectorAll("[data-lens]")) {
    const selected = b.dataset.lens === lens;
    b.classList.toggle("is-active", selected);
    b.setAttribute("aria-pressed", String(selected));
  }
  let total = 0;
  for (const ch of paper.querySelectorAll(".chapter-block")) {
    let shown = 0;
    for (const el of ch.querySelectorAll(".entry-item")) {
      el.hidden = (lens === "changes" && el.dataset.changed !== "1") ||
                  (lens === "dispute" && el.dataset.dispute !== "1");
      el.classList.toggle("is-delta-focus", lens === "changes" && !el.hidden);
      if (!el.hidden) shown++;
    }
    for (const item of ch.children) if (item.classList.contains("ledger-section")) item.hidden = lens !== "all";
    ch.hidden = lens !== "all" && !shown;
    total += shown;
  }
  const empty = $("emptyLens");
  if (empty) {
    empty.hidden = lens === "all" || total > 0;
    if (!empty.hidden) empty.replaceChildren(hint(lens === "changes" ? "自上次已读后，本栏还没有实质变化。" :
      "本栏暂未出现路线分歧。"), quiet("返回全文", () => setLens("all")));
  }
  syncChapter();
}
function syncChapter() {
  if (ui.route === "daily") return;
  const visible = [...paper.querySelectorAll(".chapter-block:not([hidden])")];
  let current = visible[0];
  for (const el of visible) if (el.getBoundingClientRect().top < Math.min(innerHeight * 0.35, 230)) current = el;
  ui.anchor = current?.id || "";
  for (const mark of document.querySelectorAll("[data-chapter]"))
    mark.classList.toggle("is-current", mark.dataset.chapter === ui.anchor);
}
let scrollFrame;
window.addEventListener("scroll", () => {
  if (!scrollFrame) scrollFrame = requestAnimationFrame(() => { scrollFrame = 0; syncChapter(); });
}, {passive: true});

function table(data) {
  const section = node("section", "ledger-section");
  section.append(node("div", "ledger-caption", data.title));
  const grid = node("table", "book-table");
  grid.setAttribute("aria-label", data.title);
  grid.append(node("thead", "", node("tr", "", data.columns.map(c => node("th", "", c)))));
  const body = node("tbody");
  for (const row of data.rows) body.append(node("tr", "", row.map(c => node("td", "", c))));
  grid.append(body);
  const wrap = node("div", "table-scroll", grid);
  wrap.tabIndex = 0;
  section.append(wrap);
  return section;
}
// 数字作为一个词比对，保留相同前后文。超长输入只在分歧区做整块替换。
function diff(oldText, newText) {
  const split = text => text.match(/\d+(?:[.,]\d+)*%?|[A-Za-z]+|[\s\S]/gu) || [];
  const a = split(oldText), b = split(newText), out = document.createDocumentFragment();
  if (a.length * b.length > 400000) {
    out.append(node("del", "", oldText), node("ins", "", newText));
    return out;
  }
  const d = Array.from({length: a.length + 1}, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--)
    for (let j = b.length - 1; j >= 0; j--)
      d[i][j] = a[i] === b[j] ? d[i+1][j+1] + 1 : Math.max(d[i+1][j], d[i][j+1]);
  let i = 0, j = 0, tag = "", buf = "";
  function flush() {
    if (buf) out.append(tag ? node(tag, "", buf) : document.createTextNode(buf));
    buf = "";
  }
  while (i < a.length || j < b.length) {
    let next = "", value;
    if (i < a.length && j < b.length && a[i] === b[j]) { value = a[i++]; j++; }
    else if (j >= b.length || (i < a.length && d[i+1][j] >= d[i][j+1])) { next = "del"; value = a[i++]; }
    else { next = "ins"; value = b[j++]; }
    if (tag !== next) flush();
    tag = next;
    buf += value;
  }
  flush();
  return out;
}
function citation(ids, p, count, key) {
  const label = linkLabel(p);
  return btn("cite-mark" + (label ? " is-dispute" : ""), join(label, count + "证"),
    b => showEvidence(b, key ? {clause: key} : {ids: ids.join(",")}), "查阅底账和原文");
}
function paragraph(p, isDaily) {
  const item = node("div", "entry-item", node("span", "entry-num", number(p.num)));
  if (!isDaily) item.id = p.id;
  item.dataset.changed = p.is_new ? "1" : "0";
  item.dataset.dispute = p.has_dispute ? "1" : "0";
  const main = node("div", "entry-main");
  item.append(main);
  const text = node("p", "entry-prose"), points = node("ul", "entry-bullets");
  function prose() {
    const compare = ui.previews.has(p.id) && p.previous?.changed;
    text.replaceChildren(compare ? diff(p.previous.body_text, p.text) : p.text);
    const n = isDaily ? p.evidence_ids?.length : p.evidence_count;
    if (n) text.append(" ", citation(p.evidence_ids, p, n, isDaily ? "" : p.id));
    if (p.reminder) text.append(" ", btn("reminder", join(p.reminder.status, p.reminder.due_date),
      b => calendar(b, p.reminder.id)));
    const old = compare ? p.previous.bullets : [], bullets = p.bullets || [];
    points.replaceChildren();
    for (let i = 0; i < Math.max(old.length, bullets.length); i++)
      points.append(node("li", "", compare ? diff(old[i] || "", bullets[i] || "") : bullets[i]));
    points.hidden = !points.childNodes.length;
  }
  if (p.question) main.append(node("div", "question-head", p.question));
  if (p.delta_note || p.previous?.changed) {
    const delta = node("div", "delta-note-line", p.delta_note || "正文有修订");
    if (p.previous?.changed) {
      const toggle = quiet(ui.previews.has(p.id) ? "收起对照" : "对照旧版", b => {
        if (ui.previews.has(p.id)) ui.previews.delete(p.id); else ui.previews.add(p.id);
        b.textContent = ui.previews.has(p.id) ? "收起对照" : "对照旧版";
        b.setAttribute("aria-pressed", String(ui.previews.has(p.id)));
        prose();
      });
      toggle.setAttribute("aria-pressed", String(ui.previews.has(p.id)));
      delta.append("　", toggle);
    }
    main.append(delta);
  }
  prose();
  main.append(text, points);
  if (p.memory_echo) {
    const echo = p.memory_echo;
    const box = node("aside", "echo-callout", node("div", "echo-head", echo.title), node("div", "echo-body", echo.body));
    if (echo.linked_evidence_ids?.length) box.append(citation(echo.linked_evidence_ids, {}, echo.linked_evidence_ids.length));
    main.append(box);
  }
  if (isDaily) {
    const target = p.clause_id?.split(".")[0] || p.target_column?.column_id;
    if (target && ui.boot.columns.some(c => c.id === target))
      main.append(btn("cross-link", "读专栏 " + target.slice(-1).padStart(2, "0") + " →",
        () => navigate(target, {target: p.clause_id || p.target_column?.section_id})));
    return item;
  }
  for (const edge of p.cross_links) {
    const jumpLink = btn("cross-link", `↳ 二阶传导　${edge.target_column_code} · ${edge.label}`,
      () => cross(p, edge), edge.mechanism);
    main.append(jumpLink);
  }
  const actions = node("div", "clause-actions");
  const panel = node("div", "depth-panel");
  panel.hidden = true;
  if (p.l2 || p.companies || p.count > p.evidence_count) {
    const label = `展开本段纵深（${p.count} 细项 · ${p.companies} 公司）▾`;
    const toggle = btn("depth-toggle", label, b => {
      if (panel.hidden) return loadDepth(b, panel, p.id);
      ui.latest.get("depth-" + p.id)?.abort();
      ui.depths.delete(p.id);
      b.setAttribute("aria-expanded", "false");
      b.textContent = label;
      panel.hidden = true;
      panel.replaceChildren();
    });
    toggle.dataset.label = label;
    toggle.setAttribute("aria-expanded", "false");
    panel.id = "depth-" + p.id;
    toggle.setAttribute("aria-controls", panel.id);
    actions.append(toggle);
  }
  const notes = node("div", "inline-notes");
  notes.dataset.noteTarget = p.id;
  const editor = node("div", "editor-slot");
  actions.append(node("div", "margin-tools",
    quiet("记悬念", () => editNote("suspense", p.id, editor)),
    quiet("批注", () => editNote("annotation", p.id, editor))));
  main.append(actions, notes, editor, panel);
  renderInline(notes);
  return item;
}

async function loadDepth(button, panel, key, offset = 0) {
  const seq = ui.seq;
  const opening = panel.hidden;
  if (opening) {
    panel.hidden = false;
    panel.replaceChildren(hint("正在读取本段底账…"));
    button.textContent = "收起本段纵深 ▴";
    button.setAttribute("aria-expanded", "true");
    ui.depths.set(key, offset);
  }
  try {
    const data = await api(`clauses/${key}/depth?offset=${offset}`, {slot: "depth-" + key});
    if (seq !== ui.seq || panel.hidden || !panel.isConnected) return;
    const result = node("div", "depth-body");
    if (data.companies.length) result.append(table({
      title: "涉及公司与产业兑现进度", columns: ["公司", "环节", "证据", "兑现", "论断"],
      rows: data.companies.map(c => [
        node("span", "company-name", c.company, node("small", "", c.ts_code)),
        c.chain_node || "—", c.stage_level || "待核", c.pfboec || "—",
        btn("claim-link", c.claim, b => showEvidence(b, {ids: c.evidence_id}))])
    }));
    if (data.events.length) {
      const rows = node("ol", "timeline");
      for (const e of data.events) {
        const danger = ["分歧","更正","撤回","证伪"].some(t => [e.relation,e.kind].includes(t));
        const head = btn("timeline-head", e.headline || e.claim, b => showEvidence(b, {ids: e.id}));
        const badge = node("span", danger ? "ev-tag is-dispute" : "ev-tag",
          e.extension_label ? "延伸" : (e.kind === "更正" || e.kind === "撤回" ? e.kind : e.relation || e.kind));
        const row = node("li", "timeline-row", node("div", "ev-top", join(e.source_date || e.date, e.origin, e.stage), badge), head);
        if (e.context_topic) row.append(hint("同一条证据在另一母题下的解读"));
        const reason = e.steps?.length ? e.steps.join("　") : e.context || e.claim;
        if (reason && reason !== head.textContent) row.append(node("p", "ev-note", reason));
        if (e.estimate) row.append(node("p", "ev-note", node("strong", "", "测算口径　"), e.estimate));
        if (e.to_verify) row.append(node("p", "ev-note", node("strong", "", "待核　"), e.to_verify));
        row.append(quiet(`查原文第 ${e.evidence_number} 段 ↗`, b => showEvidence(b, {ids: e.id})));
        rows.append(row);
      }
      result.append(node("h3", "ledger-caption", "按材料日期倒序"), rows);
    }
    ui.depths.set(key, offset);
    panel.replaceChildren(result, pager(offset, data.next, 30, n => loadDepth(button, panel, key, n)));
    if (!opening) panel.scrollIntoView({block: "start"});
  } catch (error) {
    if (error.name !== "AbortError" && !panel.hidden) {
      panel.replaceChildren(hint(describe(error)), quiet("重试", () => loadDepth(button, panel, key, offset)));
    }
  }
}
function pager(offset, next, size, fn) {
  const bar = node("div", "pager");
  if (offset) bar.append(quiet("← 上一页", () => fn(Math.max(0, offset - size))));
  if (offset || next != null) bar.append(node("span", "", `第 ${Math.floor(offset / size) + 1} 页`));
  if (next != null) bar.append(quiet("下一页 →", () => fn(next)));
  return bar;
}

// 在抽屉内部跳到另一条证据时保留原节点、焦点与位置。所有迟到的响应按抽屉代次丢弃。
function openDrawer(trigger, eyebrow, title, replace = false) {
  if (drawer.hidden || !drawer.contains(trigger)) {
    ui.history = [];
    ui.lastFocus = trigger;
    ui.drawerParent = [searchBox, radar].find(panel => !panel.hidden && panel.contains(trigger));
  } else if (!replace) {
    ui.history.push({nodes: [...$("drawerBody").childNodes], top: $("drawerBody").scrollTop,
      eyebrow: $("drawerEyebrow").textContent, title: $("drawerTitle").textContent, focus: trigger});
  }
  setMenu(false);
  setRadar(false);
  closeSearch(false);
  $("drawerBack").hidden = !ui.history.length;
  $("drawerEyebrow").textContent = eyebrow;
  $("drawerTitle").textContent = title;
  $("drawerBody").replaceChildren(hint("正在读取…"));
  $("drawerBody").scrollTop = 0;
  drawer.hidden = false;
  markEntry(trigger);
  syncOverlay();
  $("closeDrawerBtn").focus({preventScroll: true});
  return ++ui.drawerSeq;
}
function markEntry(trigger) {
  paper.querySelectorAll(".is-selected,.cite-mark.is-active").forEach(el => el.classList.remove("is-selected", "is-active"));
  trigger?.closest(".entry-item")?.classList.add("is-selected");
  if (trigger?.classList.contains("cite-mark")) trigger.classList.add("is-active");
}
function drawerBack() {
  const saved = ui.history.pop();
  if (!saved) { closeDrawer(); return; }
  ui.drawerSeq++;
  ui.latest.get("drawer")?.abort();
  $("drawerBack").hidden = !ui.history.length;
  $("drawerEyebrow").textContent = saved.eyebrow;
  $("drawerTitle").textContent = saved.title;
  $("drawerBody").replaceChildren(...saved.nodes);
  $("drawerBody").scrollTop = saved.top;
  saved.focus.focus({preventScroll: true});
}
function closeDrawer(restore = true) {
  if (drawer.hidden) return;
  ui.drawerSeq++;
  ui.latest.get("drawer")?.abort();
  drawer.hidden = true;
  $("drawerBody").replaceChildren();
  markEntry(null);
  ui.history = [];
  const parent = ui.drawerParent;
  ui.drawerParent = null;
  if (restore && parent === searchBox) searchBox.hidden = false;
  if (restore && parent === radar) setRadar(true);
  syncOverlay();
  if (restore) restoreFocus(ui.lastFocus);
}
function restoreFocus(target) {
  if (small.matches && rail.inert && rail.contains(target)) target = $("mobileMenuBtn");
  if (target?.isConnected && target.getClientRects().length && !target.closest("[inert]")) {
    target.focus({preventScroll: true});
    const r = target.getBoundingClientRect();
    if (r.top < 0 || r.bottom > innerHeight) target.scrollIntoView({block: "center"});
  } else paperHead.focus({preventScroll: true});
}
async function fillDrawer(seq, task, render, retry) {
  try {
    const result = await task;
    if (seq !== ui.drawerSeq) return;
    $("drawerBody").replaceChildren(render(result));
    $("drawerBody").scrollTop = 0;
  } catch (error) {
    if (seq !== ui.drawerSeq || error.name === "AbortError") return;
    $("drawerBody").replaceChildren(hint(describe(error)), quiet("重试", retry));
  }
}
function showEvidence(trigger, query, offset = 0, replace = false) {
  const seq = openDrawer(trigger, "原位底账", "证据与固定原文", replace);
  const ids = query.ids ? [...new Set(query.ids.split(",").filter(Boolean))] : null;
  const end = offset + evidencePageSize;
  // 选编可以引用许多条证据，浏览器每次只发当页 ID。
  const params = new URLSearchParams(ids ? {ids: ids.slice(offset, end).join(",")} : {...query, offset});
  const move = n => showEvidence($("closeDrawerBtn"), query, n, true);
  return fillDrawer(seq, api("evidence?" + params, {slot: "drawer"}), data => {
    const sheet = node("div", "sheet-list");
    for (const ev of data.items) {
      const item = node("section", "ev-item");
      const status = ["撤回","更正"].includes(ev.kind) ? ev.kind : ev.relation || ev.kind;
      item.append(node("div", "ev-top", join(ev.source_date || ev.date, ev.origin),
        status && node("span", "ev-tag" + (["撤回","分歧","更正"].includes(status) ? " is-dispute" : ""), status)),
        node("h3", "ev-headline", ev.headline || ev.article_title));
      if (ev.headline) item.append(hint(ev.article_title));
      if (ev.legacy) item.append(hint("历史迁移原文 · 按归档题名及段号定位"));
      if (ev.claim) item.append(node("p", "ev-claim", ev.claim));
      if (ev.steps?.length) item.append(node("p", "ev-note", ev.steps.join("　")));
      if (ev.estimate) item.append(node("p", "ev-note", node("strong", "", "测算口径　"), ev.estimate));
      if (ev.to_verify) item.append(node("p", "ev-note", node("strong", "", "待核　"), ev.to_verify));
      const s = ev.scorecard;
      if (s) item.append(node("div", "scorecard", node("strong", "", "信源历史　"),
        join(`已核 ${s.total} 项`, `兑现 ${s.hits}`, s.partial && `部分兑现 ${s.partial}`,
          `未兑现或证伪 ${s.misses+s.invalidated}`, s.pending && `待验 ${s.pending}`,
          s.low_sample ? "样本不足 3 项" : s.rate != null && `命中率 ${s.rate}%`)));
      const raw = node("div", "passage-box");
      for (const part of ev.passage_window || []) raw.append(node("div",
        "passage-line" + (part.is_anchor ? " is-anchor" : ""), node("span", "passage-num", "¶ " + part.number), part.text));
      if (!raw.childElementCount) raw.append(hint("当前索引里没有这个原文窗口。"), ev.quote || "");
      const page = Number.isInteger(ev.page) && ev.page > 0 ? " · PDF 第 " + ev.page + " 页" : "";
      const actions = node("div", "ev-actions", node("strong", "ev-note", "固定原文 · 第 " + ev.evidence_number + " 段" + page));
      if (/^obsidian:\/\/open\?vault=[^&]+&file=[^&]+%23%5Ee\d+$/.test(ev.obsidian_uri)) {
        const open = node("a", "obsidian-link", "在 Obsidian 打开 ↗");
        open.href = ev.obsidian_uri;
        open.rel = "noreferrer noopener";
        actions.append(open);
      }
      if (ev.source_status === "changed") {
        item.append(hint("固定原文或段号无法核实。下方保留索引快照，请核对原件。"));
      }
      item.append(actions, raw);
      if (ev.also?.length) item.append(node("div", "ev-actions", hint("同篇佐证"),
        ...ev.also.map(r => quiet("第 " + r.number + " 段", b => showEvidence(b, {ids: r.id})))));
      sheet.append(item);
    }
    if (!data.items.length) sheet.append(hint("当前没有可用的原文记录。"));
    const next = ids ? (end < ids.length ? end : null) : data.next;
    sheet.append(pager(offset, next, evidencePageSize, move));
    return sheet;
  }, () => move(offset));
}
function calendar(trigger, highlight = "", offset = 0, replace = false) {
  const seq = openDrawer(trigger, "现实对账", "待兑现日历", replace);
  const move = n => calendar($("closeDrawerBtn"), highlight, n, true);
  return fillDrawer(seq, api("calendar?offset=" + offset, {slot: "drawer"}), data => {
    const list = node("div", "sheet-list");
    if (data.metrics.length) list.append(table({title: "本机快照", columns: ["指标","最新值","截至","来源"],
      rows: data.metrics.map(m => [m.label, m.latest_value + m.unit, m.asof_date, m.source])}));
    let lastMonth = "";
    for (const row of data.items) {
      if (row.month !== lastMonth || !row.month) {
        lastMonth = row.month;
        list.append(node("h3", "calendar-month", lastMonth || "日期待核"));
      }
      const entry = node("section", "ev-item", node("div", "ev-top", join(row.due_date, row.source_org),
        node("span", "ev-tag" + (["未兑现","证伪"].includes(row.status) ? " is-dispute" : ""), row.status)),
        node("h4", "ev-headline", row.thesis));
      if (row.type === "market_rotation") entry.append(hint("轮动观察 · 半衰期 " + row.half_life_days + " 天"));
      if (row.verify_metric) entry.append(node("p", "ev-note", node("strong", "",
        row.type === "market_rotation" ? "失效条件　" : "验证指标　"), row.verify_metric));
      if (row.note) entry.append(node("p", "ev-note", row.note));
      if (row.evidence_id) entry.append(quiet("查原文 ↗", b => showEvidence(b, {ids: row.evidence_id})));
      if (row.id === highlight) {
        entry.classList.add("is-flash");
        requestAnimationFrame(() => { if (entry.isConnected) entry.scrollIntoView({block: "center"}); });
      }
      list.append(entry);
    }
    if (!data.total) list.append(hint("还没有需要核对的预测或轮动信号。"));
    list.append(pager(offset, data.next, 40, move));
    return list;
  }, () => move(offset));
}

function editNote(kind, clause, container, original = null) {
  const suspense = kind === "suspense";
  const key = original?.note_id || (clause || "radar") + kind;
  if (ui.saving.has(key)) return tell("这条笔记正在保存，请稍候。");
  const draft = ui.drafts.get(key) || original || {};
  const conflict = original && draft.updated_at !== original.updated_at;
  const editor = node("form", "note-editor"), title = node("input"), terms = node("input");
  const body = node("textarea");
  title.value = draft.title || "";
  title.placeholder = "正在追踪的问题";
  title.maxLength = 180;
  title.required = suspense;
  terms.value = (draft.watch_terms || []).join(" ");
  terms.placeholder = "命中任一关键词即提醒，用空格分开";
  terms.maxLength = 200;
  body.value = draft.body || "";
  body.placeholder = suspense ? "补充判断与核验条件（可选）" : "写下本段批注";
  body.required = !suspense;
  body.maxLength = 8000;
  if (suspense) editor.append(node("label", "", "悬念", title), node("label", "", "关键词", terms));
  editor.append(node("label", "", suspense ? "补充" : "批注", body));
  function values() {
    return {...(original ? {note_id: original.note_id, updated_at: draft.updated_at} : {}),
      title: title.value, body: body.value, kind, target_clause_id: clause,
      watch_terms: terms.value.trim().split(/[\s，,、。]+/).filter(Boolean)};
  }
  function dismiss() {
    ui.drafts.delete(key);
    container.replaceChildren();
    container.closest(".entry-item")?.classList.remove("has-open-editor");
    if (radar.contains(container)) renderNotes();
    else container.closest(".entry-main")?.querySelector(".margin-tools button")?.focus({preventScroll: true});
  }
  const submit = node("button", "btn-primary-sm", "保存");
  submit.type = "submit";
  const feedback = node("span", "form-error");
  feedback.setAttribute("role", "status");
  const cancel = quiet("取消", dismiss);
  editor.append(feedback, node("div", "note-editor-bar", cancel, submit));
  function lock(active) {
    for (const field of [title, terms, body]) field.readOnly = active;
    cancel.disabled = active;
    submit.disabled = active;
  }
  if (conflict) {
    feedback.textContent = "存档已更新。请对照上方内容，复制要保留的草稿后取消，再编辑最新版本。";
    submit.disabled = true;
  }
  editor.addEventListener("input", () => ui.drafts.set(key, values()));
  editor.addEventListener("submit", async e => {
    e.preventDefault();
    if (submit.disabled || ui.saving.has(key)) return;
    const data = values();
    ui.saving.add(key);
    lock(true);
    submit.textContent = "保存中…";
    try {
      const saved = await api("notes", {data});
      ui.latest.get("notes")?.abort();
      ui.notes = [saved, ...ui.notes.filter(n => n.note_id !== saved.note_id)];
      ui.drafts.delete(key);
      const refresh = !radar.hidden && !radar.contains(editor) && !$("radarList").querySelector("form");
      if (container.contains(editor)) dismiss();
      if (refresh) renderNotes();
      updateInline();
      tell(suspense ? "已记入悬念本" : "批注已保存在本机");
    } catch (error) {
      lock(false);
      feedback.textContent = describe(error);
      if (error.message === "note_changed") {
        submit.disabled = true;
        feedback.textContent = "存档已更新。关闭后重新打开悬念本，再点编辑即可对照草稿。";
      }
      submit.textContent = "重试保存";
      if (!editor.isConnected || radar.hidden && radar.contains(editor)) tell(feedback.textContent);
    } finally {
      ui.saving.delete(key);
    }
  });
  container.replaceChildren(editor);
  container.closest(".entry-item")?.classList.add("has-open-editor");
  (suspense ? title : body).focus();
}
function renderInline(box) {
  box.replaceChildren();
  for (const note of ui.notes) {
    if (note.status !== "watching" || note.target_clause_id !== box.dataset.noteTarget) continue;
    box.append(node("div", "inline-note-row", node("span", "",
      note.kind === "suspense" ? "在盯　" + note.title : note.body),
      quiet("查看", b => openNotes(b, note.note_id))));
  }
}
function updateInline() {
  paper.querySelectorAll(".inline-notes").forEach(renderInline);
}
function setRadar(show) {
  radar.hidden = !show;
  $("openRadarBtn").setAttribute("aria-expanded", String(show));
  syncOverlay();
}
async function loadNotes() {
  if (ui.boot.daily.restricted) return;
  const result = await api("notes", {slot: "notes"});
  ui.notes = result.items;
  ui.noteNext = result.next;
  updateInline();
}
async function openNotes(trigger, focusId = null) {
  if (!radar.hidden) { setRadar(false); return; }
  closeOverlays(false);
  ui.radarTrigger = trigger;
  setRadar(true);
  $("radarList").replaceChildren(hint("正在读取…"));
  $("closeRadarBtn").focus({preventScroll: true});
  if (ui.boot.daily.restricted) {
    $("radarList").replaceChildren(hint("这次许可仅覆盖部分资料，个人悬念本已收起。"));
    return;
  }
  try {
    await loadNotes();
    if (radar.hidden) return;
    renderNotes();
    if (focusId) $("note-" + focusId)?.scrollIntoView({block: "center"});
  } catch (e) {
    if (e.name !== "AbortError") $("radarList").replaceChildren(hint(describe(e)));
  }
}
function renderNotes() {
  const list = $("radarList"), top = node("div");
  const add = quiet("＋ 记一条悬念", () => editNote("suspense", null, top));
  list.replaceChildren(add, top);
  for (const n of ui.notes) {
    const watching = n.status === "watching", suspense = n.kind === "suspense";
    const tag = !watching ? "已归档" : suspense ? "在盯" : "批注";
    const meta = join(tag, n.updated_at.slice(0, 10), n.column_id && "专栏 0" + n.column_id.slice(-1));
    const card = node("article", "radar-card", node("div", "radar-card-meta", meta));
    card.id = "note-" + n.note_id;
    if (suspense) card.append(node("h4", "ev-headline", n.title));
    if (n.body) card.append(node("p", "ev-note preserve", n.body));
    if (n.watch_terms.length) card.append(hint(n.watch_terms.join("　")));
    const actions = node("div", "note-actions"), editor = node("div");
    if (suspense) {
      const synth = node("input");
      synth.type = "checkbox";
      if (ui.boot.mode === "permitted") {
        card.append(node("label", "synthesis-option", synth,
          "将悬念标题和最多 8 条获准的证据摘要发送给 " + ui.boot.destination + " 合成特刊"));
      }
      const previous = quiet("读上次特刊", b => dive(b, n, false));
      previous.hidden = !n.has_dossier;
      actions.append(quiet("翻遍全库答这一题", async b => {
        await dive(b, n, true, synth.checked);
        previous.hidden = !n.has_dossier;
      }), previous);
    }
    if (n.target_clause_id) actions.append(quiet("回到原段", () => navigate(n.column_id, {target: n.target_clause_id})));
    actions.append(quiet("编辑", () => editNote(n.kind, n.target_clause_id, editor, n)),
      quiet(watching ? "归档" : "恢复", async b => {
        b.disabled = true;
        try {
          const saved = await api("notes", {data: {note_id: n.note_id, updated_at: n.updated_at,
            status: watching ? "archived" : "watching"}});
          ui.latest.get("notes")?.abort();
          ui.notes = ui.notes.map(item => item.note_id === n.note_id ? saved : item);
          renderNotes();
          updateInline();
          tell(watching ? "已归档，可在悬念本恢复" : "已恢复");
        } finally { b.disabled = false; }
      }));
    card.append(actions, editor);
    list.append(card);
  }
  if (!ui.notes.length) list.append(hint("从这里或专栏段落旁记下第一条悬念。"));
  if (ui.noteNext != null) list.append(quiet("查看更早的记录", async () => {
    const data = await api("notes?offset=" + ui.noteNext, {slot: "notes"});
    ui.noteNext = data.next;
    const shown = new Set(ui.notes.map(n => n.note_id));
    ui.notes.push(...data.items.filter(n => !shown.has(n.note_id)));
    renderNotes();
    updateInline();
  }));
}
function hitButton(hit) {
  const label = join(hit.type, hit.date, hit.relation);
  const text = node("span", "search-hit-top", node("span", "search-hit-title", hit.title),
    node("span", "search-hit-col", label));
  const company = (hit.companies || []).map(c => join(c.company, c.stage)).join("　");
  if (!hit.id && !hit.clause_id) {
    return node("div", "search-hit", text, node("span", "search-hit-snippet", hit.text),
      hit.viewpoint_id && hint("索引未记录有效原段。"));
  }
  return btn("search-hit", [text, node("span", "search-hit-snippet", hit.text),
    company && node("span", "search-hit-col", company)], b => {
      if (hit.id) return showEvidence(b, {ids: hit.id});
      if (hit.clause_id) return navigate(hit.clause_id.split(".")[0], {target: hit.clause_id});
    });
}
async function dive(trigger, n, refresh, synthesize = false, offset = 0, replace = false, edition = "") {
  const seq = openDrawer(trigger, "悬念本　/　证据特刊", n.title, replace);
  const url = "suspense/" + n.note_id + "/deep-dive";
  const params = new URLSearchParams({offset});
  if (edition) params.set("created_at", edition);
  const load = refresh ? api(url, {data: {synthesize, updated_at: n.updated_at}})
    : api(url + "?" + params, {slot: "drawer"});
  const retry = () => dive($("closeDrawerBtn"), n, refresh, false, 0, true);
  await fillDrawer(seq, load, data => {
    const move = page => dive($("closeDrawerBtn"), n, false, false, page, true, data.created_at);
    n.has_dossier = true;
    const body = node("div", "sheet-list", node("div", "ev-top", join(data.created_at.slice(0,10),
      data.articles + " 篇", data.total + " 处匹配")));
    if (data.synthesis) body.append(node("p", "ev-claim", data.synthesis.body_text),
      node("ul", "entry-bullets", data.synthesis.bullets.map(line => node("li", "", line))));
    else if (data.model !== "local_only") body.append(hint("本次未采用模型合成。保留下方本机检索结果。"));
    if (data.counterpoints?.length) {
      body.append(node("h3", "calendar-month", "分歧与待核"));
      for (const item of data.counterpoints.slice(0, 3)) body.append(node("p", "ev-note", item.detail));
    }
    const topics = (data.topics || []).filter(t => t.main_judgment || t.overview);
    if (topics.length) {
      const list = node("details", "receipt-details", node("summary", "", "相关母题与判断"));
      for (const t of topics) list.append(node("h4", "ev-headline", join(t.object, t.dimension)),
        node("p", "ev-note", t.main_judgment || t.overview));
      body.append(list);
    }
    if (data.companies?.length) body.append(node("details", "receipt-details",
      node("summary", "", "相关对象与证据阶段"), node("ul", "entry-bullets",
        data.companies.map(c => node("li", "", join(c.entity, c.stages.join(" / "), c.mentions + " 处"))))));
    body.append(node("h3", "calendar-month", "逐条核对"));
    if (!data.total) body.append(hint("还没有命中，试试更短的名称或关键词。"));
    for (const row of data.items) body.append(hitButton(row));
    body.append(pager(offset, data.next, 30, move));
    return body;
  }, retry);
}
let searchTimer;
function openSearch() {
  const origin = document.activeElement;
  closeOverlays(false);
  ui.searchOrigin = origin;
  searchBox.hidden = false;
  syncOverlay();
  $("globalSearchInput").focus();
  $("globalSearchInput").select();
  run(() => find());
}
function closeSearch(focus = true) {
  if (searchBox.hidden) return;
  searchBox.hidden = true;
  clearTimeout(searchTimer);
  ui.latest.get("search")?.abort();
  syncOverlay();
  if (focus) restoreFocus(ui.searchOrigin);
}
async function find(offset = 0) {
  const text = $("globalSearchInput").value.trim(), results = $("globalSearchResults");
  if (!text) {
    results.replaceChildren(hint("输入关键词，查专栏、母题、观点和固定原文。"));
    return;
  }
  results.replaceChildren(hint("正在检索…"));
  try {
    const data = await api("search?" + new URLSearchParams({q: text, offset}), {slot: "search"});
    if (text !== $("globalSearchInput").value.trim() || searchBox.hidden) return;
    results.replaceChildren(...data.items.map(hitButton), pager(offset, data.next, 25, find));
    results.scrollTop = 0;
    if (!data.items.length) results.replaceChildren(hint("没有匹配项。试试公司简称、原文词组或其他说法。"));
  } catch (e) {
    if (e.name !== "AbortError") results.replaceChildren(hint(describe(e)));
  }
}
function setMenu(open) {
  if (open) rail.classList.add("interactive-menu");
  rail.classList.toggle("is-open", open);
  $("mobileMenuBtn").setAttribute("aria-expanded", String(open));
  syncOverlay();
  if (open) $("navDailyBtn").focus({preventScroll: true});
}
function modal() {
  if (!searchBox.hidden) return searchBox;
  if (!radar.hidden) return radar;
  if (!drawer.hidden && overlay.matches) return drawer;
  if (small.matches && rail.classList.contains("is-open")) return rail;
  return null;
}
function syncOverlay() {
  const top = modal();
  $("scrim").hidden = !top || top === searchBox;
  for (const section of [rail, paperHead, drawer, document.querySelector(".mobile-bar"), $("returnPill")])
    section.inert = Boolean((top && top !== section) || (section === rail && small.matches && top !== rail));
  document.body.classList.toggle("modal-open", Boolean(top));
}
function closeOverlays(focus = true) {
  if (!radar.hidden) {
    setRadar(false);
    if (focus) restoreFocus(ui.radarTrigger);
  }
  if (rail.classList.contains("is-open")) {
    setMenu(false);
    if (focus) $("mobileMenuBtn").focus({preventScroll: true});
  }
  closeDrawer(focus);
  closeSearch(focus);
}
function preferences() {
  const html = document.documentElement;
  $("fontToggleLabel").textContent = html.dataset.font === "serif" ? "黑体" : "宋体";
  $("themeToggleLabel").textContent = html.dataset.theme === "dark" ? "纸白" : "夜读";
  $("themeToggleBtn").setAttribute("aria-pressed", String(html.dataset.theme === "dark"));
  $("fontToggleBtn").setAttribute("aria-pressed", String(html.dataset.font === "serif"));
}
function togglePref(key, value) {
  const anchor = [...paper.querySelectorAll(".entry-item:not([hidden])")].find(el => el.getBoundingClientRect().bottom > 50);
  const top = anchor?.getBoundingClientRect().top;
  document.documentElement.classList.add("changing-preference");
  document.documentElement.dataset[key] = value;
  try { localStorage.setItem("afr-" + key, value); } catch {}
  preferences();
  if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
  requestAnimationFrame(() => requestAnimationFrame(() => document.documentElement.classList.remove("changing-preference")));
}
function init() {
  try {
    for (const [key, value] of [["theme","dark"], ["font","serif"]])
      if (localStorage.getItem("afr-" + key) === value) document.documentElement.dataset[key] = value;
  } catch {}
  preferences();
  syncOverlay();
  $("mobileMenuBtn").onclick = () => setMenu(!rail.classList.contains("is-open"));
  $("mobileSearchBtn").onclick = $("openSearchBtn").onclick = openSearch;
  $("closeSearchBtn").onclick = () => closeSearch();
  $("globalSearchInput").oninput = e => {
    if (e.isComposing) return;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => run(() => find()), 90);
  };
  $("globalSearchInput").oncompositionend = () => run(() => find());
  $("globalSearchInput").onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === "ArrowDown") $("globalSearchResults").querySelector("button")?.focus();
    if (e.key === "Enter") { clearTimeout(searchTimer); run(() => find()); }
  };
  searchBox.onclick = e => { if (e.target === searchBox) closeSearch(); };
  $("scrim").onclick = () => drawer.hidden ? closeOverlays() : closeDrawer();
  $("navDailyBtn").onclick = () => run(() => selectRoute("daily"));
  $("themeToggleBtn").onclick = () => togglePref("theme", document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  $("fontToggleBtn").onclick = () => togglePref("font", document.documentElement.dataset.font === "serif" ? "editorial" : "serif");
  $("openRadarBtn").onclick = e => run(() => openNotes(e.target.closest("button")));
  $("closeRadarBtn").onclick = () => closeOverlays();
  $("calendarBtn").onclick = () => run(() => calendar($("calendarBtn")));
  $("closeDrawerBtn").onclick = () => closeDrawer();
  $("drawerBack").onclick = drawerBack;
  window.addEventListener("keydown", e => {
    if (e.isComposing) return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (searchBox.hidden) openSearch(); else closeSearch();
    } else if (e.key === "Escape") {
      if (!drawer.hidden) drawerBack(); else closeOverlays();
    } else if (e.key === "Tab" && modal()) {
      const focusable = [...modal().querySelectorAll("button:not(:disabled),input,textarea,a[href],summary,[tabindex='0']")]
        .filter(el => el.getClientRects().length);
      const end = e.shiftKey ? focusable[0] : focusable.at(-1);
      if (end && (document.activeElement === end || !modal().contains(document.activeElement))) {
        e.preventDefault();
        (e.shiftKey ? focusable.at(-1) : focusable[0]).focus();
      }
    }
  });
  small.addEventListener("change", () => {
    rail.classList.remove("interactive-menu");
    setMenu(false);
  });
  overlay.addEventListener("change", syncOverlay);
  history.scrollRestoration = "manual";
  window.addEventListener("popstate", e => {
    const route = e.state?.route || "daily";
    run(() => navigate(route, {restore: e.state || {route}, focus: ui.returnTo?.focus}));
  });
}
async function start() {
  try {
    ui.boot = await api("bootstrap", {slot: "navigation"});
    const wanted = location.hash.slice(1);
    const route = ui.boot.ready && ui.boot.columns.some(c => c.id === wanted) ? wanted : "daily";
    history.replaceState({route}, "", routeURL(route));
    await navigate(route, {start: true});
    run(loadNotes);
  } catch (error) {
    if (error.name !== "AbortError") paper.replaceChildren(hint(describe(error)), quiet("重试读取", start));
  }
}
init();
run(start);
