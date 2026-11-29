const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const source = (file) => fs.readFileSync("web/" + file, "utf8");

const docA = { task_id: "A", document_version: "vA", blocks: [
  { id: "S1", text: "A 的第一块原文", start: 0, end: 10 },
  { id: "S2", text: "A 的第二块原文", start: 10, end: 20 },
] };
const docB = { task_id: "B", document_version: "vB", blocks: [
  { id: "S1", text: "B 的原文内容", start: 0, end: 10 },
] };
const task = (id, version) => ({
  task_id: id, status: "succeeded", view: "reading",
  document: { available: true, complete: true, version },
  request: { url: "https://example.com/video", label: id, mode: "summary" },
  result: { output: "分析", media: { audio_path: "a.mp3" },
            diagnostics: { asr_timestamps: true, transcript_complete: true } },
  created_at: "2026-11-29T00:00:00Z",
});

function page() {
  const requests = [];
  const nodes = new Map();
  function element() {
    const el = {
      listeners: {}, value: "", hidden: true, isConnected: true, children: [],
      style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener(event, fn) { this.listeners[event] = fn; },
      querySelectorAll: () => [], querySelector: () => null,
      setAttribute() {}, removeAttribute() {}, focus() {}, scrollIntoView() {}, load() {},
      getBoundingClientRect: () => ({ top: 0, height: 40 }),
      offsetHeight: 40,
      appendChild(child) { child.parentElement = this; this.children.push(child); },
      append(...kids) { for (const k of kids) this.appendChild(k); },
      insertBefore(child) { child.parentElement = this; this.children.push(child); },
      replaceChildren() { this.children = []; },
      remove() {},
    };
    Object.defineProperty(el, "innerHTML", {
      get() { return this._html || ""; },
      set(v) { this._html = String(v); this.children = []; },
    });
    return el;
  }
  function node(id) { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); }
  const document = {
    getElementById: node,
    querySelector: (selector) => selector.startsWith("#") ? node(selector.slice(1)) : null,
    querySelectorAll: () => [], createElement: element, createDocumentFragment: () => element(),
    addEventListener() {}, documentElement: element(), body: element(), cookie: "",
  };
  const context = vm.createContext({
    document, console, Response, Headers, AbortController, URLSearchParams, TextDecoder, Math,
    ReadableStream, TextEncoder,
    scrollY: 0, innerHeight: 600,
    CommentUtils: {}, setInterval() {},
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    location: { pathname: "/", search: "", replace() {}, reload() {} },
    alert() {},
    addEventListener() {},
    setTimeout(fn) { return 1; }, clearTimeout() {},
    fetch: async (path) => {
      requests.push(path);
      if (path === "/health") return json({ login_required: false, mock_mode: true });
      if (path === "/auth/me") return json(null);
      if (path === "/config") return json({ llm: { configured: true, provider: "server", model: "x" } });
      if (path === "/cookies/status") return json({});
      if (path === "/tasks/A/document") return json(docA);
      if (path === "/tasks/B/document") return json(docB);
      if (path.startsWith("/tasks/A")) return json(task("A", "vA"));
      if (path.startsWith("/tasks/B")) return json(task("B", "vB"));
      throw Error("Unexpected request " + path);
    },
    VideoQueue: { create: () => ({ prepare() {}, start() {}, onSubmitted() {}, notify() {}, onTask() {}, showDetail() {} }) },
  });
  context.window = context;
  context.ResumableUpload = { ResumableUploader: class {
    constructor() {} pending() { return []; } cancel() { return Promise.resolve(); } pause() {}
  } };
  vm.runInContext(source("asr-settings.js"), context);
  vm.runInContext(source("client-identity.js"), context);
  vm.runInContext(source("reader.js"), context);
  const entry = "  boot();";
  const app = source("app.js");
  assert.ok(app.includes(entry));
  vm.runInContext(app.replace(entry, [
    "  window.testApi = { applyTask, state };",
    "  window.ready = boot();",
  ].join("\n")), context);
  return { node, requests, context, ready: context.ready };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

test("switching back to a cached task keeps the transcript rendered", async () => {
  const browser = page();
  await browser.ready;
  const api = browser.context.testApi;
  api.applyTask(task("A", "vA"));
  await browser.ready; await flush();
  assert.ok(api.state.reader, "reader 应已创建");
  assert.ok(api.state.transcriptText.includes("A 的第一块原文"), "A 的原文应已渲染");
  api.applyTask(task("B", "vB"));
  await flush();
  assert.ok(api.state.transcriptText.includes("B 的原文内容"), "B 的原文应已渲染");
  api.applyTask(task("A", "vA")); // SPA 站内返回缓存任务 A
  await flush();
  assert.ok(api.state.transcriptText.includes("A 的第一块原文"),
    "返回缓存任务 A 后原文不得被清空");
  assert.ok(api.state.reader.getText().includes("A 的第一块原文"), "reader 文本不得被清空");
});

test("reading view keeps the subtitle download entry for timed documents", async () => {
  const browser = page();
  await browser.ready;
  const api = browser.context.testApi;
  api.applyTask(task("A", "vA"));
  await browser.ready; await flush();
  const srt = browser.node("subtitleSrt");
  const vtt = browser.node("subtitleVtt");
  assert.equal(srt.hidden, false, "带时间戳文档应显示 SRT 下载入口");
  assert.equal(vtt.hidden, false, "带时间戳文档应显示 VTT 下载入口");
  assert.equal(srt.href, "/tasks/A/subtitles?format=srt");
});
