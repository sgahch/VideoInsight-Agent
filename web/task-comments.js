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

  function mount(box, {jobId, sourceTaskId, request, renderComment, onMissing}) {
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
    retry.hidden = true;
    actions.append(refresh, retry, exportAll, exportFiltered);
    const loginPanel = element("div", "", "comment-login-inline");
    loginPanel.hidden = true;
    const list = element("ul", "", "comment-list");
    const navigation = element("div", "", "comments-actions");
    const previous = button("上一页");
    const next = button("下一页");
    const pageLabel = element("span", "", "comments-summary");
    navigation.append(previous, pageLabel, next);
    navigation.hidden = true;
    box.replaceChildren(status, problem, loginPanel, toolbar, actions, list, navigation);

    let active = false, offset = 0, timer, currentRequest, lastPageKey;
    let loginController, disposed = false, waitingForAuthorization = false;
    const jobPath = () => `/comment-api/jobs/${encodeURIComponent(jobId)}`;

    async function inheritedJob(options) {
      const seen = new Set();
      for (let id = sourceTaskId; id && !seen.has(id);) {
        seen.add(id);
        const source = await request(`/tasks/${encodeURIComponent(id)}`, options);
        const diagnostics = source.result?.diagnostics;
        if (diagnostics?.comment_job_id) return diagnostics.comment_job_id;
        id = diagnostics?.source_task_id;
      }
      return null;
    }

    function updateLogin(job) {
      const platform = {dy: ["抖音", CommentLogin.mount], bili: ["B站", CommentLogin.mountBilibili]}[job.platform];
      loginPanel.hidden = !platform || !["needs_login", "blocked"].includes(job.status);
      waitingForAuthorization = job.platform === "dy" && !loginPanel.hidden;
      if (loginPanel.hidden || loginController) return;
      const [name, mountLogin] = platform;
      const elements = {
        button: button(`登录${name}`), cancel: button("取消登录"),
        sync: button("重试同步授权"),
        status: element("p", "正在检查评论授权…", "comments-summary"),
        qr: element("img", "", "comment-login-qr"),
        view: element("div"),
      };
      elements.button.disabled = true;
      elements.cancel.hidden = elements.sync.hidden = elements.qr.hidden = true;
      elements.qr.alt = "评论授权二维码";
      elements.status.setAttribute("role", "status");
      const controls = element("div", "", "comments-actions");
      controls.append(elements.button, elements.cancel, elements.sync);
      loginPanel.append(controls, elements.qr, elements.view, elements.status);
      loginController = mountLogin({
        elements, commentJobId: job.platform === "dy" ? jobId : null,
        api: (path, options) => request(`/comment-api${path}`, options),
        onSaved: result => result?.resumed_comment_job_id === jobId ? load() : resume(),
      });
      if (job.status === "needs_login") loginController.authorization({authorization_status: "expired"});
    }

    function filters() {
      const params = new URLSearchParams({sort: sort.value === "top10" ? "likes" : sort.value, scope: scope.value});
      if (sort.value === "top10") params.set("top", "10");
      return params;
    }

    function updateExport() {
      if (!jobId) return;
      const links = CommentUtils.exportLinks(jobId, format.value, filters());
      exportAll.href = links.all;
      exportFiltered.href = links.filtered;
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
          jobId = inherited;
        }
        const base = jobPath();
        const [job, page] = await Promise.all([request(base, options), request(`${base}/comments?${params}`, options)]);
        if (controller.signal.aborted) return;
        shouldPoll = IN_PROGRESS.has(job.status);
        status.textContent = [
          STATUS[job.status] || job.status,
          `已采集 ${job.total} 条（一级 ${job.roots}，回复 ${job.replies}）`,
          job.message,
        ].filter(Boolean).join(" · ");
        updateLogin(job);
        retry.hidden = shouldPoll || job.status === "completed" || job.source === "local-browser";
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
            return request(`${base}/comments?${query}`);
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
        shouldPoll = Boolean(timer);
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
        await request(`${jobPath()}/retry`, {method: "POST"});
        offset = 0;
        await load();
      } catch (error) {
        problem.textContent = error.message;
        problem.hidden = false;
      } finally {
        retry.disabled = false;
      }
    }
    retry.onclick = resume;
    return {
      pendingAuthorizationJob() { return waitingForAuthorization ? jobId : null; },
      setActive(value) {
        if (value === active) return;
        active = value;
        if (active) load();
        else {
          window.clearTimeout(timer);
          timer = undefined;
          currentRequest?.abort();
        }
      },
      dispose() {
        this.setActive(false);
        disposed = true;
        loginController?.dispose();
      },
    };
  }

  window.TaskComments = {mount};
})();
