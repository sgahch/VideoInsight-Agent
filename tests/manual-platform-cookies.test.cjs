const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');

const platformIds = ['ks', 'dy', 'bili', 'youtube'];
const endpoint = '/cookies/platforms';
const draft = '# Netscape HTTP Cookie File\nsynthetic-fixture';
const status = (platform, value, fields = {}) => ({platform, status: value, ...fields});
const summary = (...rows) => ({platforms: platformIds.map(platform => (
  rows.find(row => row.platform === platform) || status(platform, 'missing')
))});

function setup(request, onActive, location = {protocol: 'https:'}) {
  const {mount} = require('../web/platform-cookies.js');
  function element() {
    return {dataset: {}, value: '', textContent: '', listeners: {},
      setAttribute() {}, focus() {},
      addEventListener(type, listener) { this.listeners[type] = listener; },
      fire(type) { return this.listeners[type]({preventDefault() {}}); },
    };
  }
  const cards = Object.fromEntries(platformIds.map(id => {
    const form = element();
    form.dataset.cookiePlatform = id;
    const controls = {
      textarea: element(), '[data-cookie-submit]': element(), '[data-cookie-clear]': element(),
      '[data-cookie-sync]': element(), '[data-cookie-status]': element(),
      '[data-cookie-metadata]': element(), '[data-cookie-feedback]': element(),
    };
    form.querySelector = selector => controls[selector];
    return [id, {form, input: controls.textarea, clear: controls['[data-cookie-clear]'],
      sync: controls['[data-cookie-sync]'], state: controls['[data-cookie-status]'],
      feedback: controls['[data-cookie-feedback]']}];
  }));
  const refresh = element();
  const refreshFeedback = element();
  const httpsNotice = element();
  const grid = element();
  const sidebarBadge = element();
  const panelElements = {
    '[data-cookie-refresh]': refresh,
    '[data-cookie-refresh-feedback]': refreshFeedback,
    '[data-cookie-https-notice]': httpsNotice,
    '.platform-cookie-grid': grid,
  };
  const panel = {
    querySelectorAll: () => Object.values(cards).map(({form}) => form),
    querySelector: selector => panelElements[selector],
  };
  const controller = mount({panel, request, sidebarBadge, onActive, location});
  controller.setEnabled(true);
  return {cards, controller, refreshFeedback, sidebarBadge, httpsNotice, grid};
}

test('the authorization page links to official sites and has one private form per platform', () => {
  const index = readFileSync('web/index.html', 'utf8');
  const page = index.match(/<section id="cookies"[\s\S]*?<\/section>/)[0];
  assert.match(page, /平台 Cookies 授权/);
  assert.deepEqual([...page.matchAll(/data-cookie-platform="([^"]+)"/g)].map(result => result[1]), platformIds);
  assert.equal((page.match(/<textarea\b/g) || []).length, 4);
  assert.match(page, /https:\/\/cookie-editor\.com\//);
  for (const domain of ['kuaishou.com', 'douyin.com', 'bilibili.com', 'youtube.com']) {
    assert.ok(page.includes(`https://www.${domain}/`));
  }
  assert.doesNotMatch(page, /type="file"|二维码|扫码|Windows 助手|打开登录窗口/);
  const comments = readFileSync('web/comments.html', 'utf8');
  assert.match(comments, /href="\/#cookies"/);
  assert.doesNotMatch(comments, /comment-login\.js|id="cookieForm"|扫码/);
});

test('the HTTP workspace keeps Cookie inputs closed and sends the authorization hash to HTTPS', async () => {
  const navigation = [];
  const secureUrl = 'https://localhost:8444/#cookies';
  const location = {protocol: 'http:', hash: '', replace: url => navigation.push(url)};
  const {cards, controller, grid, httpsNotice} = setup(() => {
    assert.fail('An HTTP workspace must not send a Cookie request');
  }, undefined, location);
  assert.equal(grid.hidden, true);
  assert.equal(httpsNotice.hidden, false);
  assert.equal(cards.dy.input.disabled, true);
  controller.setHttpsUrl(secureUrl);
  assert.deepEqual(navigation, []);
  location.hash = '#cookies';
  await controller.refresh();
  assert.deepEqual(navigation, [secureUrl]);
  cards.dy.input.value = draft;
  await cards.dy.form.fire('submit');
});

test('opening the old HTTP bookmark upgrades it when the HTTPS address loads', () => {
  const navigation = [];
  const secureUrl = 'https://localhost:8444/#cookies';
  const {controller} = setup(() => assert.fail('Unexpected HTTP request'), undefined,
    {protocol: 'http:', hash: '#cookies', replace: url => navigation.push(url)});
  controller.setHttpsUrl(secureUrl);
  assert.deepEqual(navigation, [secureUrl]);
});

test('successful verification only submits and clears the matching platform draft', async () => {
  const calls = [];
  let finish;
  const {cards, controller, sidebarBadge} = setup((url, options) => {
    calls.push([url, options]);
    if (!options.method) return summary();
    return new Promise(resolve => { finish = resolve; });
  });
  await controller.refresh();
  cards.ks.input.value = draft;
  cards.bili.input.value = 'other draft';
  const verifying = cards.ks.form.fire('submit');
  assert.equal(cards.ks.state.dataset.status, 'busy');
  assert.equal(cards.bili.state.dataset.status, 'missing');
  assert.equal(calls.at(-1)[0], `${endpoint}/ks/verify`);
  assert.equal(calls.at(-1)[1].method, 'POST');
  assert.deepEqual(JSON.parse(calls.at(-1)[1].body), {content: draft});
  finish(status('ks', 'active'));
  await verifying;
  assert.equal(cards.ks.input.value, '');
  assert.equal(cards.bili.input.value, 'other draft');
  assert.equal(cards.ks.state.dataset.status, 'active');
  assert.match(sidebarBadge.textContent, /1/);
});

test('failed replacement preserves active authorization and never echoes backend detail', async () => {
  const errors = [
    [400, '导出的域名不匹配 ' + draft, /平台|域名/],
    [422, '匿名 ' + draft, /登录|有效/],
    [429, '平台风控 ' + draft, /风控|验证限制/],
    [503, '网络超时 ' + draft, /网络|超时/],
  ];
  let index = 0;
  const {cards, controller} = setup(async (url, options) => {
    if (!options.method) return summary(status('dy', 'active'));
    const [httpStatus, detail] = errors[index++];
    throw Object.assign(new Error(detail), {status: httpStatus});
  });
  await controller.refresh();
  for (const [, , message] of errors) {
    cards.dy.input.value = draft;
    await cards.dy.form.fire('submit');
    assert.equal(cards.dy.state.dataset.status, 'active');
    assert.match(cards.dy.feedback.textContent, message);
    assert.doesNotMatch(cards.dy.feedback.textContent, /synthetic-fixture/);
  }
});

test('sync and revocation retries use the selected platform without resubmitting the draft', async () => {
  const calls = [], active = [];
  let revoked = false;
  const {cards, controller} = setup(async (url, options) => {
    calls.push([url, options.method, options.body]);
    if (!options.method) return summary();
    if (url.endsWith('/verify')) return status('bili', 'pending_sync', {sync_pending: true});
    if (options.method === 'DELETE') {
      revoked = true;
      return status('bili', 'revoked', {sync_pending: true});
    }
    return status('bili', revoked ? 'revoked' : 'active');
  }, platform => active.push(platform));
  await controller.refresh();
  cards.bili.input.value = draft;
  await cards.bili.form.fire('submit');
  assert.equal(cards.bili.state.dataset.status, 'pending_sync');
  assert.equal(cards.bili.input.value, '');
  assert.equal(cards.bili.sync.hidden, false);
  assert.deepEqual(active, []);
  await cards.bili.sync.fire('click');
  assert.equal(cards.bili.state.dataset.status, 'active');
  assert.deepEqual(active, ['bili']);
  await cards.bili.clear.fire('click');
  assert.equal(cards.bili.state.dataset.status, 'revoked');
  assert.equal(cards.bili.sync.hidden, false);
  await cards.bili.sync.fire('click');
  assert.equal(cards.bili.sync.hidden, true);
  assert.deepEqual(calls.slice(-3), [
    [`${endpoint}/bili/sync`, 'POST', undefined],
    [`${endpoint}/bili`, 'DELETE', undefined],
    [`${endpoint}/bili/sync`, 'POST', undefined],
  ]);
});

test('a stale status refresh or response from a former account cannot restore a credential', async () => {
  let finishRefresh, finishVerify;
  const active = [];
  const {cards, controller} = setup((url, options) => {
    if (!options.method) return new Promise(resolve => { finishRefresh = resolve; });
    return new Promise(resolve => { finishVerify = resolve; });
  }, platform => active.push(platform));
  const refreshing = controller.refresh();
  cards.youtube.input.value = draft;
  const verifying = cards.youtube.form.fire('submit');
  finishVerify(status('youtube', 'active'));
  await verifying;
  finishRefresh(summary());
  await refreshing;
  assert.equal(cards.youtube.state.dataset.status, 'active');

  cards.ks.input.value = draft;
  cards.bili.input.value = draft;
  const previousAccount = cards.ks.form.fire('submit');
  controller.setEnabled(false);
  assert.equal(cards.ks.input.value, '');
  assert.equal(cards.bili.input.value, '');
  assert.equal(cards.ks.input.disabled, true);
  controller.setEnabled(true);
  const newAccount = controller.refresh();
  finishRefresh(summary(status('bili', 'expired')));
  await newAccount;
  finishVerify(status('ks', 'active'));
  await previousAccount;
  assert.equal(cards.ks.state.dataset.status, 'missing');
  assert.equal(cards.youtube.state.dataset.status, 'missing');
  assert.equal(cards.bili.state.dataset.status, 'expired');
  assert.deepEqual(active, ['youtube']);
});
