(function (root) {
  "use strict";

  const QUICK_PROMPTS = [
    { label: "深度综合梳理", text: "请基于项目下所有视频的全量逐字稿，做一份结构完整的深度梳理：先交代整体主题分布，再分视频详细拆解核心观点、关键案例、数据与方法论，并用 `[视频 N]` 标注出处。" },
    { label: "横向对比异同", text: "请横向对比项目内各视频的核心观点、适用场景与方法差异，必要时用 Markdown 表格呈现，并标明出处 `[视频 N]`。" },
    { label: "提炼实操清单", text: "请把这些视频中可落地的具体做法、步骤、工具与避坑建议整理成一份详尽的执行清单，按主题分组并标注来源 `[视频 N]`。" },
    { label: "整理考点与问答", text: "请围绕这些视频的核心知识点，提炼高频考点/面试题与完整参考解答，保留关键细节并标注出处 `[视频 N]`。" },
  ];

  function mount({ document, fetchJson, streamSse, renderMarkdown, openTask, onProjectChanged, getAllTasks }) {
    const sidebarList = document.getElementById("projectList");
    const newBtn = document.getElementById("newProjectBtn");
    const workspace = document.getElementById("projectWorkspace");
    const detailSelect = document.getElementById("taskProjectSelect");
    const linkProjectSelect = document.getElementById("linkProjectSelect");
    if (!sidebarList || !workspace) return null;

    let projects = [];
    let activeProjectId = null;
    let activeDetail = null;
    let selectedTaskIds = null; // null => all ready tasks
    let streaming = false;
    let streamController = null;

    const el = (tag, className, text) => {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    };

    function syncProjectSelects(currentTaskProjectId) {
      const fill = (select, value, placeholder) => {
        if (!select) return;
        select.replaceChildren();
        const none = el("option", null, placeholder);
        none.value = "";
        select.append(none);
        for (const p of projects) {
          const opt = el("option", null, p.name);
          opt.value = p.project_id;
          select.append(opt);
        }
        select.value = value || "";
      };
      fill(detailSelect, currentTaskProjectId !== undefined ? currentTaskProjectId : (detailSelect?.value || ""), "未分组");
      fill(linkProjectSelect, linkProjectSelect?.value || activeProjectId || "", "不加入项目");
    }

    function renderSidebar() {
      sidebarList.replaceChildren();
      if (!projects.length) {
        sidebarList.append(el("div", "project-sidebar-empty", "点击 + 新建项目，给视频归类并多视频问答"));
        return;
      }
      for (const proj of projects) {
        const btn = el("button", "project-sidebar-item" + (proj.project_id === activeProjectId && document.body.dataset.view === "project" ? " active" : ""));
        btn.type = "button";
        btn.dataset.projectId = proj.project_id;
        const name = el("span", "project-sidebar-name", proj.name);
        name.title = proj.name;
        const count = el("span", "project-sidebar-count", String(proj.total_tasks || 0));
        btn.append(name, count);
        btn.addEventListener("click", () => { void openProject(proj.project_id); });
        sidebarList.append(btn);
      }
    }

    async function refreshList() {
      try {
        const data = await fetchJson("/projects");
        projects = Array.isArray(data?.items) ? data.items : [];
        renderSidebar();
        syncProjectSelects();
      } catch (error) {
        // Silent when unauthenticated before login.
      }
    }

    async function createProjectFlow() {
      const dialog = window.VideoDialog;
      const result = await dialog.prompt({
        title: "新建项目",
        message: "按主题把相关视频归类到一起，方便基于全量逐字稿跨视频提问。",
        label: "项目名称",
        placeholder: "例如：RAG 面试复习、大模型实战",
        requiredMessage: "请输入项目名称。",
        secondaryLabel: "项目简介（选填）",
        secondaryPlaceholder: "简单记录这个合集的关注重点…",
        confirmText: "创建项目",
      });
      if (!result || !result.value) return;
      try {
        const created = await fetchJson("/projects", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: result.value, description: result.secondary || "" }),
        });
        await refreshList();
        dialog.toast(`已创建项目「${created.name}」`, { tone: "success" });
        await openProject(created.project_id);
      } catch (error) {
        dialog.toast(error.message || "创建项目失败", { tone: "error" });
      }
    }

    newBtn?.addEventListener("click", () => { void createProjectFlow(); });

    async function openProject(projectId) {
      streamController?.abort();
      activeProjectId = projectId;
      selectedTaskIds = null;
      document.body.dataset.view = "project";
      delete document.body.dataset.panel;
      // Clear stale active highlight on top nav items (e.g. "模型设置" / "任务工作台").
      document.querySelectorAll("#appSidebar .sidebar-nav-item.active").forEach((node) => {
        node.classList.remove("active");
        node.removeAttribute("aria-current");
      });
      workspace.hidden = false;
      renderSidebar();
      workspace.replaceChildren(el("p", "project-loading", "正在加载项目空间…"));
      try {
        activeDetail = await fetchJson(`/projects/${encodeURIComponent(projectId)}`);
        renderWorkspace();
      } catch (error) {
        workspace.replaceChildren(el("p", "queue-notice is-error", error.message || "无法加载项目"));
      }
    }

    function hideWorkspace() {
      streamController?.abort();
      workspace.hidden = true;
      renderSidebar();
    }

    window.addEventListener("hashchange", () => {
      if (document.body.dataset.view === "project" && location.hash) {
        hideWorkspace();
        document.body.dataset.view = "queue";
      }
    });
    window.addEventListener("workspace:navigate", () => {
      if (document.body.dataset.view === "project" && (document.body.dataset.panel || location.pathname !== "/")) {
        hideWorkspace();
      }
    });

    function renderWorkspace() {
      if (!activeDetail) return;
      workspace.replaceChildren();
      const proj = activeDetail;
      const tasks = proj.tasks || [];
      const readyTasks = tasks.filter((t) => t.status === "succeeded");
      const stats = proj.context_stats || { video_count: 0, included_chars: 0, truncated: false };

      // Header
      const header = el("header", "project-header");
      const left = el("div", "project-header-copy");
      const titleRow = el("div", "project-title-row");
      titleRow.append(el("h1", null, proj.name));
      const badge = el("span", "badge badge-accent", `${readyTasks.length} / ${tasks.length} 个已完成视频 · ${(stats.included_chars || 0).toLocaleString()} 字逐字稿`);
      titleRow.append(badge);
      left.append(titleRow);
      if (proj.description) left.append(el("p", "project-desc", proj.description));

      const actions = el("div", "project-header-actions");
      const renameBtn = el("button", "mini-btn", "重命名");
      renameBtn.type = "button";
      renameBtn.addEventListener("click", async () => {
        const dialog = window.VideoDialog;
        const next = await dialog.prompt({
          title: "重命名项目",
          label: "项目名称",
          defaultValue: proj.name,
          placeholder: "输入新的项目名称",
          requiredMessage: "项目名称不能为空。",
          secondaryLabel: "项目简介（选填）",
          secondaryValue: proj.description || "",
          secondaryPlaceholder: "补充或修改项目简介…",
          confirmText: "保存修改",
        });
        if (!next || !next.value) return;
        if (next.value === proj.name && (next.secondary || "") === (proj.description || "")) return;
        try {
          await fetchJson(`/projects/${encodeURIComponent(proj.project_id)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: next.value, description: next.secondary || "" }),
          });
          await refreshList();
          dialog.toast("项目信息已更新", { tone: "success" });
          await openProject(proj.project_id);
        } catch (error) {
          dialog.toast(error.message || "更新项目失败", { tone: "error" });
        }
      });
      const delBtn = el("button", "mini-btn project-danger-btn", "删除项目");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        const dialog = window.VideoDialog;
        const ok = await dialog.confirm({
          title: `删除项目「${proj.name}」？`,
          message: "删除后，项目内的视频会完整保留在资料库中，仅解除分组并清除该项目的问答记录。",
          confirmText: "确认删除",
          danger: true,
        });
        if (!ok) return;
        try {
          await fetchJson(`/projects/${encodeURIComponent(proj.project_id)}`, { method: "DELETE" });
          activeProjectId = null;
          activeDetail = null;
          hideWorkspace();
          await refreshList();
          dialog.toast(`已删除项目「${proj.name}」`, { tone: "info" });
          onProjectChanged?.();
        } catch (error) {
          dialog.toast(error.message || "删除项目失败", { tone: "error" });
        }
      });
      const backBtn = el("button", "mini-btn", "← 返回资料库");
      backBtn.type = "button";
      backBtn.addEventListener("click", () => {
        hideWorkspace();
        onProjectChanged?.();
      });
      actions.append(backBtn, renameBtn, delBtn);
      header.append(left, actions);
      workspace.append(header);

      // Main 2-column full-height split: Left = Hero AI Chat; Right = Project Videos / Sources
      const grid = el("div", "project-grid");
      const sourceCharsById = new Map((proj.sources || []).map((s) => [s.task_id, s.chars || 0]));

      // Right Column: Videos / Sources
      const videosCard = el("section", "card-panel project-videos-card");
      const vHead = el("div", "project-card-head");
      vHead.append(el("h2", null, "项目视频"));
      vHead.append(el("span", "badge badge-muted", `${readyTasks.length} / ${tasks.length} 可问答`));
      videosCard.append(vHead);

      // Add existing task selector
      const allTasks = (getAllTasks ? getAllTasks() : []).filter((t) => t.project_id !== proj.project_id);
      if (allTasks.length) {
        const addWrap = el("div", "project-add-row");
        const picker = el("select", "form-select");
        picker.setAttribute("aria-label", "从资料库添加视频到此项目");
        picker.append(el("option", null, "+ 从资料库添加视频…"));
        picker.firstChild.value = "";
        for (const t of allTasks) {
          const opt = el("option", null, (t.title || t.media_title || t.request?.label || t.task_id.slice(0, 8)).slice(0, 40));
          opt.value = t.task_id;
          picker.append(opt);
        }
        picker.addEventListener("change", async () => {
          const tid = picker.value;
          if (!tid) return;
          try {
            await fetchJson(`/tasks/${encodeURIComponent(tid)}/project`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ project_id: proj.project_id }),
            });
            await refreshList();
            onProjectChanged?.(true);
            await openProject(proj.project_id);
          } catch (error) {
            window.VideoDialog?.toast(error.message || "添加视频失败", { tone: "error" });
          }
        });
        addWrap.append(picker);
        videosCard.append(addWrap);
      }

      if (!tasks.length) {
        videosCard.append(el("p", "project-empty-hint", "项目里还没有视频。可从上方下拉添加资料库中的视频，或在视频详情页归类到此项目。"));
      } else {
        const list = el("ul", "project-task-list");
        for (const task of tasks) {
          const li = el("li", "project-task-item");
          const ready = task.status === "succeeded";
          const check = document.createElement("input");
          check.type = "checkbox";
          check.disabled = !ready;
          check.checked = ready && (selectedTaskIds === null || selectedTaskIds.has(task.task_id));
          check.title = ready ? "勾选参与项目 AI 问答" : "仅已完成视频可参与问答";
          check.addEventListener("change", () => {
            if (selectedTaskIds === null) {
              selectedTaskIds = new Set(readyTasks.map((t) => t.task_id));
            }
            if (check.checked) selectedTaskIds.add(task.task_id);
            else selectedTaskIds.delete(task.task_id);
          });
          const mainCol = el("div", "project-task-main");
          const titleBtn = el("button", "project-task-title", task.title || task.media_title || task.request?.label || task.task_id.slice(0, 8));
          titleBtn.type = "button";
          titleBtn.addEventListener("click", () => {
            hideWorkspace();
            openTask(task.task_id);
          });
          const chars = sourceCharsById.get(task.task_id);
          const metaText = ready
            ? (chars ? `已完成 · ${chars.toLocaleString()} 字` : "已完成")
            : (task.status === "running" ? "处理中" : task.status === "paused" ? "已暂停" : task.status === "queued" ? "排队中" : "失败");
          mainCol.append(titleBtn, el("span", "project-task-meta", metaText));
          const removeBtn = el("button", "mini-btn project-task-remove", "移出");
          removeBtn.type = "button";
          removeBtn.addEventListener("click", async () => {
            await fetchJson(`/tasks/${encodeURIComponent(task.task_id)}/project`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ project_id: null }),
            });
            await refreshList();
            onProjectChanged?.(true);
            await openProject(proj.project_id);
          });
          li.append(check, mainCol, removeBtn);
          list.append(li);
        }
        videosCard.append(list);
      }

      // Left Hero Column: Full-Transcript Multi-Video AI Chat
      const chatCard = el("section", "card-panel project-chat-card");
      const cHead = el("div", "project-card-head");
      const cHeadLeft = el("div", "project-chat-head-left");
      const initialMemCount = Math.min(20, (proj.messages || []).length);
      const memPill = el("span", "badge badge-muted", `记忆 ${initialMemCount}/20`);
      memPill.id = "projectMemoryPill";
      memPill.title = "保留最近 20 条上下文记忆（近 6 条原文 + 较早 14 条零成本结构化摘要 + 固定逐字稿前缀缓存）";
      cHeadLeft.append(el("h2", null, "项目 AI 综合问答"), el("span", "badge badge-muted", "全量逐字稿直通"), memPill);
      cHead.append(cHeadLeft);
      const clearBtn = el("button", "mini-btn", "清空对话");
      clearBtn.type = "button";
      clearBtn.disabled = !(proj.messages && proj.messages.length);
      clearBtn.addEventListener("click", async () => {
        const ok = await window.VideoDialog.confirm({
          title: "清空项目问答历史？",
          message: "清空后无法恢复，但项目内的视频和逐字稿不受影响。",
          confirmText: "清空历史",
          danger: true,
        });
        if (!ok) return;
        try {
          await fetchJson(`/projects/${encodeURIComponent(proj.project_id)}/messages`, { method: "DELETE" });
          window.VideoDialog.toast("项目问答历史已清空", { tone: "info" });
          await openProject(proj.project_id);
        } catch (error) {
          window.VideoDialog.toast(error.message || "清空对话失败", { tone: "error" });
        }
      });
      cHead.append(clearBtn);
      chatCard.append(cHead);

      if (stats.truncated) {
        chatCard.append(el("p", "queue-notice", `当前项目总逐字稿 ${(stats.total_chars || 0).toLocaleString()} 字，已按各视频公平截断至 ${(stats.included_chars || 0).toLocaleString()} 字送入模型。`));
      }

      const buildAssistantBubble = (content) => {
        const bubble = el("div", "project-msg project-msg-assistant");
        const body = el("div", "project-msg-body");
        body.innerHTML = renderMarkdown(content);
        const copyBtn = el("button", "mini-btn project-msg-copy", "复制");
        copyBtn.type = "button";
        copyBtn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(content);
            window.VideoDialog?.toast("已复制回答内容", { tone: "success", duration: 2000 });
          } catch {
            window.VideoDialog?.toast("复制失败，请手动选中复制", { tone: "error" });
          }
        });
        bubble.append(copyBtn, body);
        return bubble;
      };

      const log = el("div", "project-chat-log");
      log.setAttribute("role", "log");
      if (!proj.messages || !proj.messages.length) {
        const welcome = el("div", "project-chat-welcome");
        welcome.append(
          el("strong", null, "直接基于项目内所有视频的全量逐字稿深度对话"),
          el("p", null, "系统会将勾选视频的完整逐字稿直接送入当前模型，适合跨视频深度梳理、横向对比、考点提炼与连续追问。"),
        );
        const chips = el("div", "project-quick-chips");
        for (const item of QUICK_PROMPTS) {
          const chip = el("button", "mini-btn", item.label);
          chip.type = "button";
          chip.disabled = !readyTasks.length;
          chip.addEventListener("click", () => { void sendQuestion(item.text, log, input, sendBtn); });
          chips.append(chip);
        }
        welcome.append(chips);
        log.append(welcome);
      } else {
        for (const msg of proj.messages) {
          if (msg.role === "assistant") log.append(buildAssistantBubble(msg.content));
          else log.append(el("div", "project-msg project-msg-user", msg.content));
        }
      }
      chatCard.append(log);

      const form = el("form", "project-chat-form");
      const input = document.createElement("textarea");
      input.className = "form-textarea project-chat-input";
      input.rows = 2;
      input.placeholder = readyTasks.length ? "针对项目内所有视频提问，例如：详细拆解并对比这几个视频的核心观点…（Enter 发送，Shift+Enter 换行）" : "请先向项目添加至少 1 个已完成分析的视频";
      input.disabled = !readyTasks.length;
      const sendBtn = el("button", "btn", "发送");
      sendBtn.type = "submit";
      sendBtn.disabled = !readyTasks.length;
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
          event.preventDefault();
          form.requestSubmit();
        }
      });
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        const q = input.value.trim();
        if (q) void sendQuestion(q, log, input, sendBtn);
      });
      form.append(input, sendBtn);
      chatCard.append(form);

      grid.append(chatCard, videosCard);
      workspace.append(grid);
      log.scrollTop = log.scrollHeight;
    }

    async function sendQuestion(question, log, input, sendBtn) {
      if (streaming || !activeDetail) return;
      const projectId = activeDetail.project_id;
      const payload = { question };
      if (selectedTaskIds !== null) {
        if (!selectedTaskIds.size) {
          window.VideoDialog?.toast("请至少勾选 1 个已完成的视频参与问答。", { tone: "error" });
          return;
        }
        payload.task_ids = Array.from(selectedTaskIds);
      }
      streaming = true;
      input.value = "";
      input.disabled = sendBtn.disabled = true;
      log.querySelector(".project-chat-welcome")?.remove();
      log.append(el("div", "project-msg project-msg-user", question));
      const reply = el("div", "project-msg project-msg-assistant");
      const replyBody = el("div", "project-msg-body", "正在读取项目全量逐字稿并思考…");
      reply.append(replyBody);
      log.append(reply);
      log.scrollTop = log.scrollHeight;

      streamController?.abort();
      streamController = new AbortController();
      let answer = "";
      let doneData = null;
      let renderTimer = null;
      let rafId = null;
      let dirty = false;

      const cancelScheduled = () => {
        if (renderTimer !== null) {
          window.clearTimeout(renderTimer);
          renderTimer = null;
        }
        if (rafId !== null && typeof window.cancelAnimationFrame === "function") {
          window.cancelAnimationFrame(rafId);
          rafId = null;
        }
      };

      const flushRender = (forceFollow = false) => {
        cancelScheduled();
        dirty = false;
        if (!replyBody.isConnected) return;
        const follow = forceFollow || (log.scrollHeight - log.clientHeight - log.scrollTop < 96);
        replyBody.innerHTML = answer ? renderMarkdown(answer) : "正在读取项目全量逐字稿并思考…";
        if (follow) log.scrollTop = log.scrollHeight;
      };

      const scheduleRender = () => {
        dirty = true;
        if (renderTimer !== null || rafId !== null) return;
        renderTimer = window.setTimeout(() => {
          renderTimer = null;
          if (typeof window.requestAnimationFrame === "function") {
            rafId = window.requestAnimationFrame(() => {
              rafId = null;
              if (dirty) flushRender(false);
            });
          } else if (dirty) {
            flushRender(false);
          }
        }, 100);
      };

      try {
        await streamSse(`/projects/${encodeURIComponent(projectId)}/chat/stream`, payload, streamController.signal, (event, data) => {
          if (event === "delta" && data?.text) {
            answer += data.text;
            scheduleRender();
          } else if (event === "done") {
            doneData = data || null;
          } else if (event === "error") {
            throw new Error(data?.detail || "项目问答失败");
          }
        });
        flushRender(false);
        if (answer) {
          const copyBtn = el("button", "mini-btn project-msg-copy", "复制");
          copyBtn.type = "button";
          copyBtn.addEventListener("click", async () => {
            try {
              await navigator.clipboard.writeText(answer);
              window.VideoDialog?.toast("已复制回答内容", { tone: "success", duration: 2000 });
            } catch {
              window.VideoDialog?.toast("复制失败，请手动选中复制", { tone: "error" });
            }
          });
          reply.prepend(copyBtn);
        }
        if (answer && doneData?.diagnostics?.persisted !== false) {
          activeDetail.messages = [...(activeDetail.messages || []), { role: "user", content: question }, { role: "assistant", content: answer }];
          const clearBtn = workspace.querySelector(".project-chat-card .project-card-head button");
          if (clearBtn) clearBtn.disabled = false;
        }
        const memPill = document.getElementById("projectMemoryPill");
        if (memPill && doneData?.diagnostics) {
          const mem = doneData.diagnostics.memory;
          const usage = doneData.diagnostics.usage;
          const parts = [];
          const usedCount = mem ? mem.window_messages : Math.min(20, (activeDetail.messages || []).length);
          const limitCount = mem ? mem.window_limit : 20;
          parts.push(`记忆 ${usedCount}/${limitCount}`);
          if (mem && mem.compression_ratio > 0) {
            parts.push(`历史压缩 ${Math.round(mem.compression_ratio * 100)}%`);
          }
          if (usage && typeof usage.cache_hit_ratio === "number") {
            parts.push(`缓存命中 ${Math.round(usage.cache_hit_ratio * 100)}%`);
          }
          memPill.textContent = parts.join(" · ");
        }
      } catch (error) {
        cancelScheduled();
        if (error?.name !== "AbortError") {
          replyBody.innerHTML = renderMarkdown(answer ? `${answer}\n\n**中断**：${error.message}` : `提问失败：${error.message}`);
        }
      } finally {
        cancelScheduled();
        streaming = false;
        input.disabled = sendBtn.disabled = false;
        input.focus();
      }
    }

    detailSelect?.addEventListener("change", async () => {
      const taskId = detailSelect.dataset.taskId;
      if (!taskId) return;
      const projectId = detailSelect.value || null;
      try {
        await fetchJson(`/tasks/${encodeURIComponent(taskId)}/project`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ project_id: projectId }),
        });
        await refreshList();
        onProjectChanged?.(true);
      } catch (error) {
        window.VideoDialog?.toast(error.message || "更新项目归属失败", { tone: "error" });
      }
    });

    return {
      refresh: refreshList,
      openProject,
      hideWorkspace,
      syncTask(task) {
        if (!detailSelect) return;
        detailSelect.dataset.taskId = task?.task_id || "";
        syncProjectSelects(task?.project_id || "");
      },
      getNewTaskProjectId() {
        return linkProjectSelect?.value || null;
      },
    };
  }

  root.VideoProjects = { mount };
})(typeof window !== "undefined" ? window : globalThis);
