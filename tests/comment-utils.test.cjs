const {test} = require("node:test");
const assert = require("node:assert/strict");
require("../web/comment-utils.js");
const {timestamp, flatten, select} = globalThis.CommentUtils;

test("export format applies to full and filtered downloads without leaking page limits", () => {
  const input = new URLSearchParams({sort:"likes",scope:"roots",top:"10",offset:"100",limit:"20"});
  const links = globalThis.CommentUtils.exportLinks("a".repeat(32), "xlsx", input);
  const full = new URL(links.all, "http://localhost");
  const filtered = new URL(links.filtered, "http://localhost");
  assert.deepEqual(Object.fromEntries(full.searchParams), {format:"xlsx"});
  assert.deepEqual(Object.fromEntries(filtered.searchParams), {sort:"likes",scope:"roots",top:"10",format:"xlsx"});
  assert.equal(input.get("offset"), "100");
  assert.equal(globalThis.CommentUtils.exportLinks("job", "csv").all, "/comment-api/jobs/job/export?format=csv");
});

test("engine labels distinguish persisted API jobs and local imports while supporting old jobs", () => {
  const {engineLabel} = globalThis.CommentUtils;
  assert.equal(engineLabel({engine:"bilibili_api"}), "B站 API");
  assert.equal(engineLabel({engine:"mediacrawler"}), "MediaCrawler");
  assert.equal(engineLabel({}), "MediaCrawler");
  assert.equal(engineLabel({engine:"bilibili_api",source:"local-browser"}), "本机浏览器导入");
  assert.equal(engineLabel({engine:"<script>"}), "未知引擎");
});

test("only supported comment jobs with a login problem prompt for platform authorization", () => {
  const {needsCookieAuthorization} = globalThis.CommentUtils;
  for (const platform of ["ks", "dy", "bili"]) {
    assert.equal(needsCookieAuthorization({platform, status: "needs_login"}), true);
  }
  assert.equal(needsCookieAuthorization({platform: "bili", status: "blocked", message: "平台风控"}), false);
  assert.equal(needsCookieAuthorization({platform: "dy", status: "blocked", message: "请重新扫码"}), true);
  assert.equal(needsCookieAuthorization({platform: "xhs", status: "needs_login"}), false);
});

test("timestamps normalize seconds, milliseconds, ISO, missing and invalid times", () => {
  assert.equal(timestamp(1700000000), 1700000000000);
  assert.equal(timestamp("1700000000000"), 1700000000000);
  assert.equal(timestamp("2025-01-01T08:00:00+08:00"), timestamp("2025-01-01 00:00:00"));
  for (const value of [null, undefined, "", 0, "0", "invalid", "Infinity"]) assert.equal(timestamp(value), null);
});

const comments = Array.from({length:125}, (_, i) => ({
  comment_id:String(i), like_count:i, create_time:1700000000+i, sub_comments:[],
}));
comments[0].sub_comments = [
  {comment_id:"a", parent_comment_id:"0", like_count:1000, create_time:1700000200000, sub_comments:[
    {comment_id:"b", parent_comment_id:"a", like_count:999, create_time:"2025-01-01T00:00:00Z"},
  ]},
];

test("global top ten is selected before pagination and respects the comment scope", () => {
  assert.deepEqual(select(comments, "top10", "roots").map(c => c.comment_id),
    Array.from({length:10}, (_, i) => String(124-i)));
  assert.equal(select(comments, "top10", "all")[0].comment_id, "a");
  assert.equal(select(comments, "top10", "replies").length, 2);
  assert.equal(comments[0].comment_id, "0");
});

test("latest is numeric and flattened replies retain their root and direct target", () => {
  assert.equal(select(comments, "newest", "all")[0].comment_id, "b");
  const rows=flatten(comments);
  assert.equal(rows.length,127);
  assert.equal(rows[2].root_comment_id,"0");
  assert.equal(rows[2].parent_comment_id,"a");
});
