const { test } = require("node:test");
const assert = require("node:assert/strict");
const { parseMarkdownBlocks, buildCardPages, stripInline } = require("../web/share-card.js");

test("share-card strips inline markdown cleanly while preserving code identifiers", () => {
  assert.equal(stripInline("**核心方法** 与 `Redis` 和 user_id / __init__"), "核心方法 与 Redis 和 user_id / __init__");
  assert.equal(stripInline("__重点结论__ [查看文档](https://example.com/a)"), "重点结论 查看文档");
});

test("share-card parses headings, bullets, quotes and paginates long summaries safely", () => {
  const md = [
    "## **核心总结**",
    "- 第一点：缓存复用节省下载流量",
    "- 第二点：离线 Whisper 兜底 429 限流",
    "```python",
    "# ignored code fence",
    "```",
    "> 引用说明",
  ].join("\n");
  const blocks = parseMarkdownBlocks(md);
  assert.equal(blocks.length, 4);
  assert.equal(blocks[0].kind, "heading");
  assert.equal(blocks[0].text, "核心总结");
  assert.equal(blocks[1].kind, "bullet");
  assert.equal(blocks[3].kind, "quote");

  const longBlocks = Array.from({ length: 80 }, (_, i) => ({
    kind: "paragraph",
    text: `第 ${i + 1} 段分析内容，用于验证超长卡片会自动按页面高度上限分页并保留水印。`,
  }));
  const pages = buildCardPages(longBlocks, {
    width: 880,
    paddingX: 80,
    maxPageBodyHeight: 800,
    measure: (text, size) => text.length * size * 0.65,
  });
  assert.ok(pages.length >= 4, `Expected multi-page split, got ${pages.length}`);
  assert.equal(pages.reduce((sum, p) => sum + p.items.length, 0), 80);
});

test("share-card splits single oversized paragraph across pages and redacts sensitive tokens", () => {
  const redaction = stripInline("调试 sk-abcdefghijklmnop ?task_id=123&xsec_token=xyz 路径 /tmp/video/abc.wav");
  assert.ok(!redaction.includes("sk-abcdefghijklmnop"));
  assert.ok(!redaction.includes("xsec_token=xyz"));
  assert.ok(!redaction.includes("task_id=123"));
  assert.ok(!redaction.includes("/tmp/video/abc.wav"));

  // Exact standalone key=value regression sample
  const standalone = stripInline("task_id=abc /tmp/demo xsec_token=dummy");
  assert.ok(!standalone.includes("=abc"), standalone);
  assert.ok(!standalone.includes("/tmp/demo"), standalone);
  assert.ok(!standalone.includes("=dummy"), standalone);

  const megaParagraph = [{ kind: "paragraph", text: "这是一段非常长的连续分析文本。".repeat(300) }];
  const pages = buildCardPages(megaParagraph, {
    width: 880,
    paddingX: 80,
    maxPageBodyHeight: 800,
    maxPages: 12,
    measure: (text, size) => text.length * size * 0.65,
  });
  assert.ok(pages.length >= 3 && pages.length <= 12, `Expected 3..12 pages, got ${pages.length}`);
  for (const page of pages) {
    assert.ok(page.bodyHeight <= 860, `Page height exceeded budget: ${page.bodyHeight}`);
  }
});
