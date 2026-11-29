const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { makeDocument } = require("./dom-fake.cjs");

function api() {
  assert.ok(fs.existsSync(require.resolve('../web/index.html').replace('index.html', 'notes.js')), 'notes UI module missing');
  require('../web/notes.js');
  return globalThis.VideoNotes;
}

const sampleNote = {
  note_id: "n1", source_task_id: "t1", document_version: "v1",
  source_title: "源标题", source_url: "https://example.com/video",
  source_kind: "transcript",
  source_blocks_snapshot: [
    { id: "S1", text: '原文 <b>内容</b> 与 emoji 😀', start: 0, end: 12 },
    { id: "S2", text: "无时间戳块", start: null, end: null },
  ],
  answer_excerpt: "", title: "标题 #1", body: "我的 *理解*", revision: 2,
  created_at: "2026-11-29T00:00:00+00:00", updated_at: "2026-11-29T01:00:00+00:00",
  source_state: "unavailable",
};

function editorHarness({ createResponse, patchResponse, gate = null } = {}) {
  const doc = makeDocument();
  const requests = [];
  const holder = { createResponse, patchResponse, gate };
  let key = 0;
  const fetchJson = async (url, options = {}) => {
    requests.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (holder.gate) await holder.gate;
    if (url.endsWith("/notes") && options.method === "POST") {
      if (holder.createResponse && holder.createResponse.error) { const e = new Error(holder.createResponse.error); e.status = holder.createResponse.status; throw e; }
      return holder.createResponse?.note || { ...sampleNote, note_id: `created-${++key}` };
    }
    if (options.method === "PATCH") {
      if (holder.patchResponse?.error) { const e = new Error(holder.patchResponse.error); e.status = holder.patchResponse.status; throw e; }
      return holder.patchResponse?.note || { ...sampleNote, revision: (holder.patchResponse?.revision || 1) + 1 };
    }
    return { items: [], next_cursor: null };
  };
  const downloads = [];
  const notes = api().create({
    document: doc, fetchJson, getEpoch: () => 1,
    onLocate() {}, onNavigate() {}, onStatus() {},
    download: (blob, filename) => downloads.push({ blob, filename }),
  });
  return { doc, requests, notes, downloads, holder };
}

test("toMarkdown keeps snapshots, real times and unavailable state as text", () => {
  const markdown = api().toMarkdown([sampleNote]);
  assert.ok(markdown.includes("# 标题 #1"));
  assert.ok(markdown.includes("我的 *理解*"));
  assert.ok(markdown.includes("0:00–0:12"));
  assert.ok(markdown.includes("无时间戳"));
  assert.ok(markdown.includes("原文 <b>内容</b> 与 emoji 😀"), "快照按原文输出，不渲染 HTML");
  assert.ok(markdown.includes("来源任务已删除"), "不可用来源要写明状态");
  assert.ok(markdown.includes("https://example.com/video"));
});

test("answer notes without a verifiable anchor are labeled", () => {
  const markdown = api().toMarkdown([{ ...sampleNote, source_kind: "answer",
    source_blocks_snapshot: [], answer_excerpt: "AI 回答摘录内容" }]);
  assert.ok(markdown.includes("AI 回答摘录"));
  assert.ok(markdown.includes("AI 回答摘录内容"));
  assert.ok(markdown.includes("尚无可验证原文引用"));
});

test("answer notes with citations export both the citation and the excerpt", () => {
  const markdown = api().toMarkdown([{ ...sampleNote, source_kind: "answer", answer_excerpt: "AI 摘录内容" }]);
  assert.ok(markdown.includes("AI 回答摘录"));
  assert.ok(markdown.includes("AI 摘录内容"));
  assert.ok(markdown.includes("原文 <b>内容</b> 与 emoji 😀"), "引用块按原文输出");
});

test("an answer note with citations is saved as an answer note", async () => {
  const harness = editorHarness();
  harness.notes.openEditor({ taskId: "t",
    anchor: { document_version: "v1", block_ids: ["S1"] },
    anchorBlocks: [{ id: "S1", text: "原文", start: 0, end: 4 }],
    answerExcerpt: "AI 摘录" });
  const title = harness.doc.getElementById("noteTitle");
  const body = harness.doc.getElementById("noteBody");
  title.value = "带引用的回答笔记";
  body.value = "我的理解";
  title.dispatchEvent("input");
  body.dispatchEvent("input");
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  const sent = harness.requests[0].body;
  assert.equal(sent.source_kind, "answer", "带引用的 AI 回答仍应是回答类笔记");
  assert.equal(sent.answer_excerpt, "AI 摘录", "摘录必须随保存一起提交");
  assert.deepEqual(sent.anchor, { document_version: "v1", block_ids: ["S1"] });
});

test("failed save keeps the draft and retry reuses the same idempotency key", async () => {
  const harness = editorHarness({ createResponse: { error: "网络失败", status: 0 } });
  harness.notes.openEditor({ taskId: "t", anchor: { document_version: "v1", block_ids: ["S1"] },
    anchorBlocks: [{ id: "S1", text: "原文", start: 0, end: 4 }], answerExcerpt: "" });
  const body = harness.doc.getElementById("noteBody");
  const title = harness.doc.getElementById("noteTitle");
  title.value = "我的标题";
  body.value = "我的理解";
  title.dispatchEvent("input");
  body.dispatchEvent("input");
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  assert.equal(body.value, "我的理解", "失败保留草稿");
  assert.equal(harness.requests.length, 1);
  const firstKey = harness.requests[0].body.idempotency_key;
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  assert.equal(harness.requests.length, 2);
  assert.equal(harness.requests[1].body.idempotency_key, firstKey, "同一次草稿重试沿用键");
  assert.equal(harness.requests[1].body.title, "我的标题");
  assert.deepEqual(harness.requests[1].body.anchor, { document_version: "v1", block_ids: ["S1"] });
});

test("conflict keeps the draft and shows the error; a changed body uses a new key", async () => {
  const harness = editorHarness({ createResponse: { error: "相同请求键已有不同内容。", status: 409 } });
  harness.notes.openEditor({ taskId: "t", anchor: null, answerExcerpt: "摘录" });
  const title = harness.doc.getElementById("noteTitle");
  title.value = "冲突草稿";
  title.dispatchEvent("input");
  const body = harness.doc.getElementById("noteBody");
  body.value = "第一次";
  body.dispatchEvent("input");
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(body.value, "第一次", "409 保留草稿");
  assert.ok(harness.doc.getElementById("noteSaveStatus").textContent.includes("409"), "冲突要提示");
  const firstKey = harness.requests[0].body.idempotency_key;
  harness.holder.createResponse = null;
  body.value = "第二次修改后的正文";
  body.dispatchEvent("input");
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  const secondKey = harness.requests[1].body.idempotency_key;
  assert.notEqual(secondKey, firstKey, "修改正文后换新键");
});

test("saving an existing note patches with its revision", async () => {
  const harness = editorHarness();
  harness.notes.openEditor({ note: sampleNote });
  const body = harness.doc.getElementById("noteBody");
  body.value = "更新后的理解";
  body.dispatchEvent("input");
  await harness.doc.getElementById("noteSaveBtn").dispatchEvent("click");
  const patch = harness.requests.find((r) => r.options.method === "PATCH");
  assert.ok(patch);
  assert.equal(patch.body.revision, 2);
  assert.equal(patch.body.body, "更新后的理解");
});

test("saving is disabled while a request is in flight", async () => {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const harness = editorHarness({ gate });
  harness.notes.openEditor({ taskId: "t", anchor: null, answerExcerpt: "" });
  const title = harness.doc.getElementById("noteTitle");
  title.value = "在途保存";
  title.dispatchEvent("input");
  const body = harness.doc.getElementById("noteBody");
  body.value = "内容";
  body.dispatchEvent("input");
  const save = harness.doc.getElementById("noteSaveBtn");
  const first = save.dispatchEvent("click");
  const second = save.dispatchEvent("click");
  release();
  await Promise.all([first, second]);
  const posts = harness.requests.filter((r) => r.options.method === "POST");
  assert.equal(posts.length, 1, "保存中禁止重复点击");
});

test("escape protects a dirty draft and a second escape discards it", async () => {
  const harness = editorHarness();
  harness.notes.openEditor({ taskId: "t", anchor: null, answerExcerpt: "" });
  const title = harness.doc.getElementById("noteTitle");
  title.value = "未保存标题";
  title.dispatchEvent("input");
  const body = harness.doc.getElementById("noteBody");
  body.value = "未保存正文";
  body.dispatchEvent("input");
  const dialog = harness.doc.getElementById("noteEditorDialog");
  dialog.dispatchEvent("cancel");
  assert.equal(dialog.open, true, "第一次取消不能丢草稿");
  assert.ok(harness.doc.getElementById("noteSaveStatus").textContent.includes("放弃草稿"), "要提示再按一次");
  dialog.dispatchEvent("cancel");
  assert.equal(dialog.open, false, "第二次取消确认放弃");
});

test("exportTask paginates through every page", async () => {
  const doc = makeDocument();
  const pages = [
    { items: Array.from({ length: 20 }, (_, i) => ({ ...sampleNote, note_id: `p1-${i}` })), next_cursor: "c2" },
    { items: Array.from({ length: 20 }, (_, i) => ({ ...sampleNote, note_id: `p2-${i}` })), next_cursor: "c3" },
    { items: [{ ...sampleNote, note_id: "p3-0" }], next_cursor: null },
  ];
  let index = -1;
  const fetchJson = async (url) => {
    const cursor = new URL(url, "http://test.local").searchParams.get("cursor");
    if (cursor) assert.ok(["c2", "c3"].includes(cursor));
    index += 1;
    return pages[index];
  };
  const downloads = [];
  const notes = api().create({
    document: doc, fetchJson, getEpoch: () => 1,
    onLocate() {}, onNavigate() {}, onStatus() {},
    download: (blob, filename) => downloads.push({ blob, filename }),
  });
  await notes.exportTask("task-a");
  assert.equal(downloads.length, 1);
  const markdown = downloads[0].blob;
  assert.ok(markdown.includes("标题 #1"));
  const titles = markdown.match(/^# 标题 #1$/gm) || [];
  assert.equal(titles.length, 41, "本片导出要逐页取全");
});
