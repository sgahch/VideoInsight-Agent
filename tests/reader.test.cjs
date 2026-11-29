const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { FakeWindow, makeDocument } = require('./dom-fake.cjs');

function api() {
  assert.ok(fs.existsSync(require.resolve('../web/index.html').replace('index.html', 'reader.js')), 'reader UI module is missing');
  require('../web/reader.js');
  return globalThis.VideoReader;
}

function makeBlocks(n, { untimed = false, tailText = null } = {}) {
  return Array.from({ length: n }, (_, i) => ({
    id: `S${i + 1}`,
    text: i === n - 1 && tailText !== null ? tailText : `第${i + 1}段原文内容，用于阅读定位与搜索验证。`,
    start: untimed ? null : i * 5,
    end: untimed ? null : i * 5 + 5,
  }));
}

function makeMedia() {
  const doc = makeDocument();
  const media = doc.createElement('audio');
  media.currentTime = 0;
  media.duration = 10;
  media.paused = true;
  media.playCalls = 0;
  media.play = function () { this.playCalls += 1; this.paused = false; };
  media.pauseCalls = 0;
  media.pause = function () { this.pauseCalls += 1; this.paused = true; };
  return media;
}

function setup({ blocks, media = makeMedia(), onSelection, onActiveBlock, onFollowChange } = {}) {
  const doc = makeDocument();
  const root = doc.createElement('div');
  const win = new FakeWindow();
  const reader = api().create({ document: doc, root, scrollRoot: win, media, onSelection, onActiveBlock, onFollowChange });
  return { doc, root, win, media, reader };
}

test('reader renders a bounded window and keeps the full text outside the DOM', () => {
  const blocks = makeBlocks(10000);
  const { root, reader } = setup({ blocks });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  const rendered = root.querySelectorAll('.reader-block');
  assert.equal(rendered.length <= 100, true, '首屏原文 DOM 应不超过 100 块');
  assert.equal(rendered.length > 0, true);
  assert.equal(reader.getText(), blocks.map((b) => b.text).join('\n'), '原文拼接不受窗口影响');
  assert.equal(rendered.length, root.querySelectorAll('.reader-block').length);
});

test('literal search is safe for HTML-like and regex-like input and clears on empty query', () => {
  const blocks = [
    { id: 'S1', text: '包含 <img src=x onerror=alert(1)> 的文本', start: null, end: null },
    { id: 'S2', text: '正则 [.*] 和 emoji 😀 结尾', start: null, end: null },
  ];
  const { root, reader } = setup({ blocks });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  assert.equal(reader.search('[.*]').matches.length, 1, '字面搜索不把输入当正则');
  assert.equal(root.querySelectorAll('img').length, 0, '包含 <img> 的文本不能创建元素');
  assert.equal(reader.search('😀').matches.length, 1, 'emoji 可以命中');
  assert.equal(reader.search('没有这个词').matches.length, 0);
  assert.equal(reader.search('').matches.length, 0, '空查询清除');
});

test('search reaches matches outside the rendered window and nextMatch navigates', () => {
  const blocks = makeBlocks(10000, { tailText: '尾部独有的目标句子，只在最后一块出现。' });
  const { root, reader } = setup({ blocks });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  const result = reader.search('尾部独有的目标句子');
  assert.equal(result.matches.length, 1);
  assert.equal(result.matches[0].block_id, 'S10000');
  assert.equal(root.querySelectorAll('.reader-block').some((b) => b.dataset.blockId === 'S10000'), true, '命中块应被加入渲染窗口');
  assert.equal(root.querySelector('.reader-block[data-block-id="S10000"]').scrolledIntoView > 0, true);
  assert.equal(reader.search('不存在的词').matches.length, 0);
  assert.equal(reader.nextMatch(1), false);
});

test('locate validates version and block ids, seeks media without playing, and untimed blocks stay text-only', () => {
  const media = makeMedia();
  media.duration = 100;
  const blocks = makeBlocks(10);
  const { root, reader } = setup({ blocks, media });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  assert.equal(reader.locate({ document_version: 'v0', block_ids: ['S1'] }), false, '版本不符不能定位');
  assert.equal(reader.locate({ document_version: 'v1', block_ids: ['S99'] }), false, '非法块不能定位');
  assert.equal(reader.locate({ document_version: 'v1', block_ids: ['S10'] }, { seekMedia: true }), true);
  assert.equal(media.currentTime, 45, '应跳到 S10 的 start');
  assert.equal(media.playCalls, 0, '定位播放不得自动播放');
  assert.equal(media.pauseCalls, 0, '定位不得改变播放/暂停状态');
  assert.equal(root.querySelector('.reader-block[data-block-id="S10"]').scrolledIntoView > 0, true);

  const media2 = makeMedia();
  const { root: root2, reader: reader2 } = setup({ blocks: makeBlocks(3, { untimed: true }), media: media2 });
  reader2.load({ task_id: 't2', document_version: 'v1', blocks: makeBlocks(3, { untimed: true }) });
  assert.equal(reader2.locate({ document_version: 'v1', block_ids: ['S3'] }, { seekMedia: true }), true);
  assert.equal(media2.currentTime, 0, '无时间戳不能跳播');
  assert.equal(media2.playCalls, 0);
  assert.equal(root2.querySelectorAll('.reader-time').length, 0, '无时间戳不显示时间按钮');
});

test('time buttons seek without playing and preserve playback state', () => {
  const media = makeMedia();
  const blocks = makeBlocks(3);
  const { root, reader } = setup({ blocks, media });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  const buttons = root.querySelectorAll('.reader-time');
  assert.equal(buttons.length, 3);
  buttons[1].dispatchEvent('click');
  assert.equal(media.currentTime, 5);
  assert.equal(media.playCalls, 0);
  media.paused = false;
  buttons[2].dispatchEvent('click');
  assert.equal(media.currentTime, 10);
  assert.equal(media.playCalls, 0);
  assert.equal(media.pauseCalls, 0, '正在播放时点击时间按钮不能暂停');
});

test('manual scroll and search stop playback following', () => {
  const events = [];
  const blocks = makeBlocks(10);
  const { win, reader } = setup({ blocks, onFollowChange: (v) => events.push(v) });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  reader.setFollowing(true);
  win.scroll(300);
  assert.equal(events.at(-1), false, '手动滚动应停止跟随');
  reader.setFollowing(true);
  reader.search('第2段');
  assert.equal(events.at(-1), false, '搜索应停止跟随');
});

test('following marks the active block during playback', () => {
  const active = [];
  const media = makeMedia();
  const blocks = makeBlocks(4);
  const { root, reader } = setup({ blocks, media, onActiveBlock: (a) => active.push(a) });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  reader.setFollowing(true);
  media.currentTime = 7;
  media.dispatchEvent('timeupdate');
  assert.deepEqual(active.at(-1), { block_id: 'S2', seconds: 7 });
  assert.ok(root.querySelector('.reader-block[data-block-id="S2"]').classList.contains('reader-active'));
});

test('loading a new document starts from the first block with a stale height cache', () => {
  const blocks = makeBlocks(3);
  const { root, reader } = setup({ blocks });
  // 先加载一个 100 块的文档并把已测高度抬高，再在隐藏状态（标签未激活）加载新文档
  reader.load({ task_id: 'big', document_version: 'v1', blocks: makeBlocks(100) });
  root.querySelectorAll('.reader-block').forEach((el) => { el.offsetHeight = 2000; });
  reader.refresh();
  root.offsetHeight = 0; // 模拟切换任务时逐字稿标签未激活
  reader.load({ task_id: 'small', document_version: 'v2', blocks });
  const rendered = root.querySelectorAll('.reader-block');
  assert.equal(rendered.length, 3, '新文档全部块都应渲染');
  assert.equal(rendered[0].dataset.blockId, 'S1', '窗口必须从第一块开始');
  assert.equal(reader.getText(), blocks.map((b) => b.text).join('\n'));
});

test('scroll events after a search keep reporting the current match block', async (t) => {
  t.mock.timers.enable({ apis: ['Date'] });
  const active = [];
  const blocks = makeBlocks(10);
  const { win, reader } = setup({ blocks, onActiveBlock: (a) => active.push(a) });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  reader.search('第10段');
  assert.equal(active.at(-1).block_id, 'S10');
  t.mock.timers.setTime(1000); // 越过程序滚动守卫，模拟定位后的迟到滚动事件
  win.scroll(200);
  win.scroll(300);
  assert.equal(active.at(-1).block_id, 'S10', '搜索后的滚动事件不得把位置改写到前面的块');
  t.mock.timers.reset();
});

test('selection uses real buttons and reports the current anchor', () => {
  const selections = [];
  const blocks = makeBlocks(3);
  const { root, reader } = setup({ blocks, onSelection: (a) => selections.push(a) });
  reader.load({ task_id: 't', document_version: 'v1', blocks });
  const first = root.querySelector('.reader-select');
  assert.ok(first, '整块选择必须使用真实按钮');
  first.dispatchEvent('click');
  assert.deepEqual(selections.at(-1), { document_version: 'v1', block_ids: ['S1'] });
  first.dispatchEvent('click');
  assert.deepEqual(selections.at(-1), { document_version: 'v1', block_ids: [] }, '再次点击取消选择');
});
