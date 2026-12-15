const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { createHash } = require("node:crypto");
const { ResumableUploader } = require("../web/resumable-upload.js");

const KEY = "videoinsight_llm_config";
const CLIENT = "videoinsight_client_id";
const ACCOUNT_A = { authenticated: true, is_admin: false, account_id: "account:a", username: "a@example.test" };
const ACCOUNT_B = { authenticated: true, is_admin: false, account_id: "account:b", username: "b@example.test" };
const config = (apiKey) => JSON.stringify({ provider: "custom", baseUrl: "https://example.test/v1",
  protocol: "chat_completions", model: "test-model", apiKey });
const source = (file) => fs.readFileSync("web/" + file, "utf8");
const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const sha = (text) => createHash("sha256").update(text).digest("hex");

function page({ records = new Map(), account, storageFailure, handler = () => null, comments = false, accountModels = new Map() } = {}) {
  const requests = [];
  const storageReads = [];
  const navigations = [];
  const details = [];
  let queueOptions;
  const nodes = new Map();
  const listeners = {};
  const timers = new Map();
  let sequence = 0;

  function element() {
    return {
      listeners: {}, value: "", innerHTML: "", textContent: "", hidden: true, isConnected: true,
      style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener(event, fn) { this.listeners[event] = fn; },
      querySelector: () => null, querySelectorAll: () => [], setAttribute() {}, removeAttribute() {}, load() {}, focus() {}, scrollIntoView() {},
      closest() { return null; },
      children: [],
      get selectedOptions() { return this.children.filter(child => child.value === this.value); },
      appendChild(child) { child.parentElement = this; this.children.push(child); },
      append(...children) { for (const child of children) this.appendChild(child); },
      replaceChildren(...children) { this.children = children; },
    };
  }
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  }
  const document = {
    getElementById: node,
    querySelector: (selector) => selector.startsWith("#") ? node(selector.slice(1)) : null,
    querySelectorAll: () => [],
    createElement: element, addEventListener() {},
    documentElement: element(), body: element(), cookie: "",
  };
  let randomCalls = 0;
  const math = Object.create(Math);
  math.random = () => (++randomCalls) / 1000;

  const context = vm.createContext({
    document, console, Response, Headers, AbortController, URL, URLSearchParams, TextDecoder, Math: math,
    CommentUtils: {}, setInterval(fn) { this.commentPoll = fn; },
    localStorage: {
      getItem(key) {
        storageReads.push(key);
        if (storageFailure === "getItem") throw Error("storage read disabled");
        return records.get(key) ?? null;
      },
      setItem(key, value) {
        if (storageFailure === "setItem") throw Error("storage write disabled");
        records.set(key, value);
      },
      removeItem(key) { records.delete(key); },
    },
    location: {
      pathname: "/", search: "", replace: (url) => navigations.push(url),
      reload: () => navigations.push("reload"),
    },
    alert() {},
    matchMedia() { return { matches: false, addEventListener() {} }; },
    addEventListener(event, fn) { (listeners[event] ||= []).push(fn); },
    setTimeout(fn) { timers.set(++sequence, fn); return sequence; },
    clearTimeout(id) { timers.delete(id); },
    fetch: async (path, options = {}) => {
      const headers = new Headers(options.headers || {});
      requests.push({ path, headers, body: options.body, method: options.method || "GET" });
      const custom = handler(path, options);
      if (custom) return custom;
      if (path === "/health") return json({ login_required: Boolean(account), mock_mode: false });
      if (path === "/auth/me") return json(account);
      const fallback = { configured: true, provider: "deepseek", base_url: "https://api.deepseek.com/v1", model: "server-model", protocol: "chat_completions", credential_saved: false, source: "server", sync_scope: account ? "account" : "browser" };
      if (path === "/config") return json({ llm: accountModels.get(account?.account_id || "browser") || fallback });
      if (path === "/llm/settings") {
        const owner = account?.account_id || "browser";
        if (options.method === "PUT") {
          const body = JSON.parse(options.body);
          accountModels.set(owner, { configured: true, provider: body.provider, base_url: body.base_url, model: body.model, protocol: body.protocol, credential_saved: true, source: "account", sync_scope: account ? "account" : "browser" });
        }
        if (options.method === "DELETE") accountModels.delete(owner);
        return json(accountModels.get(owner) || fallback);
      }
      if (path === "/llm/models") return json({ models: [{ id: "listed-model", name: "Listed Model" }], endpoint: "https://api.deepseek.com/v1/models", has_more: false });
      if (path === "/auth/logout" || path === "/cookies/platforms" || path === "/llm/test") return json({});
      if (path === "/analyze") return json({ task_id: "submitted" });
      if (path.startsWith("/comment-api/")) return json([]);
      if (path.endsWith("/chat/stream")) return new Response(
        'event: delta\ndata: {"text":"answer"}\n\nevent: done\ndata: {}\n\n', { headers: { "Content-Type": "text/event-stream" } },
      );
      throw Error("Unexpected request " + path);
    },
    VideoQueue: { create: (options) => { queueOptions=options; return { prepare() {}, start() {}, onSubmitted() {}, notify() {}, onTask() {}, showDetail(id) {details.push(id);} }; } },
  });
  context.window = context;
  // Keep the actual uploader, with the VM's storage at its browser boundary.
  context.ResumableUpload = { ResumableUploader: class extends ResumableUploader {
    constructor(options) { super({ ...options, storage: context.localStorage }); }
  } };
  const identityScript = "client-identity.js";
  vm.runInContext(source("asr-settings.js"), context);
  if (fs.existsSync("web/" + identityScript)) vm.runInContext(source(identityScript), context);
  let ready;
  if (comments) {
    vm.runInContext(source("comments.js"), context);
  } else {
    const entry = "  boot();";
    const app = source("app.js");
    assert.ok(app.includes(entry));
    vm.runInContext(app.replace(entry, [
      "  window.testApi = { startLinkAnalysis, sendChat, submitUpload, startPolling, state, retryAsrChoice, retryPendingCookieTask, regenerateCurrentTask, applyTask };",
      "  window.ready = boot();",
    ].join("\n")), context);
    ready = context.ready;
  }
  return { node, requests, storageReads, navigations, listeners, context, ready, details, retryTask(...args) {return queueOptions.retry(...args);} };
}

test("the workspace reports an unreachable comment service without probing the model on load", async () => {
  const browser = page({ handler: (path) => {
    if (path === "/health") return json({login_required:false, mock_mode:false, comment_source:"mediacrawler-service"});
    if (path === "/comment-api/health") return json({detail:"评论服务暂时不可用"}, 503);
    return null;
  } });
  await browser.ready;
  assert.match(browser.node("commentDependency").textContent, /不可用/);
  assert.match(browser.node("modelDependency").textContent, /待验证/);
  assert.equal(browser.requests.some(({path}) => path === "/llm/test"), false);
});

test("an explicit workspace check reports the active model's billing failure", async () => {
  const browser = page({ handler: (path) => {
    if (path === "/llm/test") return json({ok:false, error:"DeepSeek 账户余额不足"});
    return null;
  } });
  await browser.ready;
  await browser.node("modelDependencyTest").listeners.click();
  assert.match(browser.node("modelDependency").textContent, /余额不足/);
  assert.equal(browser.requests.filter(({path}) => path === "/llm/test").length, 1);
});

test("model source can switch to the server while the account configuration stays saved", async () => {
  const browser = page({ handler: (path, options) => {
    const config = { configured:true, provider:"deepseek", model:"saved-model", source:"account",
      account_profile_saved:true, server_default_configured:true, credential_saved:true };
    if (path === "/config") return json({llm:config});
    if (path === "/llm/source") {
      assert.equal(JSON.parse(options.body).source, "server");
      return json({...config, provider:"groq", model:"server-model", source:"server", credential_saved:false});
    }
    return null;
  } });
  await browser.ready;
  await browser.node("switchModelSource").listeners.click();
  assert.match(browser.node("modelDependency").textContent, /server-model/);
  assert.match(browser.node("switchModelSource").textContent, /账号模型/);
  assert.equal(browser.requests.some(({method}) => method === "DELETE"), false);
});

test('regeneration navigates through the detail router and queue retries use the snapshot endpoint',async()=>{
  const app=page({handler:(path)=>path.endsWith('/regenerate')?json({task_id:'generated'}):null});
  await app.ready;
  const task={task_id:'source',status:'succeeded',request:{url:'https://example.test/video',mode:'summary'},result:{transcript:'complete'}};
  app.context.testApi.state.currentTask=task;
  app.node('regenerateMode').value='summary';
  await app.context.testApi.regenerateCurrentTask();
  assert.ok(app.details.includes('generated'),'new detail URL must be opened');
  await app.retryTask({task_id:'failed-generation',status:'failed',request:{url:'regenerate://source',mode:'summary'}});
  assert.ok(app.requests.some(r=>r.path==='/tasks/failed-generation/regenerate'));
  assert.ok(!app.requests.some(r=>r.path==='/analyze'&&JSON.parse(r.body).url.startsWith('regenerate://')));
});

test('regeneration detail uses a user-facing source and truthful running stage',async()=>{
  const app=page();await app.ready;
  const task={task_id:'generated',status:'running',request:{url:'regenerate://source',mode:'summary'}};
  const state=app.context.testApi.state;
  state.renderedTaskId=task.task_id;state.mediaKey='generated:false:';
  app.context.testApi.applyTask(task);
  assert.ok(!app.node('taskSource').textContent.includes('regenerate://'));
  assert.ok(app.node('taskMessage').textContent.includes('下载和转写已跳过'));
});

const link = { url: "https://video.example.test/1", mode: "summary", useMock: false };

test('paid retry preserves explicit fallback denial despite a new default',async()=>{
  const browser=page({account:ACCOUNT_A});await browser.ready;
  const choice=browser.context.testApi.retryAsrChoice({request:{asr_provider:'siliconflow_qwen',asr_paid_authorized:true,asr_fallback_authorized:false}});
  await browser.context.testApi.startLinkAnalysis({...link,...choice});
  const body=JSON.parse(browser.requests.find(r=>r.path==='/analyze').body);
  assert.equal(body.asr_provider,'siliconflow_qwen');assert.equal(body.asr_paid_authorized,true);assert.equal(body.asr_fallback_authorized,false);
});

test('ordinary and cookie-login retries retain the original ASR destination', async () => {
  const browser = page({ account: ACCOUNT_A });
  await browser.ready;
  browser.node('asrProvider').value = 'siliconflow';
  const previous = { request: { asr_provider: 'faster_whisper', asr_require_timestamps: true } };
  const choice = browser.context.testApi.retryAsrChoice(previous);
  assert.equal(choice.asrProvider, 'faster_whisper');
  await browser.context.testApi.startLinkAnalysis({ ...link, mode: 'transcript', ...choice });
  browser.context.testApi.state.pendingCookieRetry = { ...link, mode: 'transcript', ...choice };
  await browser.context.testApi.retryPendingCookieTask();
  const bodies = browser.requests.filter(r => r.path === '/analyze').map(r => JSON.parse(r.body));
  assert.equal(bodies.length, 2);
  assert.ok(bodies.every(b => b.asr_provider === 'faster_whisper' && b.asr_require_timestamps === true));
});

test('a failed video links to platform authorization and retries only after that platform is saved', async () => {
  const browser = page();
  await browser.ready;
  const task = {task_id: 'needs-cookies', status: 'failed', error: '该平台需要登录态 cookies',
    request: {url: 'https://www.bilibili.com/video/BVsynthetic', mode: 'transcript'}};
  browser.context.testApi.applyTask(task);
  assert.equal(browser.node('taskCookieNotice').hidden, false);
  await browser.context.testApi.retryPendingCookieTask('dy');
  assert.ok(!browser.requests.some(call => call.path === '/analyze'));
  await browser.context.testApi.retryPendingCookieTask('bili');
  assert.equal(analyzeBody(browser).url, task.request.url);
});

test('an unavailable default blocks new tasks and switching retry uses the chosen provider', async () => {
  const browser = page({ handler: path => path === '/config' ? json({ asr: {
    default: 'faster_whisper', providers: [
      { id: 'faster_whisper', configured: false, configuration_issue: '服务器尚未部署离线 Whisper 模型' },
      { id: 'siliconflow', configured: true },
    ],
  } }) : null });
  await browser.ready;
  const failed = { status: 'failed', request: { url: link.url, mode: 'transcript', use_mock: false, asr_provider: 'faster_whisper' } };
  await browser.context.testApi.startLinkAnalysis({ ...link, mode: 'transcript' });
  await browser.retryTask(failed, true);
  assert.ok(!browser.requests.some(r => r.path === '/analyze'));
  assert.match(browser.node('asrProviderIssue').textContent, /Whisper 模型/);

  browser.node('asrProvider').value = 'siliconflow';
  await browser.retryTask(failed, true);
  const body = JSON.parse(browser.requests.find(r => r.path === '/analyze').body);
  assert.equal(body.asr_provider, 'siliconflow');
  assert.equal(body.asr_require_timestamps, false);
});

test('Qwen default remains selectable when the server can use the free text fallback', async () => {
  const browser = page({ handler: path => path === '/config' ? json({ asr: {
    default: 'siliconflow_qwen', providers: [{
      id: 'siliconflow_qwen', configured: false, fallback_available: true,
      configuration_issue: '服务器尚未部署离线 Whisper 模型',
    }],
  } }) : null });
  await browser.ready;
  assert.equal(browser.node('asrProvider').value, 'siliconflow_qwen');
  assert.match(browser.node('asrProviderIssue').textContent, /SenseVoiceSmall.*纯文本/);
  await browser.context.testApi.startLinkAnalysis({ ...link, mode: 'transcript' });
  assert.equal(analyzeBody(browser).asr_provider, 'siliconflow_qwen');
});
const analyzeBody = (browser) => JSON.parse(browser.requests.find(({ path }) => path === "/analyze").body);
const chatBody = (browser) => JSON.parse(browser.requests.find(({ path }) => path.endsWith("/chat/stream")).body);
const chooseTask = (browser) => {
  browser.context.testApi.state.currentTask = { task_id: "test-task", status: "succeeded" };
};

test("model settings, analysis and chat wait for the authenticated identity", async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const browser = page({ account: ACCOUNT_A, records: new Map([[KEY, config("old-unknown-key")]]),
    handler: (path) => path === "/auth/me" ? pending : null });
  await new Promise(setImmediate);
  await browser.context.testApi.startLinkAnalysis(link);
  await browser.context.testApi.sendChat("before identity");
  await browser.node("testModelConfig").listeners.click();
  assert.equal(browser.storageReads.some((key) => key.startsWith(KEY)), false);
  assert.equal(browser.node("llmApiKey").value, "");
  assert.equal(browser.node("saveModelConfig").disabled, true);
  assert.deepEqual(browser.requests.map(({ path }) => path), ["/health", "/auth/me"]);
  release(json(ACCOUNT_A));
  await browser.ready;
  assert.equal(browser.node("saveModelConfig").disabled, false);
});

test("model configuration follows the account across browsers without storing or returning its key", async () => {
  const records = new Map([[KEY, config("old-unknown-key")]]);
  const accountModels = new Map();
  const first = page({ account: ACCOUNT_A, records, accountModels });
  await first.ready;
  assert.equal(first.node("llmApiKey").value, "");
  assert.equal(records.has(KEY), false);
  assert.match(first.node("modelMessage").textContent, /重新配置/);

  first.node("llmApiKey").value = "synthetic-key-A";
  first.node("llmModel").value = "account-a-model";
  first.node("llmModel").listeners.input();
  await first.node("saveModelConfig").listeners.click();
  assert.ok(!records.has(KEY + ":account:a"));
  assert.equal(first.node("llmApiKey").value, "");
  assert.equal(JSON.parse(first.requests.find(r => r.path === "/llm/settings").body).api_key, "synthetic-key-A");
  const reloaded = page({ account: ACCOUNT_A, accountModels });
  await reloaded.ready;
  assert.equal(reloaded.node("llmApiKey").value, "");
  assert.equal(reloaded.node("llmModel").value, "account-a-model");
  assert.doesNotMatch(reloaded.node("modelMessage").textContent, /重新配置/);
  chooseTask(reloaded);
  await reloaded.context.testApi.startLinkAnalysis(link);
  await reloaded.context.testApi.sendChat("A");
  assert.equal(analyzeBody(reloaded).llm_api_key, undefined);
  assert.equal(chatBody(reloaded).llm_api_key, undefined);
  reloaded.node("regenerateMode").value = "summary";
  await reloaded.context.testApi.regenerateCurrentTask();
  assert.equal(JSON.parse(reloaded.requests.find(r => r.path.endsWith("/regenerate")).body).llm_api_key, undefined);

  await first.node("accountLogout").listeners.click();
  assert.equal(first.node("llmApiKey").value, "");
  assert.equal(records.has(KEY + ":account:a"), false);
  assert.ok(accountModels.has("account:a"));
  assert.ok(!first.requests.some(r => r.path === "/llm/settings" && r.method === "DELETE"));
  assert.deepEqual(first.navigations, ["/login"]);
  // A separate browser tab may have retained A's scope before a logout or session change.
  records.set(KEY + ":account:a", config("synthetic-key-A"));
  records.set(KEY + ":account:b", config("synthetic-key-B"));
  const next = page({ account: ACCOUNT_B, records });
  await next.ready;
  chooseTask(next);
  assert.equal(next.node("llmApiKey").value, "");
  assert.equal(next.node("migrateModelConfig").hidden, false);
  await next.context.testApi.startLinkAnalysis(link);
  await next.context.testApi.sendChat("B");
  assert.equal(analyzeBody(next).llm_api_key, undefined);
  assert.equal(chatBody(next).llm_api_key, undefined);
  assert.equal(decodeURIComponent(next.requests.find(({ path }) => path === "/analyze").headers.get("X-VideoInsight-Account-Id")), "account:b");
  assert.equal(decodeURIComponent(next.requests.find(({ path }) => path.endsWith("/chat/stream")).headers.get("X-VideoInsight-Account-Id")), "account:b");
});

test("an invalid health response leaves identity and model settings unresolved", async () => {
  for (const response of [json({}), json({ login_required: null }), new Response("<html>proxy response</html>")]) {
    const browser = page({ records: new Map([[KEY, config("unknown-key")]]),
      handler: (path) => path === "/health" ? response : null });
    await browser.ready;
    await browser.context.testApi.startLinkAnalysis(link);
    assert.equal(browser.storageReads.some((key) => key.startsWith(KEY)), false);
    assert.equal(browser.node("llmApiKey").value, "");
    assert.equal(browser.node("saveModelConfig").disabled, true);
    assert.deepEqual(browser.requests.map(({ path }) => path), ["/health"]);
  }
});

test("model discovery selects an API model and preserves a manual model fallback", async () => {
  const browser = page({ account: ACCOUNT_A });
  await browser.ready;
  await browser.node("refreshModelList").listeners.click();
  const request = browser.requests.find(r => r.path === "/llm/models");
  assert.deepEqual(JSON.parse(request.body), { provider: "deepseek", base_url: "https://api.deepseek.com/v1", protocol: "chat_completions" });
  const list = browser.node("llmModelSelect");
  assert.ok(list.children.some(o => o.value === "listed-model" && o.textContent.includes("Listed Model")));
  list.value = "listed-model";
  list.listeners.change();
  assert.equal(browser.node("llmModel").value, "listed-model");
  browser.node("llmModel").value = "private-model";
  browser.node("llmModel").listeners.input();
  await browser.node("saveModelConfig").listeners.click();
  const body = JSON.parse(browser.requests.find(r => r.path === "/llm/settings").body);
  assert.equal(body.model, "private-model");
  assert.equal(body.api_key, undefined);
});

test("changing a model endpoint clears the draft key and ignores late discovery responses", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const browser = page({ account: ACCOUNT_A, handler: path => path === "/llm/models" ? pending : null });
  await browser.ready;
  browser.node("llmApiKey").value = "synthetic-draft";
  const discovery = browser.node("refreshModelList").listeners.click();
  assert.equal(browser.node("refreshModelList").disabled, true);
  browser.node("llmBaseUrl").value = "https://other.test/v1";
  browser.node("llmBaseUrl").listeners.input();
  assert.equal(browser.node("llmApiKey").value, "");
  release(json({ models: [{ id: "stale-model", name: "Stale" }], has_more: false }));
  await discovery;
  assert.ok(!browser.node("llmModelSelect").children.some(o => o.value === "stale-model"));
  await browser.node("refreshModelList").listeners.click();
  assert.equal(browser.requests.filter(r => r.path === "/llm/models").length, 1);
  assert.match(browser.node("modelMessage").textContent, /Key/);
});

test("provider and protocol changes discard discovery choices and unsaved keys", async () => {
  const browser = page({ account: ACCOUNT_A });
  await browser.ready;
  for (const [id, value] of [["llmProvider", "openai"], ["llmProtocol", "responses"]]) {
    browser.node("llmApiKey").value = "synthetic-draft";
    await browser.node("refreshModelList").listeners.click();
    browser.node(id).value = value;
    browser.node(id).listeners.change();
    assert.equal(browser.node("llmApiKey").value, "");
    assert.ok(!browser.node("llmModelSelect").children.some(o => o.value === "listed-model"));
  }
});

test("model discovery reports empty lists and failures without removing manual entry", async () => {
  for (const response of [json({ models: [], has_more: false }), json({ detail: "discovery unavailable" }, 502)]) {
    const browser = page({ account: ACCOUNT_A, handler: path => path === "/llm/models" ? response : null });
    await browser.ready;
    await browser.node("refreshModelList").listeners.click();
    assert.equal(browser.node("refreshModelList").disabled, false);
    assert.ok(browser.node("modelListStatus").textContent);
    assert.equal(browser.node("llmModel").disabled, false);
    assert.equal(browser.node("llmModel").value, "server-model");
  }
});

test("deleting model settings calls the server and restores its default without a key", async () => {
  const accountModels = new Map([["account:a", { configured: true, provider: "custom", base_url: "https://account.test/v1", model: "account-model", protocol: "responses", credential_saved: true, source: "account", sync_scope: "account" }]]);
  const browser = page({ account: ACCOUNT_A, accountModels });
  await browser.ready;
  assert.equal(browser.node("llmModel").value, "account-model");
  assert.equal(browser.node("llmApiKey").value, "");
  browser.node("llmModel").value = "next-model";
  await browser.node("testModelConfig").listeners.click();
  const testBody = JSON.parse(browser.requests.find(r => r.path === "/llm/test").body);
  assert.equal(testBody.llm_model, "next-model");
  assert.equal(testBody.llm_api_key, undefined);
  await browser.node("clearModelConfig").listeners.click();
  assert.ok(browser.requests.some(r => r.path === "/llm/settings" && r.method === "DELETE"));
  assert.equal(accountModels.has("account:a"), false);
  assert.equal(browser.node("llmModel").value, "server-model");
});

test("initial model metadata does not overwrite a draft entered while config was loading", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const browser = page({ account: ACCOUNT_A, handler: path => path === "/config" ? pending : null });
  await new Promise(setImmediate);
  browser.node("llmModel").value = "draft-model";
  browser.node("llmModel").listeners.input();
  browser.node("llmApiKey").value = "draft-key";
  browser.node("llmApiKey").listeners.input();
  release(json({ llm: { configured: true, provider: "openai", base_url: "https://api.openai.com/v1", model: "saved-model", protocol: "responses", credential_saved: true, source: "account", sync_scope: "account" } }));
  await browser.ready;
  assert.equal(browser.node("llmModel").value, "draft-model");
  assert.equal(browser.node("llmApiKey").value, "draft-key");
});

test("a late initial config cannot replace a configuration saved after boot began", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const browser = page({ account: ACCOUNT_A, handler: path => path === "/config" ? pending : null });
  await new Promise(setImmediate);
  browser.node("llmModel").value = "newly-saved-model";
  browser.node("llmModel").listeners.input();
  browser.node("llmApiKey").value = "new-key";
  browser.node("llmApiKey").listeners.input();
  await browser.node("saveModelConfig").listeners.click();
  release(json({ llm: { configured: false, source: "none", credential_saved: false, sync_scope: "account" } }));
  await browser.ready;
  assert.equal(browser.node("llmModel").value, "newly-saved-model");
  await browser.context.testApi.startLinkAnalysis(link);
  assert.ok(browser.requests.some(r => r.path === "/analyze"));
});

test("first-time discovery sends the typed key without storing it", async () => {
  const records = new Map();
  const browser = page({ records, account: ACCOUNT_A, handler: path => path === "/config"
    ? json({ llm: { configured: false, source: "none", credential_saved: false, sync_scope: "account" } }) : null });
  await browser.ready;
  browser.node("llmProvider").value = "custom";
  browser.node("llmProvider").listeners.change();
  browser.node("llmBaseUrl").value = "https://models.test/v1";
  browser.node("llmBaseUrl").listeners.input();
  browser.node("llmApiKey").value = "new-discovery-key";
  browser.node("llmApiKey").listeners.input();
  await browser.node("refreshModelList").listeners.click();
  const body = JSON.parse(browser.requests.find(r => r.path === "/llm/models").body);
  assert.deepEqual(body, { provider: "custom", base_url: "https://models.test/v1", protocol: "chat_completions", api_key: "new-discovery-key" });
  assert.equal(records.has(KEY + ":account:a"), false);
});

test("account migration uses only the signed-in account's legacy key", async () => {
  const records = new Map([[KEY, config("unknown-shared-key")], [KEY + ":account:a", config("key-a")], [KEY + ":account:b", config("key-b")]]);
  const browser = page({ records, account: ACCOUNT_B });
  await browser.ready;
  await browser.node("migrateModelConfig").listeners.click();
  assert.equal(JSON.parse(browser.requests.find(r => r.path === "/llm/settings").body).api_key, "key-b");
  assert.equal(records.has(KEY), false);
  assert.equal(records.has(KEY + ":account:b"), false);
  assert.equal(records.has(KEY + ":account:a"), true);
  assert.equal(browser.node("llmApiKey").value, "");
});

test("late model saves and discovery cannot repopulate an account that was reset", async () => {
  for (const action of ["saveModelConfig", "refreshModelList"]) {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    const browser = page({ account: ACCOUNT_A, handler: path => (path === "/llm/settings" || path === "/llm/models") ? pending : null });
    await browser.ready;
    browser.node("llmApiKey").value = "synthetic-key";
    const operation = browser.node(action).listeners.click();
    for (const listener of browser.listeners.pageshow) listener({ persisted: true });
    release(json({ configured: true, credential_saved: true, provider: "custom", model: "late-model", models: [{ id: "late-model" }] }));
    await operation;
    assert.equal(browser.node("llmApiKey").value, "");
    assert.equal(browser.node("saveModelConfig").disabled, true);
    assert.ok(!browser.node("llmModelSelect").children.some(o => o.value === "late-model"));
  }
});

test("a failed or incomplete identity never unlocks legacy model settings", async () => {
  for (const response of [json(null, 503), json({ authenticated: true, username: "missing-id" })]) {
    const browser = page({ account: ACCOUNT_A, records: new Map([[KEY, config("unknown-key")]]),
      handler: (path) => path === "/auth/me" ? response : null });
    await browser.ready;
    await browser.context.testApi.startLinkAnalysis(link);
    await browser.context.testApi.sendChat("identity did not resolve");
    assert.equal(browser.storageReads.some((key) => key.startsWith(KEY)), false);
    assert.equal(browser.node("llmApiKey").value, "");
    assert.equal(browser.node("saveModelConfig").disabled, true);
    assert.deepEqual(browser.requests.map(({ path }) => path), ["/health", "/auth/me"]);
  }
});

test("late account configuration cannot restore ASR controls after account reset", async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const browser = page({ account: ACCOUNT_A, handler: path => path === "/config" ? pending : null });
  await new Promise(setImmediate);
  assert.ok(browser.requests.some(r => r.path === "/config"));
  for (const listener of browser.listeners.pageshow) listener({ persisted: true });
  release(json({ llm: { configured: false }, asr: { default: "siliconflow", providers: [{ id: "siliconflow", configured: true }], fields: { siliconflow: { credential_saved: true } } } }));
  await browser.ready;
  assert.equal(browser.node("asrSave").disabled, true);
  assert.equal(browser.node("asrApiKey").value, "");
  assert.equal(browser.node("asrSettingsStatus").textContent, "");
});

test("a cached page clears the previous account before the browser restores it", async () => {
  const browser = page({ account: ACCOUNT_A, records: new Map([[KEY + ":account:a", config("synthetic-key-A")]]) });
  await browser.ready;
  for (const listener of browser.listeners.pageshow) listener({ persisted: true });
  assert.equal(browser.node("llmApiKey").value, "");
  assert.equal(browser.node("saveModelConfig").disabled, true);
  assert.deepEqual(browser.navigations, ["reload"]);
});

test("an expired local auth token cannot interrupt account logout", async () => {
  const records = new Map([[KEY + ":account:a", config("synthetic-key-A")]]);
  const browser = page({ account: ACCOUNT_A, records });
  await browser.ready;
  browser.context.localStorage.removeItem = (key) => {
    if (key === "videoinsight_auth_token") throw Error("token removal disabled");
    records.delete(key);
  };
  await browser.node("accountLogout").listeners.click();
  assert.equal(records.has(KEY + ":account:a"), false);
  assert.equal(browser.node("llmApiKey").value, "");
  assert.deepEqual(browser.navigations, ["/login"]);
});

test("the page keeps its initial fallback client ID when storage becomes available", async () => {
  const browser = page({ storageFailure: "getItem" });
  await browser.ready;
  browser.context.localStorage.getItem = () => "different-persisted-id";
  await browser.context.testApi.startLinkAnalysis(link);
  assert.equal(new Set(browser.requests.map(({ headers }) => headers.get("X-Client-Id"))).size, 1);
});

test("login keeps existing resumable upload records available", async () => {
  const records = new Map([["videoinsight_uploads_v1:a@example.test", JSON.stringify({
    fixture: { filename: "pending.mp4", updatedAt: Date.now(), expiresAt: Date.now() + 3600000 },
  })]]);
  const browser = page({ account: ACCOUNT_A, records });
  await browser.ready;
  assert.equal(browser.node("uploadResumeHint").hidden, false);
  assert.match(browser.node("uploadResumeHint").textContent, /pending\.mp4/);
});

test("legacy browser configuration is migrated only by an explicit action", async () => {
  const records = new Map([[KEY, config("synthetic-anonymous-key")]]);
  const browser = page({ records });
  await browser.ready;
  assert.equal(browser.node("llmApiKey").value, "");
  assert.ok(records.has(KEY));
  await browser.context.testApi.startLinkAnalysis(link);
  assert.equal(analyzeBody(browser).llm_api_key, undefined);
  assert.ok(!browser.requests.some(r => r.path === "/llm/settings"));
  await browser.node("migrateModelConfig").listeners.click();
  assert.equal(JSON.parse(browser.requests.find(r => r.path === "/llm/settings").body).api_key, "synthetic-anonymous-key");
  assert.equal(records.has(KEY), false);
});

test("an account change response clears a stale page before reloading it", async () => {
  const browser = page({ account: ACCOUNT_A, records: new Map([
    [KEY, config("synthetic-key-A")], [KEY + ":account:a", config("synthetic-key-A")],
  ]), handler: (path) => path === "/analyze" ?
    json({ detail: "account changed", code: "account_changed" }, 409) : null });
  await browser.ready;
  assert.equal(browser.node("llmApiKey").value, "");
  await browser.context.testApi.startLinkAnalysis(link);
  assert.equal(browser.node("llmApiKey").value, "");
  assert.equal(browser.node("saveModelConfig").disabled, true);
  assert.deepEqual(browser.navigations, ["reload"]);
});

for (const storageFailure of ["getItem", "setItem"]) {
  test("upload and polling share one client ID when " + storageFailure + " fails", async () => {
    const uploadId = "a".repeat(32);
    let uploaded = false;
    const session = () => ({ upload_id: uploadId, filename: "clip.mp4", size: 4, sha256: sha("clip"),
      chunk_size: 4, uploaded_chunks: uploaded ? [0] : [], uploaded_bytes: uploaded ? 4 : 0,
      total_chunks: 1, state: "uploading", expires_at: Date.now() / 1000 + 3600 });
    const browser = page({ storageFailure, handler(path, options) {
      if (path === "/uploads/config") return json({ max_file_size: 1024, chunk_size: 4 });
      if (path === "/uploads") return json(session());
      if (options.method === "PUT") { uploaded = true; return json(session()); }
      if (path.endsWith("/complete")) return json({ task_id: uploadId, status: "queued" });
      if (path.startsWith("/tasks/")) return json({ detail: "test polling termination" }, 404);
      return null;
    } });
    await browser.ready;
    browser.node("mediaFile").files = [new File(["clip"], "clip.mp4")];
    browser.node("uploadMode").value = "transcript";
    await browser.context.testApi.submitUpload({ preventDefault() {} });
    browser.context.testApi.startPolling(uploadId);
    await new Promise(setImmediate);

    assert.deepEqual(browser.requests.filter(({ path }) => /^\/(uploads|tasks)/.test(path)).map(({ path }) => path), [
      "/uploads/config", "/uploads", "/uploads/" + uploadId + "/chunks/0", "/uploads/" + uploadId + "/complete",
      "/tasks/" + uploadId + "/events", "/tasks/" + uploadId,
    ]);
    const ids = new Set(browser.requests.map(({ headers }) => headers.get("X-Client-Id")));
    assert.equal(ids.size, 1);
    assert.ok([...ids][0]);
    assert.equal(browser.node("storageNotice").hidden, false);
    assert.match(browser.node("storageNotice").textContent, /刷新/);
  });

  test("the comment page keeps polling when " + storageFailure + " fails", async () => {
    const browser = page({ storageFailure, comments: true });
    await new Promise(setImmediate);
    await browser.node("refresh").onclick();
    const ids = browser.requests.map(({ headers }) => headers.get("X-Client-Id"));
    assert.ok(ids.length >= 4 && ids.every((id) => id && id === ids[0]));
    assert.ok(browser.context.document.cookie.includes(ids[0]));
    assert.equal(browser.node("storageNotice").hidden, false);
    assert.match(browser.node("storageNotice").textContent, /刷新/);
  });
}
