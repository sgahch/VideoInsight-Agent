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

test("selects a real subtitle start for screenshots without inventing positions", () => {
  const script = path.join(__dirname, "..", "web", "study.js");
  assert.ok(fs.existsSync(script));
  const { findFrameAnchor } = require(script);
  const anchors = [{ id: 2, start: 59.5, end: 61.25 }, { id: 3, start: 62.5, end: 63.5 }];
  assert.equal(findFrameAnchor(anchors, "1:00").id, 2);
  assert.equal(findFrameAnchor(anchors, "1:02.5").id, 3);
  assert.equal(findFrameAnchor(anchors, "1:01.8"), null);
  assert.equal(findFrameAnchor(anchors, "0:64"), null);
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
