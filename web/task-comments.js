(() => {
  "use strict";

  const PAGE_SIZE = 20;
  const IN_PROGRESS = new Set(["queued", "running"]);
  const STATUS = {
    queued: "评论抓取排队中", running: "正在抓取评论", completed: "评论抓取完成",
    needs_login: "评论授权需要更新", blocked: "抓取需要处理", partial: "已抓取部分评论",
    failed: "评论抓取失败", cancelled: "评论抓取已停止", interrupted: "评论抓取待继续",
  };

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function button(text) {
    const node = element("button", text, "btn btn-secondary");
    node.type = "button";
    return node;
  }

  function field(toolbar, name, options) {
    const label = element("label", name);
    const select = element("select");
    select.setAttribute("aria-label", name);
    for (const [value, text] of options) {
      const option = element("option", text);
      option.value = value;
      select.append(option);
    }
    label.append(select);
    toolbar.append(label);
    return select;
  }

  function mount(box, {jobId, taskId, sourceTaskId, request, renderComment, onMissing}) {
    const status = element("div", "正在读取评论…", "comments-summary");
    status.setAttribute("role", "status");
    const problem = element("p", "", "comments-empty");
    problem.setAttribute("role", "alert");
    problem.hidden = true;
    const toolbar = element("div", "", "comments-filter-toolbar");
    const sort = field(toolbar, "排序", [["likes", "最热"], ["newest", "最新"], ["top10", "热评前 10"], ["collected", "采集顺序"]]);
    const scope = field(toolbar, "范围", [["roots", "一级评论"], ["all", "全部评论"], ["replies", "仅子评论"]]);
    const format = field(toolbar, "导出格式", [["xlsx", "Excel"], ["csv", "CSV"], ["jsonl", "JSONL"]]);
    const exportAll = element("a", "导出全部", "btn btn-secondary");
    const exportFiltered = element("a", "导出当前筛选", "btn btn-secondary");
    exportAll.hidden = exportFiltered.hidden = true;
    const actions = element("div", "", "comments-actions");
    const refresh = button("刷新评论");
    const retry = button("继续抓取");
    const verify = element("a", "前往评论中心验证", "btn btn-secondary");
    verify.hidden = true;
    retry.hidden = true;
    const authorize = element("a", "更新平台授权", "btn btn-secondary");
    authorize.href = "/#cookies";
    authorize.hidden = true;
    actions.append(refresh, authorize, verify, retry, exportAll, exportFiltered);
    const list = element("ul", "", "comment-list");
    const navigation = element("div", "", "comments-actions");
    const previous = button("上一页");
    const next = button("下一页");
    const pageLabel = element("span", "", "comments-summary");
    navigation.append(previous, pageLabel, next);
    navigation.hidden = true;
    box.replaceChildren(status, problem, toolbar, actions, list, navigation);

    let active = false, offset = 0, timer, currentRequest, lastPageKey;
    let disposed = false;
    let pendingResumePoll = false, resumeRecoveryCount = 0;
    const jobPath = () => `/comment-api/jobs/${encodeURIComponent(jobId)}`;
    const scoped = (url) => CommentUtils.withTaskId(url, taskId);

    async function inheritedJob(options) {
      const seen = new Set();
      for (let id = sourceTaskId; id && !seen.has(id);) {
        seen.add(id);
        const source = await request(`/tasks/${encodeURIComponent(id)}`, options);
        const diagnostics = source.result?.diagnostics;
        if (diagnostics?.comment_job_id) return {jobId: diagnostics.comment_job_id, taskId: id};
        id = diagnostics?.source_task_id;
      }
      return null;
    }

    function filters() {
      const params = new URLSearchParams({sort: sort.value === "top10" ? "likes" : sort.value, scope: scope.value});
      if (sort.value === "top10") params.set("top", "10");
      return params;
    }

    function updateExport() {
      if (!jobId) return;
      const links = CommentUtils.exportLinks(jobId, format.value, filters());
      exportAll.href = scoped(links.all);
      exportFiltered.href = scoped(links.filtered);
    }

    async function load() {
      if (!active) return;
      window.clearTimeout(timer);
      currentRequest?.abort();
      const controller = new AbortController();
      currentRequest = controller;
      const options = {signal: controller.signal};
      const params = filters();
      const pageOffset = offset;
      params.set("offset", String(pageOffset));
      params.set("limit", String(PAGE_SIZE));
      list.setAttribute("aria-busy", "true");
      previous.disabled = next.disabled = true;
      let shouldPoll = false;
      try {
        if (!jobId) {
          const inherited = await inheritedJob(options);
          if (controller.signal.aborted) return;
          if (!inherited) { onMissing(); return; }
          ({jobId, taskId} = inherited);
        }
        const base = jobPath();
        let [job, page] = await Promise.all([request(scoped(base), options), request(scoped(`${base}/comments?${params}`), options)]);
        if (controller.signal.aborted) return;
        shouldPoll = IN_PROGRESS.has(job.status) || job.retry_pending === true;
        // Parallel job/comments fetch can race right as the job completes: refetch the comment page once.
        if (!shouldPoll && job.total > 0 && pageOffset === 0 && Array.isArray(page.items) && !page.items.length) {
          page = await request(scoped(`${base}/comments?${params}`), options);
          if (controller.signal.aborted) return;
        }
        pendingResumePoll = false;
        resumeRecoveryCount = 0;
        const needsAuthorization = CommentUtils.needsCookieAuthorization(job);
        authorize.hidden = !needsAuthorization;
        status.textContent = [
          STATUS[job.status] || job.status,
          `已采集 ${job.total} 条（一级 ${job.roots}，回复 ${job.replies}）`,
          needsAuthorization ? "更新授权后可继续抓取。" :
            job.status === "needs_login" ? "此任务缺少平台登录态。" : job.message,
        ].filter(Boolean).join(" · ");
        verify.hidden = !job.can_verify && !job.verification_active;
        verify.textContent = job.work_page_retry ? "前往评论中心继续" : "前往评论中心验证";
        if (!verify.hidden) verify.href = scoped("/comments?job=" + encodeURIComponent(jobId));
        retry.hidden = !verify.hidden || shouldPoll || job.status === "completed" || job.source === "local-browser";
        exportAll.hidden = exportFiltered.hidden = !job.total;
        updateExport();
        problem.hidden = true;
        const key = JSON.stringify([params.toString(), page.items, page.items.length ? "" : job.status]);
        if (key !== lastPageKey) {
          const loadReplies = (rootId, replyOffset) => {
            const query = new URLSearchParams({
              scope: "replies", root_id: rootId, sort: params.get("sort"),
              offset: String(replyOffset), limit: String(PAGE_SIZE),
            });
            return request(scoped(`${base}/comments?${query}`));
          };
          list.replaceChildren(...page.items.map(row => renderComment(row, true, loadReplies)));
          if (!page.items.length) {
            const message = job.total ? "当前筛选暂无评论。" :
              job.status === "completed" ? "当前可见评论为 0 条。" : "暂未抓取到评论。";
            list.append(element("li", message, "comments-empty"));
          }
          lastPageKey = key;
        }
        const start = page.items.length ? pageOffset + 1 : 0;
        pageLabel.textContent = `${start}–${pageOffset + page.items.length} / ${page.total}`;
        previous.disabled = pageOffset === 0;
        next.disabled = pageOffset + PAGE_SIZE >= page.total;
        navigation.hidden = !page.total;
      } catch (error) {
        if (controller.signal.aborted) return;
        problem.textContent = `读取评论失败。 ${error.message}`;
        problem.hidden = false;
        if (pendingResumePoll && resumeRecoveryCount < 3) {
          resumeRecoveryCount += 1;
          shouldPoll = true;
        } else {
          pendingResumePoll = false;
          shouldPoll = Boolean(timer);
        }
      } finally {
        if (!controller.signal.aborted) {
          list.removeAttribute("aria-busy");
          timer = shouldPoll ? window.setTimeout(load, 4000) : undefined;
        }
      }
    }

    refresh.onclick = load;
    format.onchange = updateExport;
    sort.onchange = scope.onchange = () => { offset = 0; updateExport(); load(); };
    previous.onclick = () => { offset = Math.max(0, offset - PAGE_SIZE); load(); };
    next.onclick = () => { offset += PAGE_SIZE; load(); };
    async function resume() {
      if (disposed || retry.disabled || !jobId) return;
      retry.disabled = true;
      try {
        const retried = await request(scoped(`${jobPath()}/retry`), {method: "POST"});
        offset = 0;
        pendingResumePoll = Boolean(
          retried && (IN_PROGRESS.has(retried.status) || retried.retry_pending === true)
        ) || true;
        resumeRecoveryCount = 0;
        await load();
      } catch (error) {
        pendingResumePoll = false;
        problem.textContent = error.message;
        problem.hidden = false;
      } finally {
        retry.disabled = false;
      }
    }
    retry.onclick = resume;
    return {
      setActive(value) {
        if (value === active) return;
        active = value;
        if (active) load();
        else {
          window.clearTimeout(timer);
          timer = undefined;
          pendingResumePoll = false;
          resumeRecoveryCount = 0;
          currentRequest?.abort();
        }
      },
      dispose() {
        this.setActive(false);
        disposed = true;
      },
    };
  }

  if (typeof module === "object" && module.exports) module.exports = {mount};
  window.TaskComments = {mount};
})();
