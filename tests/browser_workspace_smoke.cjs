// Run with node tests/browser_workspace_smoke.cjs after starting workspace_browser_server.py.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const fs = require("node:fs");
const url = "http://127.0.0.1:18762/";
const dir = "output/playwright/workspace";

async function checkModeContrast(page, selector) {
  const ratio = await page.locator(selector).evaluate(select => {
    function luminance(color) {
      const [r, g, b] = color.match(/\d+/g).slice(0, 3).map(value => {
        const c = Number(value) / 255;
        return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    }
    const { color, backgroundColor } = getComputedStyle(select);
    const [lo, hi] = [luminance(color), luminance(backgroundColor)].sort((a, b) => a - b);
    return (hi + 0.05) / (lo + 0.05);
  });
  assert.ok(ratio >= 4.5, selector + " contrast " + ratio);
}

async function check(browser) {
  fs.mkdirSync(dir, {recursive: true});
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(() => localStorage.setItem("videoinsight_client_id", "workspace-preview"));
  await page.goto(url);
  const row = page.locator(".queue-task-row").first();
  await row.waitFor();
  // Exercise the extra controls visible to signed-in users without needing a session.
  await page.evaluate(() => {
    document.querySelector("#accountSecurity").hidden = false;
    document.querySelector("#accountLogout").hidden = false;
  });
  const issues = [];
  async function verify(ok, message) {
    if (!await ok) issues.push(message);
  }
  for (const width of [1440, 768, 390, 320]) {
    await page.setViewportSize({width, height: width < 600 ? 844 : 900});
    await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    const result = await page.evaluate(() => ({
      first: Math.round(document.querySelector(".queue-task-row").getBoundingClientRect().top),
      overflow: document.documentElement.scrollWidth - innerWidth,
      filterOverflow: document.querySelector("#queueFilters").scrollWidth - document.querySelector("#queueFilters").clientWidth,
    }));
    console.log(width, result);
    await verify(result.first < (width < 600 ? 770 : 690), width + " first task below fold");
    await verify(result.overflow <= 1 && result.filterOverflow <= 1, width + " horizontal overflow");
    await checkModeContrast(page, "#linkMode");
    const reason = page.locator(".queue-task-row[data-status=failed] .queue-error-reason").first();
    assert.match(await reason.innerText(), /转写服务未配置/);
    assert.ok(await reason.evaluate(el => el.clientWidth > 0 && el.scrollWidth <= el.clientWidth + 1 &&
      el.clientHeight > 0 && el.scrollHeight <= el.clientHeight + 1), width + " clipped retry reason");
    await page.screenshot({animations: "disabled", path: dir + "/home-" + width + ".png"});
  }
  await page.setViewportSize({width: 1440, height: 900});
  await page.click("#workspaceFileTab");
  await checkModeContrast(page, "#uploadMode");
  assert.equal(await page.getAttribute("#workspaceFileTab", "aria-selected"), "true");
  assert.ok(await page.locator("#videoUrl").isHidden());
  await page.press("#workspaceFileTab", "Home");
  assert.ok(await page.locator("#videoUrl").isVisible());
  await page.locator(".queue-asr-retry").focus();
  await page.waitForResponse(r => r.url().includes("/queue?"));
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  await verify(page.evaluate(() => document.activeElement.matches(".queue-asr-retry")), "refresh moved focus");
  await page.locator("nav [href='#settings']").click();
  await page.waitForSelector("body[data-panel=settings]");
  await page.locator(".history-mini-item").filter({hasText:"城市漫步"}).click();
  await page.waitForURL("**/view/*");
  await page.waitForFunction(() => !document.body.dataset.detailLoading);
  await verify(page.locator("#taskDetailHeader").isVisible(), "history opened behind settings");
  await page.locator("#queueHomeLink").click();
  await page.locator("[data-queue-filter=succeeded]").click();
  await page.fill("#queueSearch", "城市漫步");
  assert.equal(await page.locator(".queue-task-row").count(), 1);
  await page.locator(".queue-task-link").click();
  await page.waitForSelector("#readerContent");
  await page.screenshot({animations: "disabled", path: dir + "/detail.png"});
  await page.locator("#backToQueue").click();
  await verify(page.evaluate(() => document.querySelector("#queueDashboard").getBoundingClientRect().top < 80), "return to library scrolled to import form");
  assert.equal(await page.inputValue("#queueSearch"), "城市漫步");
  await page.fill("#queueSearch", "");
  await page.locator("#queueNext").click();
  assert.equal(await page.textContent("#queuePageNumber"), "2 / 2");
  await page.locator("#queuePrevious").click();
  const first = "https://www.bilibili.com/video/BV12x411c7mD";
  const second = "https://www.bilibili.com/video/BV13x411c7mD";
  await page.fill("#videoUrl", first);
  await page.waitForFunction(url => document.querySelector("#linkPreviewUrl").textContent === url, first);
  await page.fill("#linkLabel", "旧链接标签");
  await page.locator("#linkRealRow .switch-label").click();
  // Inspect the payload without scheduling a real job in this regression check.
  await page.route("**/analyze", route => route.fulfill({status: 409, json: {detail:"测试中止提交"}}));
  const sent = page.waitForRequest(req => req.url().endsWith("/analyze"));
  await page.fill("#videoUrl", second);
  await page.press("#videoUrl", "Enter");
  const payload = (await sent).postDataJSON();
  assert.equal(payload.use_mock, true);
  await verify(payload.url === second && !payload.label, "rapid edit submitted a stale link or label");
  await page.unroute("**/analyze");
  await page.fill("#videoUrl", "");
  await page.locator("#toggleTranscriptSearch").click();
  await page.fill("#libraryTranscriptQuery", "用户访谈");
  await page.press("#libraryTranscriptQuery", "Enter");
  await page.waitForSelector("#libraryTranscriptResults li");
  await page.locator("#toggleTranscriptSearch").click();
  await page.setViewportSize({width:390, height:844});
  await page.fill("#videoUrl", "https://example.com/draft");
  if (await page.locator("#workspaceLinkTab").isVisible()) {
    await page.press("#workspaceLinkTab", "ArrowRight");
    assert.ok(await page.locator("#uploadMode").isVisible());
    await checkModeContrast(page, "#uploadMode");
    await page.setInputFiles("#mediaFile", {name:"test.srt", mimeType:"text/plain", buffer:Buffer.from("1\n00:00:00,000 --> 00:00:01,000\n字幕测试")});
    await page.press("#workspaceFileTab", "ArrowLeft");
    assert.equal(await page.inputValue("#videoUrl"), "https://example.com/draft");
    await page.press("#workspaceLinkTab", "End");
    assert.equal(await page.textContent("#fileName"), "test.srt");
  } else issues.push("no mobile import tabs");
  await page.click("#themeToggle");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
  await checkModeContrast(page, "#uploadMode");
  await page.screenshot({animations: "disabled", path: dir + "/dark-phone.png"});
  await page.goto(url + "view/missing-task");
  await page.waitForSelector("#taskDetailNotice");
  await verify(page.locator("#readerContent").isHidden(), "missing task still shows reader");
  // Real loopback upload and transcript reading. SRT bypasses ASR and does not need a model.
  const upload = await browser.newPage({viewport: {width: 390, height: 844}});
  upload.setDefaultTimeout(12000);
  upload.on("pageerror", error => errors.push(error.message));
  await upload.goto(url);
  await upload.waitForSelector("#queueTaskList .queue-empty");
  await upload.click("#workspaceFileTab");
  await upload.selectOption("#uploadMode", "transcript");
  await upload.setInputFiles("#mediaFile", {name:"实测字幕.srt", mimeType:"text/plain",
    buffer: Buffer.from("1\n00:00:00,000 --> 00:00:02,000\n工作台字幕回归测试\n")});
  const complete = upload.waitForResponse(r => r.url().endsWith("/complete"));
  await upload.click("#uploadSubmit");
  const response = await complete;
  assert.ok(response.ok(), await response.text());
  const {task_id} = await response.json();
  const selector = '.queue-task-row[data-task-id="' + task_id + '"]';
  await upload.locator(selector + '[data-status=succeeded]').waitFor();
  await upload.locator(selector + " a.queue-task-link").click();
  await upload.click('[data-target="transcriptOutput"]');
  await upload.waitForFunction(() => document.querySelector("#transcriptOutput").textContent.includes("工作台字幕回归测试"));
  await upload.screenshot({path: dir + "/transcript.png", animations: "disabled"});
  await upload.click("#readerChatTab");
  await upload.waitForSelector("#agent");
  await upload.fill("#chatInput", "第一行");
  await upload.press("#chatInput", "Shift+Enter");
  assert.equal(await upload.inputValue("#chatInput"), "第一行\n");
  await upload.press("#chatInput", "Enter");
  await upload.waitForSelector("#settings");
  await upload.goBack();
  await upload.waitForSelector("#readerContent");
  await upload.click("#backToQueue");
  await upload.locator(selector).waitFor();
  assert.equal(await upload.locator(".queue-task-row").count(), 1);
  console.log("Loopback SRT upload, reading, chat and settings return passed");
  assert.deepEqual(errors, []);
  assert.deepEqual(issues, []);
}
(async () => {
  const browser = await chromium.launch();
  try { await check(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
