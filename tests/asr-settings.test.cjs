const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { create, formatCompletionNotes, resolveAsrSubmission } = require("../web/asr-settings.js");
const config = (saved = false) => ({ default: "faster_whisper", timeout_seconds: 180,
  providers: [{ id: "siliconflow", configured: saved }, { id: "faster_whisper", configured: true }],
  fields: { siliconflow: { credential_saved: saved } } });
function view(request) {
  const nodes = new Map(); const changes = [];
  const document = { getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, { value: "", checked: false, style: {}, events: {}, addEventListener(k, fn) { this.events[k] = fn; } });
    return nodes.get(id);
  } };
  const app = create({ document, request, onChange: (...args) => changes.push(args) });
  const el = id => document.getElementById(id);
  el("asrSettingsProvider").value = "siliconflow"; app.load(config());
  el("asrMakeDefault").checked = true;
  return { app, el, changes, submit: () => el("asrSettingsForm").events.submit({ preventDefault() {} }) };
}
test("save writes only the chosen provider, clears secret and enables switching without reload", async () => {
  const calls = []; const v = view(async (...args) => { calls.push(args); return config(true); });
  v.el("asrApiKey").value = "private-test-key";
  await v.submit();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "/asr/settings/siliconflow");
  assert.deepEqual(JSON.parse(calls[0][1].body), { api_key: "private-test-key", timeout_seconds: 180, make_default: true });
  assert.equal(v.el("asrApiKey").value, "");
  assert.equal(v.changes[0][1], "siliconflow");
  assert.match(v.el("asrApiKey").placeholder, /已保存/);
});
test("blank secret is not resubmitted; connection check is a separate explicit action", async () => {
  const calls = []; const v = view(async (...args) => { calls.push(args); return config(true); });
  v.app.load(config(true)); await v.submit();
  assert.equal(JSON.parse(calls[0][1].body).api_key, undefined);
  v.el("asrApiKey").value = "unsaved-key";
  await v.el("asrCheck").events.click();
  assert.equal(calls.length, 1);
  assert.match(v.el("asrSettingsStatus").textContent, /先保存/);
  v.el("asrApiKey").value = "";
  await v.el("asrCheck").events.click();
  assert.equal(calls[1][0], "/asr/settings/siliconflow/check");
  assert.equal(calls[1][1].body, undefined);
});
test("account reset clears secrets and ignores a late response from the former account", async () => {
  let resolve; const v = view(() => new Promise(r => { resolve = r; }));
  v.el("asrApiKey").value = "private-account-a";
  const pending = v.submit();
  v.app.reset(); v.app.load(config());
  resolve(config(true)); await pending;
  assert.equal(v.el("asrApiKey").value, "");
  assert.equal(v.changes.length, 0);
  assert.equal(v.el("asrSettingsStatus").textContent, "");
});
test("provider change discards unsaved secrets; clear touches only selected provider", async () => {
  const calls = []; const v = view(async (...args) => { calls.push(args); return config(); });
  v.el("asrApiKey").value = "unsaved-sf";
  v.el("asrSettingsProvider").value = "cloudflare";
  v.el("asrSettingsProvider").events.change();
  assert.equal(v.el("asrApiKey").value, "");
  assert.equal(v.el("asrAccountGroup").hidden, false);
  await v.el("asrClear").events.click();
  assert.equal(calls[0][0], "/asr/settings/cloudflare");
  assert.equal(calls[0][1].method, "DELETE");
});

test("paid and fallback authorization are explicit and reset when changing account", async () => {
  const calls=[];const v=view(async(...args)=>{calls.push(args);return config();});
  v.el('asrSettingsProvider').value='siliconflow_qwen';v.el('asrSettingsProvider').events.change();
  assert.equal(v.el('asrPaidGroup').hidden,false);
  assert.equal(v.el('asrPaidAuthorized').checked,false);
  v.el('asrPaidAuthorized').checked=true;v.el('asrFallbackAuthorized').checked=true;
  await v.submit();
  const body=JSON.parse(calls[0][1].body);
  assert.equal(body.paid_authorized,true);assert.equal(body.fallback_authorized,true);
  v.app.reset();assert.equal(v.el('asrPaidAuthorized').checked,false);assert.equal(v.el('asrFallbackAuthorized').checked,false);
});

test("a missing Qwen timestamp model does not block saving the key", async () => {
  const reason = "Qwen 时间戳依赖离线 Whisper，服务器尚未部署模型。";
  const current = config();
  current.providers.push({ id: "siliconflow_qwen", configured: false, configuration_issue: reason, offline_unavailable: true });
  const calls = [];
  const v = view(async (...args) => {
    calls.push(args);
    return { ...current, fields: { siliconflow_qwen: { credential_saved: true, paid_authorized: true } } };
  });
  v.app.load(current);
  v.el("asrSettingsProvider").value = "siliconflow_qwen";
  v.el("asrSettingsProvider").events.change();
  assert.equal(v.el("asrMakeDefault").disabled, true);
  v.el("asrApiKey").value = "private-qwen-key";
  v.el("asrPaidAuthorized").checked = true;
  await v.submit();
  assert.equal(JSON.parse(calls[0][1].body).make_default, false);
  assert.match(v.el("asrSettingsStatus").textContent, /已保存.*Whisper/);
  assert.equal(v.changes[0][1], null);
});

test("formatCompletionNotes reports mixed Qwen + fallback counts transparently", () => {
  const mixed = formatCompletionNotes({
    asr_paid_segments: 50,
    asr_fallback_segments: 284,
    asr_total_segments: 334,
    asr_fallback_provider: "faster_whisper",
    asr_fallback_reason: "quota",
  });
  assert.equal(mixed.length, 1);
  assert.match(mixed[0], /50\/334/);
  assert.match(mixed[0], /触发限流/);
  assert.match(mixed[0], /284/);
  assert.match(mixed[0], /离线 Whisper/);

  const plainFallback = formatCompletionNotes({
    asr_paid_segments: 2,
    asr_fallback_segments: 3,
    asr_total_segments: 5,
    asr_fallback_provider: "siliconflow",
    asr_fallback_reason: "timeout",
  });
  assert.match(plainFallback[0], /2\/5/);
  assert.match(plainFallback[0], /SenseVoiceSmall 免费云端/);

  const fullOffline = formatCompletionNotes({
    asr_paid_segments: 0,
    asr_fallback_segments: 10,
    asr_fallback_provider: "faster_whisper",
  });
  assert.match(fullOffline[0], /离线 Whisper/);
});

test("formatCompletionNotes handles malformed counts and prototype keys safely", () => {
  const badTotal = formatCompletionNotes({
    asr_paid_segments: 1,
    asr_fallback_segments: 2,
    asr_total_segments: "bad",
    asr_fallback_provider: "faster_whisper",
    asr_fallback_reason: "toString",
  });
  assert.equal(badTotal.length, 1);
  assert.match(badTotal[0], /1\/3/);
  assert.doesNotMatch(badTotal[0], /NaN|function/);
  assert.match(badTotal[0], /因请求失败/);

  const hostileObj = formatCompletionNotes({
    asr_paid_segments: 2,
    asr_fallback_segments: 1,
    asr_total_segments: { toString: null },
    asr_fallback_provider: "siliconflow",
    asr_fallback_reason: "constructor",
  });
  assert.equal(hostileObj.length, 1);
  assert.match(hostileObj[0], /2\/3/);
  assert.match(hostileObj[0], /因请求失败/);
});

test("resolveAsrSubmission defaults Qwen to plain text and enforces disabled timestamps", () => {
  assert.deepEqual(
    resolveAsrSubmission({ provider: "siliconflow_qwen", qwenTimestampsChecked: false, qwenTimestampsDisabled: false }),
    { asr_provider: "siliconflow_qwen", asr_require_timestamps: false },
  );
  assert.deepEqual(
    resolveAsrSubmission({ provider: "siliconflow_qwen", qwenTimestampsChecked: true, qwenTimestampsDisabled: false }),
    { asr_provider: "siliconflow_qwen", asr_require_timestamps: true },
  );
  assert.deepEqual(
    resolveAsrSubmission({ provider: "siliconflow_qwen", qwenTimestampsChecked: true, qwenTimestampsDisabled: true }),
    { asr_provider: "siliconflow_qwen", asr_require_timestamps: false },
  );
  assert.deepEqual(
    resolveAsrSubmission({ provider: "siliconflow", qwenTimestampsChecked: true }),
    { asr_provider: "siliconflow", asr_require_timestamps: false },
  );
  assert.deepEqual(
    resolveAsrSubmission({ provider: "faster_whisper", qwenTimestampsChecked: false }),
    { asr_provider: "faster_whisper", asr_require_timestamps: true },
  );
  assert.equal(
    resolveAsrSubmission({ provider: "siliconflow_qwen", blocked: true, useMock: false }),
    null,
  );
});

test("settings panel warns that plain_text_available Qwen still calls paid Qwen before SenseVoice fallback", () => {
  const current = config();
  current.providers.push({
    id: "siliconflow_qwen",
    configured: false,
    configuration_issue: "Qwen 时间戳依赖离线 Whisper。服务器尚未部署离线 Whisper 模型",
    offline_unavailable: true,
    plain_text_available: true,
    fallback_available: true,
  });
  const v = view(async () => current);
  v.app.load(current);
  v.el("asrSettingsProvider").value = "siliconflow_qwen";
  v.el("asrSettingsProvider").events.change();
  assert.match(v.el("asrSettingsSource").textContent, /付费 Qwen/);
  assert.doesNotMatch(v.el("asrSettingsSource").textContent, /^当前会自动使用 SenseVoiceSmall/);
});

test("index.html and app.js wire Qwen plain-text default and optional timestamps toggle", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "web", "index.html"), "utf8");
  const appJs = fs.readFileSync(path.join(__dirname, "..", "web", "app.js"), "utf8");
  assert.match(html, /id="asrQwenTimestampsGroup"/);
  assert.match(html, /id="asrQwenTimestamps"/);
  assert.match(appJs, /asrQwenTimestamps/);
  assert.match(appJs, /resolveAsrSubmission/);
  assert.match(appJs, /formatCompletionNotes/);
});
