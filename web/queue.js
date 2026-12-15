(function () {
  "use strict";

  const STATUS = { queued: "排队中", running: "处理中", paused: "已暂停", succeeded: "已完成", failed: "失败" };
  const STAGES = { downloading: "下载中", waiting_asr: "等待本地转写", transcribing: "转写中", reading_images: "识别图片文字", analyzing: "AI 分析中", done: "已完成" };
  const MODES = { summary: "AI 总结", transcript: "逐字稿", interview: "观点提取" };
  const PLATFORMS = [
    { match: /(^|\.)douyin\.com$/, name: "抖音", file: "douyin.ico" },
    { match: /(^|\.)(bilibili\.com|b23\.tv)$/, name: "哔哩哔哩", file: "bilibili.ico" },
    { match: /(^|\.)(kuaishou\.com|gifshow\.com)$/, name: "快手", file: "kuaishou.ico" },
    { match: /(^|\.)(xiaohongshu\.com|xhslink\.com)$/, name: "小红书", file: "xiaohongshu.png" },
  ];
  const $ = (id) => document.getElementById(id);
  const element = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  window.VideoQueue = {
    create(options) {
      let tasks = [];
      let filter = "all";
      let search = "";
      let searchText = "";
      let page = 1;
      let selectedId = null;
      let timer = null;
      let loading = null;
      let pendingRefresh = false;
      let refreshFailed = false;
      let stopped = false;
      const pageSize = 8;

      function notify(message, error = false) {
        $("queueNotice").hidden = !message;
        $("queueNotice").classList.toggle("is-error", error);
        $("queueNotice").textContent = message;
      }

      // pushState does not fire hashchange. Tell the shell even for programmatic navigation.
      function navigate(url) {
        if (location.pathname + location.hash !== url) history.pushState({}, "", url);
        window.dispatchEvent(new Event("workspace:navigate"));
      }

      function showHome(push = true) {
        options.stopWatching();
        options.onNavigate?.();
        selectedId = null;
        document.body.dataset.view = "queue";
        delete document.body.dataset.detailLoading;
        $("taskDetailHeader").hidden = true;
        if (push) navigate("/");
        document.title = "任务工作台 · VideoInsight Agent";
        if (!document.body.dataset.panel) $("queueHomeLink").classList.add("active");
        renderTasks();
        refresh();
      }

      function showDetail(taskId, { push = true, chat = false } = {}) {
        options.onNavigate?.();
        selectedId = taskId;
        document.body.dataset.view = "detail";
        document.body.dataset.detailLoading = "true";
        $("taskDetailHeader").hidden = false;
        $("taskDetailTitle").textContent = "正在加载任务…";
        $("taskDetailMeta").textContent = taskId;
        $("taskDetailNotice").hidden = true;
        const url = `/view/${encodeURIComponent(taskId)}`;
        if (push) navigate(chat ? url + "#agent" : url);
        $("taskDetailHeader").scrollIntoView({ block: "start" });
        if (push) $("taskDetailTitle").focus({ preventScroll: true });
      }

      function onTask(task) {
        const index = tasks.findIndex((item) => item.task_id === task.task_id);
        const summary = {
          task_id: task.task_id, status: task.status, request: task.request,
          created_at: task.created_at, updated_at: task.updated_at, used_at: options.usedAt(task),
          title: options.title(task), progress: task.progress, stage: task.stage, error: task.error,
        };
        if (index >= 0) tasks[index] = { ...tasks[index], ...summary };
        else {
          tasks.push(summary);
          tasks.sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
        }
        options.onTasks(tasks.slice(0, 50));
        if (selectedId !== task.task_id) return;
        delete document.body.dataset.detailLoading;
        $("taskDetailTitle").textContent = options.title(task);
        const created = new Date(task.created_at);
        $("taskDetailMeta").textContent = [source(task).name, MODES[task.request?.mode] || "视频分析",
          Number.isNaN(created.valueOf()) ? "" : created.toLocaleDateString("zh-CN")].filter(Boolean).join("  ·  ");
        $("taskDetailNotice").hidden = true;
        const title = `${options.title(task)} · VideoInsight`;
        if (window.WorkspacePanels) window.WorkspacePanels.setReaderTitle(title);
        else document.title = title;
      }

      function onTaskUsed(taskId, usedAt) {
        const task = tasks.find((item) => item.task_id === taskId);
        if (task) task.used_at = usedAt;
        renderTasks();
        options.onTasks(tasks.slice(0, 50));
      }

      function onTaskError(message) {
        $("taskDetailTitle").textContent = "无法打开任务";
        $("taskDetailNotice").hidden = false;
        $("taskDetailNotice").textContent = message;
        $("taskDetailNotice").classList.add("is-error");
      }

      function source(task) {
        const url = task.request?.url || "";
        if (url.startsWith("regenerate://")) return {name:"逐字稿复用",label:"重新生成分析"};
        if (url.startsWith("upload://")) return { name: "本地文件", label: url.slice(9) };
        try {
          const host = new URL(url).hostname;
          const platform = PLATFORMS.find((item) => item.match.test(host));
          return { ...(platform || { name: host }), label: task.request?.label || url };
        } catch (error) {
          return { name: "链接", label: url };
        }
      }

      function icon(name, fallback) {
        if (!document.createElementNS) return fallback;
        const ns = "http://www.w3.org/2000/svg";
        const svg = document.createElementNS(ns, "svg");
        const use = document.createElementNS(ns, "use");
        svg.setAttribute("class", "ui-icon");
        svg.setAttribute("aria-hidden", "true");
        use.setAttribute("href", "#icon-" + name);
        svg.append(use);
        return svg;
      }

      function iconButton(symbol, label, action) {
        const button = element("button", "queue-icon-button", symbol);
        if (symbol === "×" || symbol === "↻") button.replaceChildren(icon(symbol === "×" ? "trash" : "retry", symbol));
        button.type = "button";
        button.title = label;
        button.setAttribute("aria-label", label);
        button.addEventListener("click", action);
        return button;
      }

      function taskRow(task) {
        const row = element("article", "queue-task-row");
        row.dataset.status = task.status;
        row.dataset.taskId = task.task_id;
        const link = element("a", "queue-task-link");
        link.href = `/view/${encodeURIComponent(task.task_id)}`;
        link.dataset.taskId = task.task_id;
        link.setAttribute("aria-label", `${options.title(task)}，${STATUS[task.status] || task.status}`);
        const platform = source(task);
        if (platform.file) {
          const image = element("img", "queue-task-logo");
          image.src = `/static/assets/platforms/${platform.file}`;
          image.width = 30;
          image.height = 30;
          image.alt = platform.name;
          link.append(image);
        } else {
          const mark = element("span", "queue-task-logo queue-task-fallback", platform.name === "本地文件" ? "AV" : "↗");
          mark.replaceChildren(icon(platform.name === "本地文件" ? "video" : "link", "↗"));
          mark.setAttribute("aria-hidden", "true");
          link.append(mark);
        }
        const content = element("div");
        const title = element("span", "queue-task-title", options.title(task));
        title.title = options.title(task);
        const description = platform.label === title.textContent || platform.label === task.request?.url
          ? MODES[task.request?.mode] : platform.label;
        const subtitle = element("span", "queue-task-source", [platform.name, description].filter(Boolean).join(" · "));
        subtitle.title = platform.label;
        content.append(title, subtitle);
        const stage = element("div", "queue-task-stage");
        const needsAuthorization = task.status === "failed" && options.isCookieFailure?.(task.error);
        let label = STATUS[task.status] || task.status;
        if (task.status === "running") {
          label = task.request?.url?.startsWith("regenerate://") ? "正在生成分析" : (STAGES[task.stage] || "准备处理");
          if (Number.isFinite(task.progress)) label += ` · ${Math.round(task.progress)}%`;
        } else if (task.status === "queued" && task.queue_position) {
          label = `排队第 ${task.queue_position} 位`;
        } else if (task.status === "failed") {
          label = needsAuthorization ? "需要平台登录授权" :
            (task.error || "").replace(/^ASR \[[^\]]+\]\s*/, "") || "处理失败";
        }
        if (task.status === "failed") {
          const reason = element("span", "queue-error-reason", label);
          reason.title = label;
          content.append(reason);
          label = "失败";
        }
        const stageLabel = element("span", "queue-task-stage-label", label);
        stageLabel.title = task.status === "failed" && task.error ? task.error : label;
        stage.append(stageLabel);
        const usedAt = options.usedAt(task);
        if (usedAt) {
          const badge = element("span", "task-used-badge", "已使用");
          badge.title = `首次复制：${new Date(usedAt).toLocaleString("zh-CN")}`;
          stage.append(badge);
        }
        if (task.status === "running") {
          const progress = element("progress", "queue-task-progress");
          progress.max = 100;
          if (Number.isFinite(task.progress)) progress.value = task.progress;
          progress.setAttribute("aria-label", `${options.title(task)}处理进度`);
          stage.append(progress);
        }
        const date = new Date(task.created_at);
        const time = element("time", "queue-task-time", Number.isNaN(date.valueOf()) ? "" : date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).replace("/", "-"));
        link.append(content, stage, time);
        link.addEventListener("click", (event) => {
          if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          options.openTask(task.task_id);
        });
        const actions = element("div", "queue-task-actions");
        if (needsAuthorization) {
          const authorize = element("a", "queue-icon-button", "授权");
          authorize.href = "/#cookies";
          authorize.title = "更新平台授权";
          actions.append(authorize);
        }
        if (task.status === "failed" && !task.request?.url?.startsWith("upload://")) {
          actions.append(iconButton("↻", "重新提交", () => options.retry(task)));
          if (/^ASR \[(configuration|capability|cost_policy|authentication|access)\]/.test(task.error || "")) {
            const retry = iconButton("换服务重试", "用当前选中的转写服务重试", () => options.retry(task, true));
            retry.className += " queue-asr-retry";
            actions.append(retry);
          }
        }
        if (task.status === "running" || task.status === "queued") {
          actions.append(iconButton("⏸", "暂停任务", async () => {
            try {
              await options.fetchJson(`/tasks/${task.task_id}/pause`, { method: "POST" });
              notify("任务已暂停，已完成进度已保留。");
              await refresh(true);
            } catch (error) { notify(error.message, true); }
          }));
        }
        if (task.status === "paused") {
          actions.append(iconButton("▶", "继续任务", async () => {
            try {
              await options.fetchJson(`/tasks/${task.task_id}/resume`, { method: "POST" });
              notify("任务已恢复，正在复用已有进度继续分析。");
              await refresh(true);
            } catch (error) { notify(error.message, true); }
          }));
        }
        actions.append(iconButton("×", task.status === "running" ? "终止并删除任务" : task.status === "queued" ? "移出等待队列" : "删除任务", async () => {
          const confirmTitle = task.status === "running"
            ? "终止并删除正在处理的任务？"
            : task.status === "queued"
              ? "将此任务移出等待队列？"
              : "删除此任务及其分析结果？";
          const confirmDetail = task.status === "running"
            ? "当前正在执行的下载或转写会立即终止，相关临时文件与记录将一并清理。"
            : task.status === "queued"
              ? "该任务尚未开始执行，移除后不会再占用队列名额。"
              : "关联的逐字稿、AI 总结与结果文件将一并删除且无法恢复。";
          const ok = window.VideoDialog
            ? await window.VideoDialog.confirm({
              title: confirmTitle,
              message: confirmDetail,
              confirmText: task.status === "running" ? "终止并删除" : "确认删除",
              danger: true,
            })
            : true;
          if (!ok) return;
          try {
            await options.fetchJson(`/tasks/${task.task_id}`, { method: "DELETE" });
            options.onDeleted?.(task.task_id);
            notify("任务已删除。");
            await refresh(true);
          } catch (error) { notify(error.message, true); }
        }));
        if (task.status !== "failed") {
          const arrow = element("a", "queue-icon-button queue-open", "→");
          arrow.replaceChildren(icon("next", "→"));
          arrow.href = link.href;
          arrow.tabIndex = -1; // The title link already opens this task via keyboard.
          arrow.title = "查看视频详情";
          arrow.setAttribute("aria-label", "查看视频详情");
          arrow.addEventListener("click", (event) => {
            if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            options.openTask(task.task_id);
          });
          actions.append(arrow);
        }
        row.append(link, actions);
        return row;
      }

      function renderTasks() {
        const searchInput = $("queueSearch");
        // Password managers can fill the search field when retrying a task.
        // Only focused editing changes the query; polling reconciles silent fills.
        if (document.activeElement !== searchInput) searchInput.value = searchText;
        const active = document.activeElement;
        const focused = active?.closest(".queue-task-row")?.dataset.taskId;
        const visible = tasks.filter((task) =>
          (filter === "all" || task.status === filter) &&
          `${options.title(task)} ${task.request?.url || ""} ${task.request?.label || ""}`.toLocaleLowerCase().includes(search)
        ).sort((a, b) => {
          const priority = { running: 0, queued: 1, paused: 2, failed: 3, succeeded: 4 };
          if (filter === "all" && priority[a.status] !== priority[b.status]) return priority[a.status] - priority[b.status];
          if (a.status === "queued" && b.status === "queued") return (a.queue_position || Infinity) - (b.queue_position || Infinity);
          return 0;
        });
        const pages = Math.max(1, Math.ceil(visible.length / pageSize));
        page = Math.max(1, Math.min(page, pages));
        const start = (page - 1) * pageSize;
        const list = $("queueTaskList");
        const existing = new Map([...list.querySelectorAll(".queue-task-row[data-task-id]")].map((row) => [row.dataset.taskId, row]));
        const nodes = visible.slice(start, start + pageSize).map((task) => {
          const signature = JSON.stringify([task.status, task.stage, task.progress, options.usedAt(task),
            options.title(task), task.queue_position, task.error, task.created_at, task.request]);
          const prev = existing.get(task.task_id);
          if (prev && prev.dataset.renderSig === signature) return prev;
          const row = taskRow(task);
          if (prev && prev.dataset.status !== task.status) row.classList.add("status-changed");
          row.dataset.renderSig = signature;
          return row;
        });
        if (!nodes.length) nodes.push(element("div", "queue-empty", tasks.length ? "没有匹配的任务" : "暂无任务"));
        if (nodes.length !== list.children.length || nodes.some((node, i) => list.children[i] !== node)) {
          list.replaceChildren(...nodes);
          if (focused) {
            const row = nodes.find(node => node.dataset.taskId === focused);
            const sameAction = row && [...row.querySelectorAll("button, a")].find(node =>
              node.tagName === active.tagName && node.getAttribute("aria-label") === active.getAttribute("aria-label"));
            (sameAction || row?.querySelector(".queue-task-link"))?.focus({ preventScroll: true });
          }
        }
        $("queuePageLabel").textContent = `${visible.length ? start + 1 : 0}–${Math.min(start + pageSize, visible.length)} / ${visible.length} 条 · 最近 200 条`;
        $("queuePageNumber").textContent = `${page} / ${pages}`;
        $("queuePrevious").disabled = page === 1;
        $("queueNext").disabled = page === pages;
      }

      function renderOverview(data) {
        const counts = data.counts;
        $("queueAllCount").textContent = counts.running + counts.queued + counts.succeeded + counts.failed;
        $("queueRunningCount").textContent = counts.running;
        $("queueWaitingCount").textContent = counts.queued;
        $("queueDoneCount").textContent = counts.succeeded;
        $("queueFailedCount").textContent = counts.failed;
        const pool = data.pool;
        $("poolCore").textContent = pool.core_workers;
        $("poolMax").textContent = pool.max_workers;
        $("poolActive").textContent = pool.active_workers;
        $("poolWaiting").textContent = `${pool.queued} / ${pool.queue_capacity}`;
        $("poolAsr").textContent = data.engine.asr_global_workers;
        $("queueEngine").textContent = data.engine.asr_provider === "faster_whisper" ? "转写 · 服务器离线 CPU / 总结 · API" : "转写 · 云端 / 总结 · API";
        const slots = [];
        for (let index = 0; index < Math.min(pool.max_workers, 24); index++) {
          const busy = index < pool.active_workers;
          const overflow = index >= pool.core_workers;
          const slot = element("span", `queue-slot${busy ? " is-active" : ""}${overflow ? " is-overflow" : ""}`, busy ? "执行中" : overflow ? "扩展" : "空闲");
          slot.title = `${overflow ? "扩展" : "核心"}执行槽位 ${index + 1} · ${busy ? "已占用" : "未占用"}`;
          slots.push(slot);
        }
        $("poolSlots").replaceChildren(...slots);
        $("poolBuffer").max = pool.queue_capacity;
        $("poolBuffer").value = pool.queued;
        $("poolBufferLabel").textContent = `${pool.queued}/${pool.queue_capacity}`;
        tasks = data.tasks;
        options.onTasks(tasks.slice(0, 50));
        renderTasks();
        $("queueConnection").textContent = "实时更新";
        $("queueConnection").classList.remove("is-stale");
      }

      function refresh(force = false) {
        if (loading) {
          if (force) pendingRefresh = true;
          return loading;
        }
        window.clearTimeout(timer);
        $("queueRefresh").disabled = true;
        loading = (async () => {
          try {
            renderOverview(await options.fetchJson("/queue?limit=200", {}, 10000));
            if (refreshFailed) notify("");
            refreshFailed = false;
          } catch (error) {
            refreshFailed = true;
            $("queueConnection").textContent = "连接已断开";
            $("queueConnection").classList.add("is-stale");
            notify(`队列更新失败：${error.message}`, true);
            options.onRefreshError(error);
            if (!tasks.length) $("queueTaskList").replaceChildren(element("div", "queue-empty", "暂时无法加载任务"));
          } finally {
            loading = null;
            $("queueRefresh").disabled = false;
            if (!stopped) {
              const background = document.hidden;
              timer = window.setTimeout(refresh, pendingRefresh ? 0 : background ? 15000 : 2000);
              pendingRefresh = false;
            }
          }
        })();
        return loading;
      }

      function route() {
        const match = location.pathname.match(/^\/view\/([a-zA-Z0-9_-]+)\/?$/);
        if (match) options.openTask(decodeURIComponent(match[1]), { push: false });
        else showHome(false);
      }

      $("queueRefresh").addEventListener("click", () => refresh(true));
      function returnHome(event) {
        if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        showHome();
        if (event.currentTarget === $("backToQueue")) {
          $("queueDashboard").scrollIntoView({ block: "start" });
          $("queueTitle").focus({ preventScroll: true });
        } else window.scrollTo({ top: 0 });
      }
      $("queueHomeLink").addEventListener("click", returnHome);
      $("backToQueue").addEventListener("click", returnHome);
      $("queueFilters").addEventListener("click", (event) => {
        const button = event.target.closest("[data-queue-filter]");
        if (!button) return;
        filter = button.dataset.queueFilter;
        page = 1;
        $("queueFilters").querySelectorAll("button").forEach((item) => {
          item.setAttribute("aria-selected", String(item === button));
          item.tabIndex = item === button ? 0 : -1;
        });
        renderTasks();
      });
      $("queueFilters").addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        const buttons = [...$("queueFilters").querySelectorAll("button")];
        const index = buttons.indexOf(document.activeElement);
        const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + buttons.length) % buttons.length;
        event.preventDefault();
        buttons[next].click();
        buttons[next].focus();
      });
      $("queueSearchForm").addEventListener("submit", (event) => event.preventDefault());
      $("queueSearch").addEventListener("input", (event) => {
        if (document.activeElement !== event.target) {
          event.target.value = searchText;
          return;
        }
        searchText = event.target.value;
        search = searchText.trim().toLocaleLowerCase();
        page = 1;
        renderTasks();
      });
      $("queuePrevious").addEventListener("click", () => { page -= 1; renderTasks(); });
      $("queueNext").addEventListener("click", () => { page += 1; renderTasks(); });
      window.addEventListener("popstate", () => {
        // Returning from a panel over this reader must not restart playback.
        if (selectedId && location.pathname === "/view/" + encodeURIComponent(selectedId)) return;
        route();
      });
      document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
      window.addEventListener("pagehide", (event) => {
        if (!event.persisted) { stopped = true; window.clearTimeout(timer); }
      });

      return {
        showHome, showDetail, onTask, onTaskUsed, onTaskError, notify, refresh,
        getTasks: () => tasks.slice(),
        prepare() {
          const match = location.pathname.match(/^\/view\/([a-zA-Z0-9_-]+)\/?$/);
          if (match) showDetail(match[1], { push: false });
          else document.body.dataset.view = "queue";
        },
        start() { route(); refresh(); },
        async onSubmitted(taskId) {
          if (selectedId) showHome();
          notify(`任务 ${taskId.slice(0, 8)} 已加入处理队列。`);
          await refresh(true);
          $("queueDashboard").scrollIntoView({ block: "start" });
        },
      };
    },
  };
})();
