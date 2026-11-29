// 长稿阅读基准：真实 Ego 浏览器 + 隔离夹具。输出 report.json / report.md。
// 运行：ego-browser nodejs -e "await import('<绝对路径>')"（夹具 active.json 就绪后）。
import fs from 'node:fs/promises';
const root = 'C:/Users/Ynchen/Desktop/VideoInsight Agent/.worktrees/reading-workspace/';
const fixture = JSON.parse(await fs.readFile(root + 'output/reading-fixture/active.json', 'utf8'));

const WARMUP = 5;
const SAMPLES = 30;
const p95 = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * 0.95) - 1)];
};
const median = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.floor(sorted.length / 2)];
};

const spaces = await listTaskSpaces();
const prior = spaces.find((s) => s.name === 'VideoInsight 阅读验收');
const task = !prior ? await taskSpace('VideoInsight 阅读验收')
  : prior.ownership === 'user' ? await claimTaskSpace(prior.id) : await taskSpace(prior.id);
const managed = await task.pages();
const page = managed[0] ?? await task.adopt((await task.tabs())[0].page);

const environment = {
  userAgent: await page.evaluate(() => navigator.userAgent),
  platform: await page.evaluate(() => navigator.platform),
  viewport: { width: 1440, height: 900 },
  fixture: 'tests/reading_browser_server.py (isolated, mock-only)',
  sampledAt: new Date().toISOString(),
};
await page.cdp('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });

// 记录网络字节与文档请求次数（当前文档的 resource timeline，导航后仍可用）
await page.goto(fixture.base_url);
await page.evaluate(() => localStorage.setItem('videoinsight_client_id', 'reading-browser'));
const benchTask = fixture.tasks.bench;
const startedAt = performance.now();
await page.goto(fixture.base_url + '/view/' + benchTask);
await page.waitForFunction((id) => document.querySelector('#taskId')?.textContent === id, benchTask, { timeout: 20000 });
await page.waitForFunction(() => document.querySelectorAll('#transcriptOutput .reader-block').length > 0, undefined, { timeout: 30000 });
const initialInteractiveMs = Math.round(performance.now() - startedAt);
const resources = await page.evaluate(() => performance.getEntriesByType('resource')
  .filter((entry) => entry.name.includes('/tasks/') || entry.name.endsWith('/document'))
  .map((entry) => ({ name: entry.name, bytes: entry.transferSize || entry.encodedBodySize || 0 })));

const metrics = await page.evaluate(async () => {
  console.log('bench: baseline phase');
  const reader = window.readingBench?.getReader();
  const doc = window.readingBench?.getDoc();
  if (!reader || !doc) throw new Error('readingBench hook missing');
  const blocks = doc.blocks.length;
  const version = doc.document_version;
  const peakDom = () => document.querySelectorAll('#transcriptOutput .reader-block').length;
  const initialDom = peakDom();
  // baseline：同一稿完整渲染到独立测试容器（不修改产品默认行为）
  const container = document.createElement('div');
  container.style.cssText = 'position:absolute;left:-99999px;visibility:hidden';
  document.body.append(container);
  const fragment = document.createDocumentFragment();
  const t0 = performance.now();
  for (let i = 0; i < blocks; i += 1) {
    const item = document.createElement('p');
    item.textContent = doc.blocks[i].text;
    fragment.append(item);
  }
  container.append(fragment);
  const baselineRenderMs = performance.now() - t0;
  const baselineDom = container.children.length;
  container.remove();
  console.log('bench: baseline done ' + baselineDom);
  return { blocks, version, initialDom, peakDom: peakDom(), baselineDom,
           baselineRenderMs: Math.round(baselineRenderMs * 100) / 100 };
});

const batch = async (code, count, label) => {
  console.log('bench: batch ' + label + ' start');
  const values = await page.evaluate(async ({ code, count }) => {
    const fn = new Function(`return (${code})`)();
    const values = [];
    for (let i = 0; i < count; i += 1) {
      const start = performance.now();
      await fn();
      // 以目标实际挂载为完成边界；后台标签下 rAF 被节流，不用于等待绘制。
      await new Promise((resolve) => setTimeout(resolve, 0));
      values.push(performance.now() - start);
    }
    return values;
  }, { code, count });
  console.log('bench: batch ' + label + ' done');
  return values;
};

const searchCode = `async () => {
  const reader = window.readingBench.getReader();
  reader.search(\`第\${window.readingBench.getDoc().blocks.length}段\`);
  if (!document.querySelector('#transcriptOutput mark')) throw new Error('search target not mounted');
}`;
const locateCode = `async () => {
  const reader = window.readingBench.getReader();
  const doc = window.readingBench.getDoc();
  const ok = reader.locate({ document_version: doc.document_version, block_ids: [\`S\${doc.blocks.length}\`] });
  if (!ok) throw new Error('locate failed');
}`;

// 预热
await batch(searchCode, WARMUP, 'warmup-search');
await batch(locateCode, WARMUP, 'warmup-locate');
const searchMs = [];
const locateMs = [];
for (let i = 0; i < 10; i += 1) searchMs.push(...await batch(searchCode, 3, `search-${i}`));
for (let i = 0; i < 10; i += 1) locateMs.push(...await batch(locateCode, 3, `locate-${i}`));
const peakDom = await page.evaluate(() => document.querySelectorAll('#transcriptOutput .reader-block').length);
metrics.searchMs = searchMs;
metrics.locateMs = locateMs;
metrics.peakDom = peakDom;

const report = {
  environment,
  fixture: { base_url: fixture.base_url, bench_task: benchTask, blocks: metrics.blocks },
  network_bytes: {
    resources: resources.map((r) => ({ path: r.name.replace(fixture.base_url, ''), bytes: r.bytes })),
    total: resources.reduce((sum, r) => sum + r.bytes, 0),
  },
  dom_counts: {
    reader_initial_blocks: metrics.initialDom,
    reader_peak_blocks: metrics.peakDom,
    baseline_full_render_blocks: metrics.baselineDom,
    target_first_screen_blocks: '<=100',
  },
  initial_interactive_ms: initialInteractiveMs,
  samples: {
    search_ms: metrics.searchMs.map((v) => Math.round(v * 100) / 100),
    locate_ms: metrics.locateMs.map((v) => Math.round(v * 100) / 100),
  },
  p95: {
    search_ms: Math.round(p95(metrics.searchMs) * 100) / 100,
    locate_ms: Math.round(p95(metrics.locateMs) * 100) / 100,
  },
  median: {
    search_ms: Math.round(median(metrics.searchMs) * 100) / 100,
    locate_ms: Math.round(median(metrics.locateMs) * 100) / 100,
    baseline_full_render_ms: metrics.baselineRenderMs,
  },
  targets: { first_screen_dom_blocks: '<=100', interaction_p95_ms: '<200' },
  limitations: [
    '同一台机器、同一浏览器与视口内对比；p95 用排序最近秩定义，保留原始样本。',
    'baseline 是测试页上的整稿一次性渲染，不修改产品默认渲染路径。',
    '后台标签下 requestAnimationFrame 被节流，交互样本以目标实际挂载为完成边界。',
    '不执行真实下载、ASR 或付费推理。',
  ],
};

// 计划要求的真实采样检查：样本数与 p95 必须在报告里真实成立。
if (report.samples.search_ms.length !== SAMPLES) throw new Error('search sample count mismatch');
if (report.samples.locate_ms.length !== SAMPLES) throw new Error('locate sample count mismatch');
if (!Number.isFinite(report.p95.search_ms) || !Number.isFinite(report.p95.locate_ms)) {
  throw new Error('p95 values must be finite numbers');
}

const runDir = root + 'output/reading-workspace/' + new Date().toISOString().replace(/[:.]/g, '-');
await fs.mkdir(runDir, { recursive: true });
await fs.writeFile(runDir + '/report.json', JSON.stringify(report, null, 2));
const md = [
  `# 长稿阅读基准报告 · ${report.environment.sampledAt}`,
  '',
  `- 环境：${report.environment.userAgent}（${report.environment.platform}），视口 ${report.environment.viewport.width}×${report.environment.viewport.height}`,
  `- 夹具：隔离合成服务（Mock only），固定 ${metrics.blocks} 个规范块`,
  `- 目标：首屏原文 DOM ≤100 块、交互延迟 p95 <200ms`,
  '',
  '## 结果',
  '',
  `| 指标 | 读数 |`,
  `| --- | --- |`,
  `| 首屏交互（导航到首窗渲染） | ${initialInteractiveMs} ms |`,
  `| reader 初始块 DOM | ${metrics.initialDom} |`,
  `| reader 峰值块 DOM | ${metrics.peakDom} |`,
  `| baseline 全量渲染块 DOM | ${metrics.baselineDom} |`,
  `| baseline 全量渲染耗时（中位） | ${metrics.baselineRenderMs} ms |`,
  `| 搜索（尾块命中）p95 | ${report.p95.search_ms} ms |`,
  `| 定位（尾块）p95 | ${report.p95.locate_ms} ms |`,
  `| 网络字节（状态+文档） | ${report.network_bytes.total} B |`,
  '',
  '原始样本与完整字段见 report.json。',
].join('\n');
await fs.writeFile(runDir + '/report.md', md);
console.log('BENCHMARK_OK ' + runDir);
console.log(JSON.stringify({ initialInteractiveMs, initialDom: metrics.initialDom, peakDom: metrics.peakDom,
  baselineDom: metrics.baselineDom, p95Search: report.p95.search_ms, p95Locate: report.p95.locate_ms,
  samples: { search: report.samples.search_ms.length, locate: report.samples.locate_ms.length } }));
