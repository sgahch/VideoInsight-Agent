const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const source = (file) => fs.readFileSync("web/" + file, "utf8");

const task = {
  task_id: "focus-task", status: "succeeded",
  request: { url: "https://example.com/video", label: "focus video", mode: "summary" },
  result: { transcript: "video transcript.", output: "full analysis.", media: { audio_path: "audio.mp3" }, diagnostics: {} },
  created_at: "2026-11-29T00:00:00Z",
};

function page({ stream } = {}) {
  const requests = [];
  const nodes = new Map();
  const listeners = {};
  const timers = new Map();
  let sequence = 0;
  let streamController = null;
  const held = new ReadableStream({
    start(controller) {
      streamController = controller;
      controller.enqueue(new TextEncoder().encode('event: delta\ndata: {"text":"old task answer"}\n\n'));
    },
  });
  function element() {
    const el = {
      listeners: {}, value: "", hidden: true, isConnected: true, children: [],
      style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener(event, fn) { this.listeners[event] = fn; },
      querySelectorAll: () => [], querySelector: () => null,
      setAttribute() {}, removeAttribute() {}, focus() {}, scrollIntoView() {}, load() {},
      appendChild(child) { child.parentElement = this; this.children.push(child); },
      append(...kids) { for (const k of kids) this.appendChild(k); },
      insertBefore(child) { child.parentElement = this; this.children.push(child); },
      replaceChildren() { this.children = []; },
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
    querySelectorAll: () => [], createElement: element, createDocumentFragment: () => element(), addEventListener() {},
    documentElement: element(), body: element(), cookie: "",
  };
  let randomCalls = 0;
  const math = Object.create(Math);
  math.random = () => (++randomCalls) / 1000;
  const context = vm.createContext({
    document, console, Response, Headers, AbortController, URLSearchParams, TextDecoder, Math: math,
    ReadableStream, TextEncoder,
    CommentUtils: {}, setInterval() {},
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    location: { pathname: "/", search: "", replace() {}, reload() {} },
    alert() {},
    addEventListener(event, fn) { (listeners[event] ||= []).push(fn); },
    setTimeout(fn) { timers.set(++sequence, fn); return sequence; },
    clearTimeout(id) { timers.delete(id); },
    fetch: async (path, options = {}) => {
      const headers = new Headers(options.headers || {});
      requests.push({ path, headers, body: options.body });
      if (path === "/health") return json({ login_required: false, mock_mode: true });
      if (path === "/auth/me") return json(null);
      if (path === "/config") return json({ llm: { configured: true, provider: "server", model: "server-model" } });
      if (path === "/cookies/status") return json({});
      if (path.endsWith("/chat/stream")) return new Response(typeof stream === "function" ? stream() : (stream || held), { headers: { "Content-Type": "text/event-stream" } });
      throw Error("Unexpected request " + path);
    },
    VideoQueue: { create: () => ({ prepare() {}, start() {}, onSubmitted() {}, notify() {}, onTask() {}, showDetail() {} }) },
  });
  context.window = context;
  context.ResumableUpload = { ResumableUploader: class {
    constructor() {}
    pending() { return []; }
    cancel() { return Promise.resolve(); }
    pause() {}
  } };
  vm.runInContext(source("asr-settings.js"), context);
  vm.runInContext(source("client-identity.js"), context);
  const entry = "  boot();";
  const app = source("app.js");
  assert.ok(app.includes(entry));
  vm.runInContext(app.replace(entry, [
    "  window.testApi = { applyTask, sendChat, retryChat, state };",
    "  window.ready = boot();",
  ].join("\n")), context);
  return {
    node, requests, context, ready: context.ready,
    feed(chunk) { streamController && streamController.enqueue(new TextEncoder().encode(chunk)); },
    endStream() { try { streamController && streamController.close(); } catch {} },
  };
}

test("selection attaches focus to the request and sends nothing by itself", async () => {
  const browser = page({ stream: 'event: delta\ndata: {"text":"answer"}\n\nevent: done\ndata: {"diagnostics":{}}\n\n' });
  await browser.ready;
  browser.context.testApi.applyTask(task);
  browser.context.testApi.state.selectedAnchor = { document_version: "v1", block_ids: ["S1", "S2"] };
  const before = browser.requests.length;
  assert.equal(browser.requests.length, before, "selection alone must not send requests");
  await browser.context.testApi.sendChat("what about these sections?");
  const streamRequest = browser.requests.find((r) => r.path.endsWith("/chat/stream"));
  assert.ok(streamRequest, "the question should start a stream request");
  const body = JSON.parse(streamRequest.body);
  assert.equal(body.question, "what about these sections?");
  assert.deepEqual(body.focus, { document_version: "v1", block_ids: ["S1", "S2"] }, "send must fix the current selection");
});

test("interrupted answers keep the question and focus for manual retry", async () => {
  const browser = page({ stream: 'event: delta\ndata: {"text":"partial"}\n\n' });
  await browser.ready;
  browser.context.testApi.applyTask(task);
  browser.context.testApi.state.selectedAnchor = { document_version: "v1", block_ids: ["S3"] };
  await browser.context.testApi.sendChat("continue?");
  const first = browser.requests.filter((r) => r.path.endsWith("/chat/stream"));
  assert.equal(first.length, 1);
  await browser.context.testApi.retryChat("focus-task");
  const retries = browser.requests.filter((r) => r.path.endsWith("/chat/stream"));
  assert.equal(retries.length, 2, "retry should start a new stream request");
  const body = JSON.parse(retries[1].body);
  assert.equal(body.question, "continue?", "retry keeps the original question");
  assert.deepEqual(body.focus, { document_version: "v1", block_ids: ["S3"] }, "retry keeps the original focus");
});

test("switching tasks stops accepting the old stream", async () => {
  const browser = page();
  await browser.ready;
  browser.context.testApi.applyTask(task);
  const pending = browser.context.testApi.sendChat("old task question?");
  await new Promise((resolve) => setImmediate(resolve));
  assert.ok(browser.context.testApi.state.chatController, "stream should be in flight");
  browser.context.testApi.applyTask({ ...task, task_id: "other-task" });
  browser.feed('event: delta\ndata: {"text":"late old delta"}\n\n');
  browser.endStream();
  const outcome = await Promise.race([
    pending.then(() => "resolved"),
    new Promise((resolve) => setTimeout(() => resolve("timeout"), 2000)),
  ]);
  assert.equal(outcome, "resolved", "the old stream must end instead of hanging");
  assert.equal(browser.context.testApi.state.currentTaskId, "other-task");
  const bubbles = browser.node("chatMessages").children;
  assert.ok(bubbles.every((b) => !String(b._html || "").includes("late old delta")), "late deltas must not render into the new task");
});
