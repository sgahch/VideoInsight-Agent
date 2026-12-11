(() => {
  "use strict";
  function timestamp(value) {
    if (value === null || value === undefined || value === "" || value === 0 || value === "0") return null;
    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
      return numeric > 0 ? (numeric >= 100000000000 ? numeric : numeric * 1000) : null;
    }
    const text = String(value).trim();
    const zoned = /(?:Z|[+-]\d{2}:\d{2})$/i.test(text);
    const parsed = Date.parse(zoned ? text : `${text.replace(" ", "T")}Z`);
    return Number.isFinite(parsed) ? parsed : null;
  }
  function formatTime(value) {
    const time = timestamp(value);
    return time === null ? "时间未知" : new Date(time).toLocaleString("zh-CN", {hour12: false});
  }
  function flatten(comments) {
    const rows = [], seen = new Set();
    function visit(items, root = null) {
      for (const item of items) {
        if (seen.has(item.comment_id)) continue;
        seen.add(item.comment_id);
        rows.push({...item, root_comment_id: root});
        visit(item.sub_comments || [], root || item.comment_id);
      }
    }
    visit(comments);
    return rows;
  }
  function select(comments, sort, scope) {
    const rows = scope === "roots" ? [...comments] :
      flatten(comments).filter(item => scope !== "replies" || item.root_comment_id !== null);
    const newest = (a, b) => (timestamp(b.create_time) ?? -Infinity) - (timestamp(a.create_time) ?? -Infinity);
    if (sort === "likes" || sort === "top10") {
      rows.sort((a, b) => (Number(b.like_count) || 0) - (Number(a.like_count) || 0) || newest(a, b) || String(a.comment_id).localeCompare(String(b.comment_id)));
    } else if (sort === "newest") {
      rows.sort((a, b) => newest(a, b) || String(a.comment_id).localeCompare(String(b.comment_id)));
    }
    return sort === "top10" ? rows.slice(0, 10) : rows;
  }
  function engineLabel(job) {
    if (job.source === "local-browser") return "本机浏览器导入";
    if (job.engine === "bilibili_api") return "B站 API";
    return !job.engine || job.engine === "mediacrawler" ? "MediaCrawler" : "未知引擎";
  }
  function needsCookieAuthorization(job) {
    if (!["ks", "dy", "bili"].includes(job.platform)) return false;
    return job.status === "needs_login" || (job.status === "blocked" &&
      /扫码|(?:授权|登录态|cookies?).*(?:过期|失效|不可用)/i.test(job.message || ""));
  }
  function exportLinks(jobId, format, filters = new URLSearchParams()) {
    const base = `/comment-api/jobs/${encodeURIComponent(jobId)}/export`;
    const params = new URLSearchParams(filters);
    params.delete("offset");params.delete("limit");params.set("format", format);
    return {all:`${base}?${new URLSearchParams({format})}`,filtered:`${base}?${params}`};
  }
  function withTaskId(url, taskId) {
    if (!taskId) return url;
    const separator = url.includes("?") ? "&" : "?";
    return `${url}${separator}${new URLSearchParams({task_id: taskId})}`;
  }
  globalThis.CommentUtils = {timestamp, formatTime, flatten, select, engineLabel, needsCookieAuthorization, exportLinks, withTaskId};
})();
