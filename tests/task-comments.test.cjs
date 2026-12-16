const {test} = require('node:test');
const assert = require('node:assert/strict');

function createDom() {
  function node(tag) {
    const el = {
      tagName: tag.toUpperCase(),
      textContent: '',
      className: '',
      hidden: false,
      disabled: false,
      value: '',
      href: '',
      children: [],
      attributes: {},
      setAttribute(k, v) { this.attributes[k] = v; },
      removeAttribute(k) { delete this.attributes[k]; },
      append(...items) {
        for (const item of items) {
          this.children.push(item);
          if (tag === 'select' && !this.value && item.value) this.value = item.value;
        }
      },
      replaceChildren(...items) { this.children = [...items]; },
    };
    return el;
  }
  const scheduled = [];
  const win = {
    setTimeout(fn) { scheduled.push(fn); return scheduled.length; },
    clearTimeout() {},
  };
  global.window = win;
  global.document = {createElement: node};
  global.CommentUtils = {
    withTaskId: (url) => url,
    needsCookieAuthorization: () => false,
    exportLinks: () => ({all: '/export/all', filtered: '/export/filtered'}),
  };
  delete require.cache[require.resolve('../web/task-comments.js')];
  const {mount} = require('../web/task-comments.js');
  return {box: node('div'), mount, scheduled};
}

test('keeps polling when retry_pending is true even while job status is still blocked', async () => {
  const {box, mount, scheduled} = createDom();
  let step = 0;
  const controller = mount(box, {
    jobId: '0'.repeat(32),
    request: async (url, options = {}) => {
      if (options.method === 'POST') return {status: 'blocked', retry_pending: true};
      if (url.includes('/comments?')) return {items: [], total: 0};
      step++;
      if (step === 1) return {status: 'blocked', retry_pending: false, total: 0, roots: 0, replies: 0, message: '抖音要求人机验证'};
      if (step === 2) return {status: 'blocked', retry_pending: true, total: 0, roots: 0, replies: 0, message: '已登记继续请求'};
      return {status: 'completed', retry_pending: false, total: 1, roots: 1, replies: 0, message: '完成'};
    },
    renderComment: (row) => ({textContent: row.content}),
    onMissing: () => {},
  });
  controller.setActive(true);
  await new Promise(r => setImmediate(r));
  assert.equal(scheduled.length, 0);

  const actions = box.children[3];
  const retryBtn = actions.children[3];
  await retryBtn.onclick();
  assert.equal(scheduled.length, 1, 'must keep polling while retry_pending is true');
});

test('refetches comments once when parallel fetch returns completed job with total > 0 but empty page', async () => {
  const {box, mount} = createDom();
  let commentCalls = 0;
  const controller = mount(box, {
    jobId: '1'.repeat(32),
    request: async (url) => {
      if (url.includes('/comments?')) {
        commentCalls++;
        return commentCalls === 1
          ? {items: [], total: 0}
          : {items: [{content: '下雪天见一面吧'}], total: 1};
      }
      return {status: 'completed', retry_pending: false, total: 1, roots: 1, replies: 0, message: '完成'};
    },
    renderComment: (row) => ({textContent: row.content}),
    onMissing: () => {},
  });
  controller.setActive(true);
  await new Promise(r => setImmediate(r));
  assert.equal(commentCalls, 2);
  const list = box.children[4];
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].textContent, '下雪天见一面吧');
});

test('retries polling up to 3 times if first GET right after clicking resume fails transiently', async () => {
  const {box, mount, scheduled} = createDom();
  let failOnce = false;
  const controller = mount(box, {
    jobId: '2'.repeat(32),
    request: async (url, options = {}) => {
      if (options.method === 'POST') {
        failOnce = true;
        return {status: 'queued', retry_pending: false};
      }
      if (failOnce) {
        failOnce = false;
        throw new Error('temporary network blip');
      }
      if (url.includes('/comments?')) return {items: [], total: 0};
      return {status: 'blocked', retry_pending: false, total: 0, roots: 0, replies: 0, message: '抖音要求人机验证'};
    },
    renderComment: (row) => ({textContent: row.content}),
    onMissing: () => {},
  });
  controller.setActive(true);
  await new Promise(r => setImmediate(r));
  assert.equal(scheduled.length, 0);

  const retryBtn = box.children[3].children[3];
  await retryBtn.onclick();
  assert.equal(scheduled.length, 1, 'must schedule recovery poll after post-resume transient failure');
});
