const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");

function api() {
  assert.ok(fs.existsSync(require.resolve('../web/index.html').replace('index.html', 'reading-position.js')), 'reading-position module missing');
  require('../web/reading-position.js');
  return globalThis.VideoReadingPosition;
}

function makeReader() {
  const calls = [];
  return {
    calls,
    locate(anchor, opts) { calls.push({ anchor, opts }); return true; },
  };
}

function saved(body) {
  return { task_id: body ? "x" : "x", document_version: body && body.document_version, block_id: body && body.block_id, seconds: 0, tab: "transcript", updated_at: "2026-11-29T00:00:00+00:00" };
}

test("no writes before interaction and at most one merged write in five seconds", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const writes = [];
  const fetchJson = async (url, options = {}) => { writes.push({ url, options }); return saved(JSON.parse(options.body || "{}")); };
  const position = api().create({ fetchJson, reader: makeReader(), onStatus() {} });
  await position.activate({ taskId: "t", epoch: 1, document: { document_version: "v1", blocks: [{ id: "S1" }, { id: "S2" }] } });
  assert.equal(writes.length, 0, "初始化不得写入");
  position.record({ block_id: "S1", seconds: 1, tab: "transcript" });
  t.mock.timers.tick(1000);
  position.record({ block_id: "S2", seconds: 2, tab: "transcript" });
  t.mock.timers.tick(4500);
  assert.equal(writes.length, 1, "五秒内应合并为一次写入");
  assert.equal(writes[0].url, "/tasks/t/reading-position");
  const body = JSON.parse(writes[0].options.body);
  assert.equal(body.block_id, "S2", "应写入最新值");
  assert.equal(body.seconds, 2);
  t.mock.timers.reset();
});

test("deactivate flushes dirty data once and clean activate never writes", async () => {
  const writes = [];
  const fetchJson = async (url, options = {}) => { writes.push({ url, options }); return saved(JSON.parse(options.body || "{}")); };
  const position = api().create({ fetchJson, reader: makeReader(), onStatus() {} });
  await position.activate({ taskId: "a", epoch: 1, document: { document_version: "v1", blocks: [{ id: "S1" }] } });
  await position.deactivate();
  assert.equal(writes.length, 0, "无交互时离开不写入");
  await position.activate({ taskId: "a", epoch: 1, document: { document_version: "v1", blocks: [{ id: "S1" }] } });
  position.record({ block_id: "S1", tab: "summary" });
  await position.deactivate();
  assert.equal(writes.length, 1, "有脏数据时离开补交一次");
  const body = JSON.parse(writes[0].options.body);
  assert.equal(body.block_id, "S1");
  assert.equal(body.tab, "summary");
});

test("restore applies the stored position without seeking media", async () => {
  const reader = makeReader();
  const fetchJson = async (url) => url.endsWith("/reading-position")
    ? { task_id: "t", document_version: "v1", block_id: "S3", seconds: 12, tab: "transcript", updated_at: "x" }
    : {};
  const position = api().create({ fetchJson, reader, onStatus() {} });
  await position.activate({ taskId: "t", epoch: 1, document: { document_version: "v1", blocks: [{ id: "S3" }] } });
  const result = await position.restore();
  assert.equal(result.document_version, "v1");
  assert.equal(reader.calls.length, 1);
  assert.deepEqual(reader.calls[0].anchor, { document_version: "v1", block_ids: ["S3"] });
  assert.equal(reader.calls[0].opts.seekMedia, false, "恢复不得自动播放");
});

test("stale version never restores the old anchor", async () => {
  const reader = makeReader();
  const status = [];
  const fetchJson = async () => ({ task_id: "t", document_version: "old", block_id: "S1", seconds: 1, tab: "transcript", updated_at: "x" });
  const position = api().create({ fetchJson, reader, onStatus: (m) => status.push(m) });
  await position.activate({ taskId: "t", epoch: 1, document: { document_version: "new", blocks: [{ id: "S1" }] } });
  const result = await position.restore();
  assert.equal(reader.calls.length, 0, "版本不一致不得定位旧锚点");
  assert.equal(result.stale, true);
  assert.ok(status.length, "应提示位置不可恢复");
});

test("late responses never touch a newer task", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const writes = [];
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const fetchJson = async (url, options = {}) => {
    writes.push({ url, options });
    if (writes.length === 1) await gate;
    return saved(JSON.parse(options.body || "{}"));
  };
  const position = api().create({ fetchJson, reader: makeReader(), onStatus() {} });
  await position.activate({ taskId: "a", epoch: 1, document: { document_version: "v1", blocks: [{ id: "S1" }] } });
  position.record({ block_id: "S1" });
  t.mock.timers.tick(5100);
  await position.deactivate();
  await position.activate({ taskId: "b", epoch: 2, document: { document_version: "v2", blocks: [{ id: "S9" }] } });
  position.record({ block_id: "S9" });
  t.mock.timers.tick(5100);
  release();
  await new Promise((resolve) => setImmediate(resolve));
  const bodies = writes.filter((w) => w.options.body).map((w) => JSON.parse(w.options.body));
  assert.equal(bodies.length, 2);
  assert.ok(bodies.some((b) => b.document_version === "v1" && b.block_id === "S1"));
  assert.ok(bodies.some((b) => b.document_version === "v2" && b.block_id === "S9"), "新任务的写入必须携带新版本");
  t.mock.timers.reset();
});
