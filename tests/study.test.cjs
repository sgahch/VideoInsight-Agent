const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

test("mind map keeps summary hierarchy and treats code samples as text", () => {
  const script = path.join(__dirname, "..", "web", "study.js");
  assert.ok(fs.existsSync(script));
  const { mindMapTree } = require(script);
  const markdown = ["## 原理", "- 文件指纹", "  - 校验分片", "## 示例",
    "~~~python", "# 示例代码的注释", "~~~", "- 尝试重试"].join("\n");
  assert.deepEqual(mindMapTree(markdown), [
    { text: "原理", children: [{ text: "文件指纹", children: [{ text: "校验分片", children: [] }] }] },
    { text: "示例", children: [{ text: "尝试重试", children: [] }] },
  ]);
});

test("parses the selected video time for screenshots, including fractions and gaps in the subtitles", () => {
  const script = path.join(__dirname, "..", "web", "study.js");
  assert.ok(fs.existsSync(script));
  const { frameSeconds } = require(script);
  assert.equal(frameSeconds("1:00"), 60);
  assert.equal(frameSeconds("1:02.5"), 62.5);
  assert.equal(frameSeconds("1:01.8"), 61.8);
  assert.equal(frameSeconds("0"), 0);
  assert.equal(frameSeconds("0:64"), null);
  assert.equal(frameSeconds("-1"), null);
});

test("feeds the Markmap component an outline with literal labels and no source HTML", () => {
  const { mapMarkdown } = require("../web/study.js");
  const result = mapMarkdown("一段内容", [{ text: "<img src=x>", children: [{ text: "后续主题", children: [] }] }]);
  assert.match(result, /^# 一段内容\n- /);
  assert.ok(!result.includes("<img"));
  assert.match(result, /\n  - 后续主题$/);
});

test("builds Bilibili chapter and comment permalinks from the source and exact ID", () => {
  const { bilibiliTimeLink, bilibiliCommentLink } = require("../web/study.js");
  const source = "https://www.bilibili.com/video/BV15E411p7Da?p=22&spm_id_from=tracking";
  assert.equal(bilibiliTimeLink(source, 370.86), "https://www.bilibili.com/video/BV15E411p7Da/?p=22&t=370");
  assert.equal(bilibiliCommentLink(source, "38412877300000001"),
    "https://www.bilibili.com/video/BV15E411p7Da/?p=22#reply38412877300000001");
  assert.equal(bilibiliCommentLink(source, "comment-1"), null);
  assert.equal(bilibiliTimeLink(source, NaN), null);
  assert.equal(bilibiliTimeLink("https://www.bilibili.com.evil.invalid/video/BV15E411p7Da?p=1", 3), null);
  assert.equal(bilibiliCommentLink("https://www.bilibili.com:1234/video/BV15E411p7Da", "1"), null);
});

test("links a cited reply to its exact recorded ID in the comment center", () => {
  const { commentCenterLink } = require("../web/study.js");
  const job = "a".repeat(32);
  assert.equal(commentCenterLink(job, "7706554069795474697"),
    `/comments?job=${job}&comment=7706554069795474697`);
  assert.equal(commentCenterLink(job, "sequence=2&reply=1"),
    `/comments?job=${job}&comment=sequence%3D2%26reply%3D1`);
  assert.equal(commentCenterLink("not-a-job", "42"), null);
});

test("uses source chapters as a browsable mind map even for transcript-only tasks", () => {
  const { chapterMap } = require("../web/study.js");
  const location = { id: 4, paragraph: 3, offset: 40, anchor_text: "缓存原文", start: null,
    title: "缓存", summary: "讨论缓存何时失效。", excerpt: "缓存原文句子。" };
  assert.deepEqual(chapterMap([location]), [
    { text: "缓存", anchor: location, children: [{ text: "讨论缓存何时失效。", children: [] }] },
  ]);
  assert.equal(chapterMap([{ ...location, summary: "" }])[0].children[0].text, "缓存原文句子。");
});

test("interactive mind map gives only verified chapter IDs an in-page source link", () => {
  const { mapMarkdown } = require("../web/study.js");
  const nodes = [
    { text: "缓存", anchor: { id: 4 }, children: [] },
    { text: "外部内容", anchor: { id: "javascript:bad()" }, children: [] },
  ];
  assert.equal(mapMarkdown("目录", nodes, { sourceLinks: true }),
    "# 目录\n- [缓存](#study-source-4)\n- 外部内容");
  assert.equal(mapMarkdown("目录", nodes), "# 目录\n- 缓存\n- 外部内容");
});

test("mindMapTree strips inline emphasis safely and preserves code identifiers", () => {
  const { mindMapTree, hasStructuredTree } = require("../web/study.js");
  const markdown = [
    "## **核心原理**",
    "- __主要结论__",
    "- 使用 `Redis` 缓存 user_id 和 __init__",
    "- 计算 2 * 3 与 [文档](https://example.com/docs)",
  ].join("\n");
  const tree = mindMapTree(markdown);
  assert.deepEqual(tree, [
    {
      text: "核心原理",
      children: [
        { text: "主要结论", children: [] },
        { text: "使用 Redis 缓存 user_id 和 __init__", children: [] },
        { text: "计算 2 * 3 与 文档", children: [] },
      ],
    },
  ]);
  assert.equal(hasStructuredTree(tree), true);
  assert.equal(hasStructuredTree([{ text: "孤立标题", children: [] }]), false);
  assert.equal(hasStructuredTree([{ text: "一", children: [] }, { text: "二", children: [] }]), true);
});
