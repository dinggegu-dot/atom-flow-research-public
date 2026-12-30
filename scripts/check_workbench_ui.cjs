"use strict";

// 由 check_workbench_ui.py 分配端口。禁止访问非本次测试地址或复用个人浏览器资料。
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const ports = JSON.parse(process.argv[2]);
for (const host of Object.values(ports)) assert.match(host, /^http:\/\/127\.0\.0\.1:\d+$/);

async function checks(p, context) {
  p.setDefaultTimeout(6000);
  const go = async (key, hash = "") => {
    await p.goto(ports[key] + "/" + hash);
    await p.waitForSelector("h1");
    await p.waitForSelector("#readingStage:not([aria-busy])");
  };
  const click = s => p.locator(s).first().click();
  const wait = s => p.locator(s).first().waitFor();
  const byText = label => p.getByText(label, {exact: true}).first().click();
  const resize = (width, height) => p.setViewportSize({width, height});
  const noOverflow = async label => {
    const excess = await p.evaluate(() => {
      const candidates = document.querySelectorAll(".reading-stage,.entry-prose,.lens-strip,.rail-foot,.sheet-head");
      return [document.documentElement, ...candidates].filter(el => el.clientWidth &&
        el.scrollWidth > el.clientWidth + 1).map(el => el.className || el.tagName);
    });
    assert.deepEqual(excess, [], label);
  };

  // 只统计本次独立 Chrome 的渲染进程。浏览器空白页已有的 RSS 和页面堆分开报告。
  const browserSession = await context.browser().newBrowserCDPSession();
  const cdp = await context.newCDPSession(p);
  const heap = async label => {
    const h = await cdp.send("Runtime.getHeapUsage");
    const {processInfo} = await browserSession.send("SystemInfo.getProcessInfo");
    const ids = processInfo.filter(r => r.type === "renderer").map(r => r.id);
    const rendererRssKiB = {};
    if (ids.length && ["darwin", "linux"].includes(process.platform)) {
      const rows = execFileSync("ps", ["-o", "pid=,rss=", "-p", ids.join(",")], {encoding: "utf8"});
      for (const row of rows.trim().split("\n")) {
        const [pid, rss] = row.trim().split(/\s+/).map(Number);
        if (ids.includes(pid)) rendererRssKiB[pid] = rss;
      }
    }
    console.log(label, JSON.stringify({jsHeapBytes: h.usedSize, embedderHeapBytes: h.embedderHeapUsedSize,
      rendererRssKiB, ...await cdp.send("Memory.getDOMCounters")}));
    assert(h.usedSize + (h.embedderHeapUsedSize || 0) < 50000000);
  };
  await heap("空白页");
  await go("many", "#col1");
  await wait(".depth-toggle");
  const bs = await p.evaluate(async () => {
    const body = await (await fetch("/api/bootstrap")).text();
    return {articles: JSON.parse(body).coverage.articles, bytes: new TextEncoder().encode(body).length};
  });
  console.log("bootstrap", bs);
  assert.equal(bs.articles, 10000);
  assert(bs.bytes < 200000);
  await heap("大库首屏");
  await click(".depth-toggle");
  await wait(".timeline-row");
  for (let i = 0; i < 5; i++) {
    await byText("下一页 →");
    await p.getByText("第 " + (i + 2) + " 页", {exact: true}).waitFor();
  }
  await noOverflow("万篇");
  await heap("连续分页");
  await p.keyboard.press("Meta+k");
  await wait(".search-input");
  await p.locator(".search-input").fill("试验机柜");
  await wait(".search-hit");
  await heap("大库检索");
  await p.keyboard.press("Escape");
  await click(".depth-toggle");
  await click('[data-route="col3"]');
  await p.waitForFunction(() => document.querySelector("h1")?.innerText === "宏观与市场");
  await click('[data-route="col1"]');
  await p.waitForFunction(() => document.querySelector("h1")?.innerText === "技术与产业落地");
  await cdp.send("HeapProfiler.collectGarbage");
  await heap("切栏并回收后");
  await cdp.detach();
  await browserSession.detach();

  await go("empty");
  assert.equal(await p.locator(".rail-col-btn:disabled").count(), 5);
  await noOverflow("空库");
  await go("single", "#col1");
  await click(".cite-mark");
  await wait(".passage-line.is-anchor");
  assert.equal(await p.locator(".passage-line").count(), 5);
  await p.getByText("固定原文 · 第 3 段 · PDF 第 42 页", {exact: true}).waitFor();
  await byText("第 5 段");
  await p.waitForFunction(() => document.querySelector(".passage-line.is-anchor")?.innerText.includes("¶ 5"));
  await p.getByText("固定原文 · 第 5 段 · PDF 第 43 页", {exact: true}).waitFor();
  await p.keyboard.press("Escape");
  await wait(".passage-line.is-anchor");
  await p.keyboard.press("Escape");
  await click(".mark-read");
  await wait(".mark-read:disabled");
  await click("[data-lens=changes]");
  await wait("#emptyLens:not([hidden])");
  await click("[data-lens=all]");
  await p.keyboard.press("Meta+k");
  await wait(".search-input");
  await p.locator(".search-input").fill("无关词");
  await p.locator(".search-input").fill("云沚");
  await click(".search-hit");

  await go("v2", "#col1");
  assert.equal(await p.locator(".entry-prose img").count(), 0);
  assert.match(await p.locator(".entry-prose").first().innerText(), /onerror/);
  assert.equal(await p.locator(".book-table").count(), 2);
  await click(".topics-map-btn[aria-controls=topicsPanel]");
  await wait(".topic-map-row");
  assert.doesNotMatch(await p.locator(".topic-map-row").first().innerText(), /undefined/);
  await click("[data-route=col3]");
  await p.waitForFunction(() => document.querySelector(".entry-prose")?.textContent.startsWith("AAAA"));
  for (const width of [320, 1024]) {
    await resize(width, 640);
    await noOverflow("长词 " + width);
  }

  await go("rich", "#col1");
  for (let i = 0; i < 3; i++) {
    await click(".depth-toggle");
    await click(".depth-toggle");
  }
  await click(".depth-toggle");
  await wait(".timeline-row");
  assert.equal(await p.locator(".timeline-row").count(), 30);
  await byText("下一页 →");
  await p.waitForFunction(() => document.querySelectorAll(".timeline-row").length === 22);
  await noOverflow("第二页");
  await click(".cross-link");
  await click(".return-link");
  await wait(".timeline-row");
  assert.equal(await p.locator(".timeline-row").count(), 22);
  await byText("← 上一页");
  await p.waitForFunction(() => document.querySelectorAll(".timeline-row").length === 30);
  await click(".depth-toggle");

  await go("contrast", "#col1");
  await click("[data-lens=changes]");
  await byText("对照旧版");
  assert.equal(await p.locator(".entry-prose del").first().textContent(), "18");
  assert.match(await p.locator(".entry-prose ins").first().textContent(), /12/);
  await byText("收起对照");
  assert.equal(await p.locator(".entry-prose del").count(), 0);
  await byText("对照旧版");
  await click(".depth-toggle");
  await wait(".timeline-row");
  await click(".cross-link");
  await wait(".return-pill");
  assert(p.url().endsWith("#col4"));
  await click(".return-link");
  await wait(".timeline-row");
  assert.equal(await p.locator("[data-lens=changes]").getAttribute("aria-pressed"), "true");
  assert(await p.locator("ins").count() > 0);
  await click(".cite-mark");
  await wait(".obsidian-link");
  await noOverflow("原文抽屉");
  await p.keyboard.press("Escape");
  await byText("批注");
  const noteText = "合成批注 <img src=x onerror=alert(1)>";
  await p.locator(".note-editor textarea").fill(noteText);
  await click(".note-editor .btn-primary-sm");
  await p.getByText(noteText).first().waitFor();
  assert.equal(await p.locator(".inline-notes img").count(), 0);
  await resize(390, 844);
  await noOverflow("窄屏");
  await click("#mobileMenuBtn");
  await click("#themeToggleBtn");
  assert.equal(await p.locator("html").getAttribute("data-theme"), "dark");
  await click("#themeToggleBtn");
  assert.equal(await p.locator("html").getAttribute("data-theme"), "light");
  await click("#themeToggleBtn");
  await click("#fontToggleBtn");
  await p.keyboard.press("Escape");
  await noOverflow("夜读");
  assert.equal(await p.locator("html").getAttribute("data-theme"), "dark");
  await click("#mobileMenuBtn");
  await click("#calendarBtn");
  await wait(".calendar-month");
  assert.match(await p.locator(".sheet-list").innerText(), /轮动观察/);
  await byText("查原文 ↗");
  await wait(".passage-line");
  await p.keyboard.press("Escape");
  await wait(".calendar-month");
  await p.keyboard.press("Escape");
  await p.emulateMedia({reducedMotion: "reduce"});
  await click("#mobileMenuBtn");
  await click("#openRadarBtn");
  await wait(".radar-card");
  await byText("翻遍全库答这一题");
  await wait(".sheet-list");
  await noOverflow("特刊");
  await click(".search-hit");
  await wait(".passage-line");
  await p.keyboard.press("Escape");
  await wait(".search-hit");
  await p.keyboard.press("Escape");
  await wait("#radarPopover");
  await p.keyboard.press("Escape");
  await resize(1365, 820);
  await click("[data-route=col2]");
  await click("[data-route=col3]");
  await click("[data-route=col4]");
  await p.waitForFunction(() => document.querySelector("h1")?.innerText === "企业经营与资本");

  const failures = [];
  const audit = async (label, fn) => {
    try {
      await fn();
      console.log("反向验收通过", label);
    } catch (error) {
      failures.push(label + "\n" + error.message);
    }
  };
  p.setDefaultTimeout(3000);
  await audit("从检索查原文后返回原结果", async () => {
    await go("single", "#col1");
    await p.keyboard.press("Meta+k");
    await p.locator(".search-input").fill("云沚");
    const event = p.locator(".search-hit").filter({hasText: "事件"}).first();
    const text = await event.innerText();
    await event.click();
    await wait(".passage-line.is-anchor");
    await p.keyboard.press("Escape");
    assert(await p.locator("#searchModal").isVisible());
    assert.equal(await p.locator(".search-input").inputValue(), "云沚");
    assert.equal(await p.locator(":focus").innerText(), text);
    await p.keyboard.press("Escape");
  });
  await audit("保存中不丢草稿，旧草稿不能覆盖另一窗口已保存的内容", async () => {
    await go("contrast", "#col1");
    await click("#openRadarBtn");
    await byText("＋ 记一条悬念");
    const form = p.locator("#radarList .note-editor");
    const url = ports.contrast + "/api/notes";
    await form.locator("input").first().fill("合成核对题");
    let release, started;
    const gate = new Promise(resolve => { release = resolve; });
    const issued = new Promise(resolve => { started = resolve; });
    await p.route(url, async route => {
      if (route.request().method() !== "POST") return route.continue();
      started();
      await gate;
      await route.continue();
    });
    try {
      await form.locator("[type=submit]").click();
      await issued;
      assert.equal(await form.locator("textarea").isEditable(), false);
      assert.equal(await form.getByText("取消").isDisabled(), true);
    } finally { release(); }
    const card = p.locator(".radar-card").filter({hasText: "合成核对题"});
    await card.waitFor();
    await p.unroute(url);
    await card.getByText("编辑").click();
    await form.locator("textarea").fill("本页未提交");
    await click("#closeRadarBtn");
    const stored = (await (await context.request.get(url)).json()).items.find(n => n.title === "合成核对题");
    const reply = await context.request.post(url, {
      headers: {"X-AFR-Local": "1", Origin: ports.contrast},
      data: {note_id: stored.note_id, updated_at: stored.updated_at, body: "另一窗口已更新"}
    });
    assert.equal(reply.status(), 200);
    await click("#openRadarBtn");
    await card.getByText("编辑").click();
    assert.equal(await form.locator("textarea").inputValue(), "本页未提交");
    assert.equal(await form.locator("[type=submit]").isDisabled(), true);
    assert.match(await form.innerText(), /已更新/);
    await form.getByRole("button", {name: "取消"}).click();
    assert.match(await card.innerText(), /另一窗口已更新/);
    await card.getByText("归档").click();
    await card.getByText("恢复").waitFor();
    await click("#closeRadarBtn");
  });
  await audit("从悬念特刊返回原操作", async () => {
    await go("contrast", "#col1");
    await click("#openRadarBtn");
    await byText("翻遍全库答这一题");
    await wait(".search-hit");
    await p.keyboard.press("Escape");
    assert(await p.locator("#radarPopover").isVisible());
    assert.equal(await p.locator(":focus").innerText(), "翻遍全库答这一题");
    await p.keyboard.press("Escape");
  });
  await audit("切栏等待期间可以折返且不留下空历史", async () => {
    await go("v2", "#col1");
    const initialLength = await p.evaluate(() => history.length);
    let release, started;
    const gate = new Promise(resolve => { release = resolve; });
    const issued = new Promise(resolve => { started = resolve; });
    const url = ports.v2 + "/api/columns/col2";
    await p.route(url, async route => {
      started();
      await gate;
      await route.continue().catch(() => {});
    });
    try {
      await click("[data-route=col2]");
      await issued;
      await click("[data-route=col1]");
      await wait("#readingStage:not([aria-busy])");
      assert(p.url().endsWith("#col1"));
      assert.equal(await p.evaluate(() => history.length), initialLength);
    } finally {
      release();
      await p.unroute(url);
    }
  });
  await audit("总编刊 34 条引用可翻至最后一页", async () => {
    await go("v2");
    await byText("34证");
    await wait(".ev-item");
    assert.equal(await p.locator(".ev-item").count(), 8);
    for (let n = 2; n <= 5; n++) {
      await byText("下一页 →");
      await p.getByText("第 " + n + " 页", {exact: true}).waitFor();
    }
    assert.equal(await p.locator(".ev-item").count(), 2);
    assert.match(await p.locator(".ev-item").last().innerText(), /合成机柜试验63/);
  });
  await audit("历史迁移稿检索、底账与 Obsidian 段号一致", async () => {
    await go("legacy");
    await p.keyboard.press("Meta+k");
    await p.locator(".search-input").fill("月桥试验");
    await p.locator(".search-hit").filter({hasText: "历史原文"}).first().click();
    await p.getByText("历史迁移原文 · 按归档题名及段号定位").waitFor();
    assert.match(await p.locator(".passage-line.is-anchor").innerText(), /月桥试验/);
    const uri = new URL(await p.locator(".obsidian-link").getAttribute("href"));
    assert.equal(uri.protocol, "obsidian:");
    assert.equal(uri.searchParams.get("file"), "资料档案/综合研究/合成旧稿 · 01234567/固定原文.md#^e1");
  });
  assert.deepEqual(failures, []);
}

async function main() {
  const server = await chromium.launchServer({channel: "chrome", headless: true, chromiumSandbox: true,
    args: ["--disable-background-networking", "--no-default-browser-check"]});
  const pid = server.process().pid;
  console.log("Chrome", pid);
  try {
    const browser = await chromium.connect(server.wsEndpoint());
    const context = await browser.newContext({viewport: {width: 1440, height: 940}, locale: "zh-CN"});
    const p = await context.newPage();
    const errors = [];
    p.on("pageerror", error => errors.push(String(error)));
    p.on("console", msg => { if (msg.type() === "error") errors.push(msg.text()); });
    p.on("response", r => { if (r.status() >= 400) errors.push(String(r.status())); });
    await context.route("**/*", route => Object.values(ports).some(u => route.request().url().startsWith(u + "/"))
      ? route.continue() : route.abort());
    await checks(p, context);
    await context.close();
    await browser.close();
    assert.deepEqual(errors, []);
    console.log("阅读台交互通过，零 JS 错误。");
  } finally {
    await server.close();
    console.log("已关闭测试 Chrome", pid);
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
