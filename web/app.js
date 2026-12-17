/**
 * VideoInsight Agent 前端交互逻辑。
 *
 * 所有数据均来自后端真实接口，界面中不保留任何假数据：
 *   /uploads/*          分片上传、续传与提交分析
 *   POST /analyze        链接分析
 *   GET  /tasks/{id}     任务轮询
 *   GET  /tasks          历史任务
 *   DELETE /tasks/{id}   删除任务
 *   GET  /tasks/{id}/media|video  媒体预览与下载
 *   POST /tasks/{id}/chat        AI Agent 对话
 *   /cookies/*、/health          Cookies 授权与服务状态
 */
(function () {
  "use strict";

  /* ======================================================================
   * 1. 常量
   * ==================================================================== */

  const POLL_INTERVAL_MS = 2000;
  const DEFAULT_TIMEOUT_MS = 20000;

  const STATUS_TEXT = {
    queued: "排队中",
    running: "处理中",
    paused: "已暂停",
    succeeded: "已完成",
    failed: "失败",
  };
  const STATUS_BADGE = {
    queued: "badge-accent",
    running: "badge-accent",
    paused: "badge-muted",
    succeeded: "badge-success",
    failed: "badge-danger",
  };
  /* 各状态的目标进度（动画最终落点） */
  const STATUS_PROGRESS = {
    queued: 12,
    running: 88,
    paused: 50,
    succeeded: 100,
    failed: 100,
  };
  /* 每次轮询在目标进度内平滑爬升的幅度上限 */
  const PROGRESS_STEP_MAX = 8;
  const PROGRESS_STEP_MIN = 4;
  /* 后端实时进度阶段 → 中文标签（真实模式下由 /tasks/{id} 下发 progress/stage） */
  const STAGE_TEXT = {
    downloading: "下载中",
    transcribing: "转写中",
    waiting_asr: "等待本地转写",
    reading_images: "识别图片文字",
    analyzing: "AI 分析中",
    done: "处理完成",
  };
  const MODE_TEXT = {
    summary: "AI 总结",
    transcript: "逐字稿",
    interview: "面经提取",
  };

  const VIDEO_EXT_RE = /\.(mp4|webm|m4v|mov|ogv|mkv|avi|flv|ts)$/i;
  const AUDIO_EXT_RE = /\.(mp3|m4a|wav|aac|ogg|flac|opus|oga|weba)$/i;

  /* ======================================================================
   * 2. DOM 引用
   * ==================================================================== */

  const $ = (selector) => document.querySelector(selector);

  const els = {
    // 服务状态
    statusDot: $("#statusDot"),
    serviceState: $("#serviceState"),

    // 上传分析
    uploadForm: $("#uploadForm"),
    uploadSubmit: $("#uploadSubmit"),
    dropZone: $("#dropZone"),
    mediaFile: $("#mediaFile"),
    fileName: $("#fileName"),
    uploadMode: $("#uploadMode"),
    uploadReal: $("#uploadReal"),
    uploadRealRow: $("#uploadRealRow"),
    uploadProgress: $("#uploadProgress"),
    uploadProgressBar: $("#uploadProgressBar"),
    uploadProgressText: $("#uploadProgressText"),
    uploadPause: $("#uploadPause"),
    uploadCancel: $("#uploadCancel"),
    uploadResumeHint: $("#uploadResumeHint"),

    // 链接分析
    linkForm: $("#linkForm"),
    linkSubmit: $("#linkSubmit"),
    videoUrl: $("#videoUrl"),
    linkMode: $("#linkMode"),
    linkReal: $("#linkReal"),
    linkRealRow: $("#linkRealRow"),
    linkPreview: $("#linkPreview"),
    linkPreviewBadge: $("#linkPreviewBadge"),
    linkPreviewUrl: $("#linkPreviewUrl"),
    linkLabel: $("#linkLabel"),
    linkPreviewNote: $("#linkPreviewNote"),

    // 任务状态
    taskStatusBadge: $("#taskStatusBadge"),
    taskId: $("#taskId"),
    taskSource: $("#taskSource"),
    taskMessage: $("#taskMessage"),
    taskCookieNotice: $("#taskCookieNotice"),
    progressBar: $("#progressBar"),
    progressPercent: $("#progressPercent"),

    // 分析计时统计
    timingStats: $("#timingStats"),
    timingDuration: $("#timingDuration"),
    timingTranscribe: $("#timingTranscribe"),
    timingTotal: $("#timingTotal"),
    timingSpeed: $("#timingSpeed"),

    // 结果区
    summaryOutput: $("#summaryOutput"),
    transcriptToolbar: $("#transcriptToolbar"),
    transcriptOutput: $("#transcriptOutput"),
    copyTranscriptBtn: $("#copyTranscriptBtn"),
    transcriptCopyStatus: $("#transcriptCopyStatus"),
    commentsOutput: $("#commentsOutput"),
    rawOutput: $("#rawOutput"),
    copyPanelBtn: $("#copyPanelBtn"),
    taskUsedBadge: $("#taskUsedBadge"),
    copyActionMessage: $("#copyActionMessage"),
    expandPanelBtn: $("#expandPanelBtn"),

    // 媒体
    mediaPanel: $("#mediaPanel"),
    mediaVideo: $("#mediaVideo"),
    mediaAudio: $("#mediaAudio"),
    mediaDownloadMain: $("#mediaDownloadMain"),
    mediaDownloadAudio: $("#mediaDownloadAudio"),
    mediaHint: $("#mediaHint"),
    imageSourcePanel: $("#imageSourcePanel"),
    imageSourceList: $("#imageSourceList"),
    imageSourceSummary: $("#imageSourceSummary"),
    contentSourceNotice: $("#contentSourceNotice"),

    // 历史任务
    historyList: $("#historyList"),
    historyMessage: $("#historyMessage"),
    refreshHistory: $("#refreshHistory"),

    sidebarCookieStatus: $("#sidebarCookieStatus"),

    // AI 对话
    agentContext: $("#agentContext"),
    chatMessages: $("#chatMessages"),
    promptChips: $("#promptChips"),
    chatInput: $("#chatInput"),
    sendChatBtn: $("#sendChatBtn"),
    newChatBtn: $("#newChatBtn"),

    // 模型设置
    modelState: $("#modelState"),
    llmProvider: $("#llmProvider"),
    llmBaseUrl: $("#llmBaseUrl"),
    llmProtocol: $("#llmProtocol"),
    testModelConfig: $("#testModelConfig"),
    llmModel: $("#llmModel"),
    llmModelSelect: $("#llmModelSelect"),
    refreshModelList: $("#refreshModelList"),
    modelListStatus: $("#modelListStatus"),
    modelStorageStatus: $("#modelStorageStatus"),
    migrateModelConfig: $("#migrateModelConfig"),
    llmApiKey: $("#llmApiKey"),
    saveModelConfig: $("#saveModelConfig"),
    clearModelConfig: $("#clearModelConfig"),
    modelMessage: $("#modelMessage"),

    // 访问令牌（仅在服务端配置了 VIDEOINSIGHT_AUTH_TOKEN 时需要）
    authSection: $("#auth"),
    authState: $("#authState"),
    authToken: $("#authToken"),
    saveAuthToken: $("#saveAuthToken"),
    clearAuthToken: $("#clearAuthToken"),
    authMessage: $("#authMessage"),

    // 主题切换
    themeToggle: $("#themeToggle"),
    themeToggleIcon: $("#themeToggleIcon"),
    themeToggleText: $("#themeToggleText"),
  };

  // 初始 AI 对话欢迎语（用于「新建干净对话」时回退）
  const WELCOME_HTML = els.chatMessages.innerHTML;

  /* ======================================================================
   * 3. 运行时状态
   * ==================================================================== */

  const state = {
    currentTaskId: null, // 当前展示/对话所依据的任务
    currentTask: null,
    pollTimer: null,
    watchVersion: 0,
    streamController: null,
    chatController: null,
    renderedTaskId: null,
    mediaKey: null,
    pendingCookieRetry: null,
    accountId: null, // 当前账号身份（account:<id> / admin:<name>），未登录为 null
    parsedLink: null, // 最新的 /parse-link 解析结果（含干净 url 与建议标签）
    transcriptText: "",
    summaryText: "", // AI 总结原始 Markdown，供「复制」按钮使用
    chatSessions: new Map(),
    usedTasks: new Map(),
    historySignature: null,
  };

  /* ======================================================================
   * 4. 通用工具
   * ==================================================================== */

  const ACTIVE_TASK_KEY = "videoinsight_active_task";
  const CHAT_CACHE_KEY = "videoinsight_chats_v1";
  let accountLoginEnabled = false;
  let serverModelConfig = null;
  let queueView = null;
  let studyView = null;
  let projectsView = null;
  let shareCardView = null;
  let batchView = null;
  let platformCookies = null;
  let uploadClient = null;
  let identityResolved = false;
  let accountStateEpoch = 0;
  let legacyConfigCleared = false;
  const AUTH_TOKEN_KEY = "videoinsight_auth_token";

  /** 读取本地保存的访问令牌；服务端未启用鉴权时它一直是空串。 */
  function getAuthToken() {
    try {
      return localStorage.getItem(AUTH_TOKEN_KEY) || "";
    } catch (error) {
      return "";
    }
  }

  function handleAccountError(response, data) {
    if (response.status === 409 && data?.code === "account_changed") {
      clearStaleAccountState();
      window.location.reload();
    } else if (response.status === 401 && accountLoginEnabled) {
      clearStaleAccountState();
      window.location.replace("/login");
    }
  }

  /**
   * 把访问令牌换成 HttpOnly Cookie。
   *
   * 必须做这一步：媒体是通过 `<video src>` / `<a href>` 由浏览器原生发起的，
   * 这些请求带不了 Authorization 头，只有 Cookie 能通过鉴权。
   */
  async function syncAuthSession(token) {
    const headers = new Headers({ "Content-Type": "application/json" });
    if (token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
    const response = await fetch("/auth/session", {
      method: "POST",
      headers: headers,
      body: JSON.stringify({ token: token }),
    });
    return response.ok;
  }

  /**
   * 发起 JSON 请求，统一处理超时与错误信息。
   * 自动附带 X-Client-Id 头，实现任务归属隔离。
   * @param {string} url 请求地址
   * @param {RequestInit} [options] fetch 选项
   * @param {number} [timeoutMs] 超时毫秒数
   * @returns {Promise<any>} 响应体（非 2xx 时抛出带后端 detail 的 Error）
   */
  async function fetchJson(url, options = {}, timeoutMs = DEFAULT_TIMEOUT_MS) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), timeoutMs);
    const externalSignal = options.signal;
    const abort = () => controller.abort();
    if (externalSignal?.aborted) controller.abort();
    else externalSignal?.addEventListener("abort", abort, { once: true });
    const headers = new Headers(options.headers || {});
    headers.set("X-Client-Id", getClientId());
    if (state.accountId && url !== "/auth/me") {
      headers.set("X-VideoInsight-Account-Id", encodeURIComponent(state.accountId));
    }
    const token = getAuthToken();
    if (token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
    try {
      const response = await fetch(url, Object.assign({}, options, { headers: headers, signal: controller.signal }));
      const text = await response.text();
      let data = {};
      if (text) {
        try {
          data = JSON.parse(text);
        } catch (error) {
          data = { detail: text };
        }
      }
      if (!response.ok) {
        handleAccountError(response, data);
        const error = new Error(extractError(data, response));
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (error) {
      if (error && error.name === "AbortError" && !externalSignal?.aborted) {
        throw new Error("请求超时，请确认服务仍在运行后重试。");
      }
      throw error;
    } finally {
      window.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", abort);
    }
  }

  function rememberTask(taskId) {
    try {
      if (taskId) {
        localStorage.setItem(ACTIVE_TASK_KEY, JSON.stringify({ clientId: getClientId(), taskId }));
      } else {
        localStorage.removeItem(ACTIVE_TASK_KEY);
      }
    } catch (error) { /* Storage may be disabled. */ }
  }

  function chatStorageKey() {
    return `${CHAT_CACHE_KEY}:${getClientId()}`;
  }

  function loadChatMessages(taskId) {
    if (state.chatSessions.has(taskId)) return state.chatSessions.get(taskId);
    let messages = [];
    try {
      const cache = JSON.parse(localStorage.getItem(chatStorageKey()) || "{}");
      const saved = cache[taskId];
      if (Array.isArray(saved)) {
        messages = saved.filter((m) => m && ["user", "assistant"].includes(m.role)
          && typeof m.content === "string" && m.content.length <= 20000)
          .slice(-40).map((m) => ({
            role: m.role, content: m.content, complete: m.complete === true,
            ...(Array.isArray(m.sources) ? {sources:window.VideoEvidence?.normalize(m.sources,taskId) || []} : {}),
          }));
      }
    } catch (error) { /* Invalid or unavailable storage starts an empty chat. */ }
    state.chatSessions.set(taskId, messages);
    return messages;
  }

  function saveChatMessages(taskId, messages) {
    const recent = messages.slice(-40);
    state.chatSessions.set(taskId, recent);
    try {
      let cache;
      try { cache = JSON.parse(localStorage.getItem(chatStorageKey()) || "{}"); } catch { cache = {}; }
      if (!cache || typeof cache !== "object" || Array.isArray(cache)) cache = {};
      delete cache[taskId];
      cache[taskId] = recent;
      const entries = Object.entries(cache).slice(-20);
      localStorage.setItem(chatStorageKey(), JSON.stringify(Object.fromEntries(entries)));
    } catch (error) { /* Keep the in-memory chat when storage is full or disabled. */ }
  }

  function evidenceOptions(task) {
    return {taskId: task.task_id, onSeek: task.result?.media?.audio_path ? (seconds) => {
      if (state.currentTask?.task_id === task.task_id) seekTranscript(seconds);
    } : null};
  }

  function restoreChatMessages(task) {
    els.chatMessages.innerHTML = WELCOME_HTML;
    for (const message of loadChatMessages(task.task_id)) {
      const interrupted = message.role === "assistant" && !message.complete;
      const bubble = appendBubble(message.role === "assistant" ? "agent" : "user",
        interrupted ? `${message.content}\n\n生成已中断。` : message.content,
        { error: interrupted });
      if (message.role === "assistant") window.VideoEvidence?.decorate(bubble, message.sources, evidenceOptions(task));
    }
  }

  function chatHistory(messages) {
    // Collect up to the latest 10 completed (user, assistant) turns (20 messages).
    // Apply per-turn soft pre-caps when payload would exceed 60,000 chars so all 10 turns reach the backend compressor.
    const pairs = [];
    let i = messages.length - 1;
    while (i >= 1 && pairs.length < 10) {
      const second = messages[i];
      const first = messages[i - 1];
      if (first?.role === "user" && second?.role === "assistant" && second.complete) {
        pairs.unshift([
          { role: first.role, content: String(first.content || "") },
          { role: second.role, content: String(second.content || "") },
        ]);
        i -= 2;
      } else {
        i -= 1;
      }
    }
    const rawTotal = pairs.reduce((sum, [u, a]) => sum + u.content.length + a.content.length, 0);
    if (rawTotal <= 60000) {
      return pairs.flat();
    }
    // Keep full text on the latest turn (up to 12,000 chars), trim older turns proportionally to stay <= 60,000 chars.
    const count = pairs.length;
    const perOlder = Math.max(800, Math.floor(42000 / Math.max(1, count - 1)));
    const history = [];
    for (let idx = 0; idx < count; idx++) {
      const [u, a] = pairs[idx];
      const isLatest = idx === count - 1;
      const uCap = isLatest ? 4000 : Math.min(1200, Math.floor(perOlder * 0.35));
      const aCap = isLatest ? 12000 : Math.max(400, perOlder - uCap);
      history.push(
        { role: u.role, content: u.content.length > uCap ? u.content.slice(0, uCap) : u.content },
        { role: a.role, content: a.content.length > aCap ? a.content.slice(0, aCap) : a.content },
      );
    }
    return history;
  }

  async function fetchEvents(url, options, onEvent, controller, idleMs = 45000) {
    const headers = new Headers(options.headers || {});
    headers.set("X-Client-Id", getClientId());
    if (state.accountId && url !== "/auth/me") {
      headers.set("X-VideoInsight-Account-Id", encodeURIComponent(state.accountId));
    }
    headers.set("Accept", "text/event-stream");
    const token = getAuthToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    let timer;
    let reader;
    const refreshTimeout = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => controller.abort(), idleMs);
    };
    refreshTimeout();
    try {
      const response = await fetch(url, Object.assign({}, options, { headers, signal: controller.signal }));
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        const error = new Error(extractError(data, response));
        error.status = response.status;
        handleAccountError(response, data);
        throw error;
      }
      if (!response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
        throw new Error("实时连接不可用");
      }
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const { value, done } = await reader.read();
        refreshTimeout();
        buffer += decoder.decode(value, { stream: !done });
        buffer = buffer.replace(/\r\n/g, "\n");
        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) !== -1) {
          const frame = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          let event = "message";
          const data = [];
          frame.split("\n").forEach((line) => {
            if (line.startsWith("event:")) event = line.slice(6).trim();
            if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
          });
          if (!data.length) continue;
          const payload = JSON.parse(data.join("\n"));
          if (event === "error") {
            const error = new Error(payload.detail || "实时连接中断");
            error.status = payload.status;
            throw error;
          }
          if (onEvent(event, payload) === true) return;
        }
        if (done) throw new Error("实时连接已断开");
      }
    } finally {
      window.clearTimeout(timer);
      if (reader) await reader.cancel().catch(() => {});
    }
  }

  /** 从 FastAPI 错误响应中取出可读信息。 */
  function extractError(data, response) {
    if (data && data.detail) {
      return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    }
    return `请求失败（HTTP ${response.status}）`;
  }

  /** HTML 转义，防止后端内容被当作标签解析。 */
  function escapeHtml(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /** 行内 Markdown：行内代码 / 加粗 / 斜体 / 删除线。 */
  function renderInline(text) {
    const codeSpans = [];
    const masked = String(text || "").replace(/`([^`\n]+)`/g, (_, code) => {
      const idx = codeSpans.push(`<code>${code}</code>`) - 1;
      return `\u0000CODE${idx}\u0000`;
    });
    const formatted = masked
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      .replace(/~~([^~\n]+)~~/g, "<del>$1</del>")
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    return formatted.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSpans[Number(i)] || "");
  }

  function splitTableRow(line) {
    let trimmed = line.trim();
    if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
    if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
    const cells = [];
    let current = "";
    for (let i = 0; i < trimmed.length; i++) {
      if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
        current += "|";
        i += 1;
      } else if (trimmed[i] === "|") {
        cells.push(current.trim());
        current = "";
      } else {
        current += trimmed[i];
      }
    }
    cells.push(current.trim());
    return cells;
  }

  function parseTableAlignments(line) {
    const trimmed = line.trim();
    if (!trimmed.includes("|")) return null;
    const cells = splitTableRow(trimmed);
    if (!cells.length) return null;
    const aligns = [];
    for (const cell of cells) {
      if (!/^:?-{2,}:?$/.test(cell)) return null;
      if (cell.startsWith(":") && cell.endsWith(":")) aligns.push("center");
      else if (cell.endsWith(":")) aligns.push("right");
      else if (cell.startsWith(":")) aligns.push("left");
      else aligns.push("");
    }
    return aligns;
  }

  /**
   * 轻量 Markdown 渲染（先 HTML 转义再转标签，支持标题/列表/引用/分隔线/GFM 表格/代码块）。
   * 单遍 O(N) 线性扫描，不依赖第三方库，适合长文流式输出。
   */
  function renderMarkdown(text) {
    const lines = escapeHtml(String(text || "")).replace(/\r\n/g, "\n").split("\n");
    const html = [];
    let listTag = "";
    let inFence = false;
    let fenceLines = [];

    const closeList = () => {
      if (listTag) {
        html.push(`</${listTag}>`);
        listTag = "";
      }
    };

    const closeFence = () => {
      if (inFence) {
        html.push(`<pre class="md-code-block"><code>${fenceLines.join("\n")}</code></pre>`);
        inFence = false;
        fenceLines = [];
      }
    };

    for (let i = 0; i < lines.length; i++) {
      const rawLine = lines[i];
      const line = rawLine.trim();

      if (/^(`{3,}|~{3,})/.test(line)) {
        closeList();
        if (inFence) closeFence();
        else {
          inFence = true;
          fenceLines = [];
        }
        continue;
      }
      if (inFence) {
        fenceLines.push(rawLine);
        continue;
      }

      // GFM Table: header row containing "|" followed by delimiter row "|---|---|"
      if (line.includes("|") && i + 1 < lines.length) {
        let delimIdx = i + 1;
        // Tolerate one accidental blank line between header and delimiter row
        if (!lines[delimIdx].trim() && i + 2 < lines.length) delimIdx = i + 2;
        const aligns = parseTableAlignments(lines[delimIdx]);
        if (aligns) {
          closeList();
          const headers = splitTableRow(line);
          const colCount = Math.max(headers.length, aligns.length);
          const cellAttr = (idx) => (aligns[idx] ? ` style="text-align:${aligns[idx]}"` : "");
          const thead = "<tr>" + Array.from({ length: colCount }, (_, idx) =>
            `<th${cellAttr(idx)}>${renderInline(headers[idx] || "")}</th>`
          ).join("") + "</tr>";
          const bodyRows = [];
          let j = delimIdx + 1;
          while (j < lines.length) {
            const rowLine = lines[j].trim();
            if (!rowLine) {
              // Tolerate a single stray blank line between delimiter/body rows if followed by another pipe row.
              const nextLine = j + 1 < lines.length ? lines[j + 1].trim() : "";
              if (nextLine && nextLine.startsWith("|") && nextLine.includes("|") && !parseTableAlignments(nextLine)) {
                j += 1;
                continue;
              }
              break;
            }
            if (!rowLine.includes("|") || /^#{1,4}\s/.test(rowLine) || /^(`{3,}|~{3,})/.test(rowLine)) {
              break;
            }
            const cells = splitTableRow(rowLine);
            bodyRows.push("<tr>" + Array.from({ length: colCount }, (_, idx) =>
              `<td${cellAttr(idx)}>${renderInline(cells[idx] || "")}</td>`
            ).join("") + "</tr>");
            j += 1;
          }
          html.push(`<div class="md-table-wrap"><table><thead>${thead}</thead><tbody>${bodyRows.join("")}</tbody></table></div>`);
          i = j - 1;
          continue;
        }
      }

      const heading = line.match(/^(#{1,4})\s+(.*)$/);
      if (heading) {
        closeList();
        const level = Math.min(heading[1].length + 1, 4);
        html.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
        continue;
      }
      const quote = line.match(/^&gt;\s?(.*)$/);
      if (quote) {
        closeList();
        html.push(`<blockquote>${renderInline(quote[1])}</blockquote>`);
        continue;
      }
      if (/^([-*_])\1{2,}$/.test(line)) {
        closeList();
        html.push("<hr />");
        continue;
      }
      const bullet = line.match(/^[-*]\s+(.*)$/);
      const ordered = line.match(/^\d+[.、)]\s+(.*)$/);
      if (bullet || ordered) {
        const tag = bullet ? "ul" : "ol";
        if (listTag !== tag) {
          closeList();
          html.push(`<${tag}>`);
          listTag = tag;
        }
        html.push(`<li>${renderInline((bullet || ordered)[1])}</li>`);
        continue;
      }
      closeList();
      if (line) {
        html.push(`<p>${renderInline(line)}</p>`);
      }
    }

    closeFence();
    closeList();
    return html.join("");
  }

  /** 格式化后端返回的时间字符串。 */
  function formatTime(value) {
    if (!value) {
      return "-";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value);
    }
    const pad = (num) => String(num).padStart(2, "0");
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  /** 把秒数格式化为「分:秒」或「时:分:秒」。 */
  function formatDuration(seconds) {
    const num = Number(seconds);
    if (!seconds || Number.isNaN(num) || num <= 0) {
      return "-";
    }
    const total = Math.floor(num);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return hours > 0 ? `${hours}:${pad(minutes)}:${pad(secs)}` : `${minutes}:${pad(secs)}`;
  }

  /** 截断长文本用于列表展示。 */
  function truncate(text, max = 42) {
    const value = String(text || "");
    return value.length > max ? `${value.slice(0, max)}…` : value;
  }

  function isCookieFailure(message) {
    return /cookies?\s*已失效|需要登录态\s*cookies?|缺少抖音\s*cookies?|平台\s*cookies?\s*授权/i.test(message || "");
  }

  function cookiePlatformForUrl(url) {
    try {
      const host = new URL(url).hostname;
      if (/(^|\.)(douyin\.com|iesdouyin\.com)$/.test(host)) return "dy";
      if (/(^|\.)(bilibili\.com|b23\.tv|bili2233\.cn)$/.test(host)) return "bili";
      if (/(^|\.)(kuaishou\.com|gifshow\.com)$/.test(host)) return "ks";
      if (/(^|\.)(youtube\.com|youtu\.be)$/.test(host)) return "youtube";
    } catch (error) { /* Non-link tasks have no platform authorization. */ }
    return null;
  }

  function analysisModelPayload(mode, useMock) {
    if (!identityResolved) return null;
    if (mode === "transcript" || useMock) {
      return {};
    }
    const config = loadModelConfig();
    if (!config) {
      if (serverModelConfig) return {};
      setTaskStatus("failed", "AI 总结或观点提取需要先配置 API Key；逐字稿提取无需配置。");
      queueView?.notify("请先配置模型 API Key，或选择逐字稿提取。", true);
      setModelMessage("请先保存 API Key，再重新提交 AI 分析。逐字稿提取不需要 API Key。", "error");
      scrollToSettings();
      return null;
    }
    return {};
  }

  function syncAnalysisModeUi() {
    const uploadTranscript = els.uploadMode.value === "transcript";
    const linkTranscript = els.linkMode.value === "transcript";
    els.uploadRealRow.hidden = uploadTranscript;
    els.linkRealRow.hidden = linkTranscript;
    if (!uploadClient?.running) els.uploadSubmit.textContent = uploadClient?.session ? "继续上传" : "上传分析";
    els.linkSubmit.textContent = "开始分析";
  }

  /* ======================================================================
   * 5. 任务状态与结果渲染
   * ==================================================================== */

  /**
   * 更新进度条与任务状态徽章。
   * @param {string} status queued / running / succeeded / failed
   * @param {string} message 展示给用户的说明
   * @param {number} [progress] 直接指定进度百分比（缺省时取该状态的目标值）
   */
  function setTaskStatus(status, message, progress) {
    const target = STATUS_PROGRESS[status] || 0;
    const percent = progress == null ? target : Math.max(0, Math.min(100, progress));
    const badgeClass = STATUS_BADGE[status] || "badge-muted";
    const label = STATUS_TEXT[status] || "待命";

    els.taskStatusBadge.className = `badge ${badgeClass}`;
    els.taskStatusBadge.textContent = label;
    els.progressBar.classList.toggle("is-done", status === "succeeded");
    els.progressBar.classList.toggle("is-failed", status === "failed");
    els.progressBar.style.width = `${percent}%`;
    els.progressPercent.textContent = `${Math.round(percent)}%`;
    const needsCookie = status === "failed" && isCookieFailure(message);
    els.taskMessage.textContent = needsCookie ? "请更新平台登录授权后重试。" : message;
    els.taskCookieNotice.hidden = !needsCookie;
    els.taskMessage.classList.toggle("is-error", status === "failed");
  }

  /**
   * 让进度条在当前值与目标值之间平滑递增一段。
   * 每次调用最多增加 PROGRESS_STEP_MAX，且不会超过目标值。
   * @param {string} status 当前状态（决定目标值）
   * @returns {number} 更新后的进度
   */
  function easeProgress(status) {
    const target = STATUS_PROGRESS[status] || 0;
    const current = parseFloat(els.progressBar.style.width) || 0;
    if (current >= target) {
      return current;
    }
    const step = PROGRESS_STEP_MIN + Math.random() * (PROGRESS_STEP_MAX - PROGRESS_STEP_MIN);
    const next = Math.min(target, current + step);
    els.progressBar.style.width = `${next}%`;
    els.progressPercent.textContent = `${Math.round(next)}%`;
    return next;
  }

  /**
   * 用后端下发的真实进度渲染进度条（阶段 + 百分比 + 预计剩余）。
   * 仅当 task.progress 非空时调用；否则回退到 easeProgress 装饰性动画。
   * @param {object} task 后端 TaskRecord（含 progress / stage / eta_seconds）
   */
  function setRealProgress(task) {
    const percent = Math.max(0, Math.min(100, Number(task.progress) || 0));
    els.progressBar.style.width = `${percent}%`;
    els.progressPercent.textContent = `${Math.round(percent)}%`;
    els.progressBar.classList.remove("is-done", "is-failed");

    const stage = task.stage || "transcribing";
    let msg = STAGE_TEXT[stage] || "处理中";
    const details = [];
    if ((stage === "transcribing" || stage === "reading_images") && task.transcribe_total) {
      details.push(`${task.transcribe_done || 0}/${task.transcribe_total} ${stage === 'reading_images' ? '张' : '片'}`);
    }
    if (task.media_duration_seconds) {
      details.push(`视频 ${formatDuration(task.media_duration_seconds)}`);
    }
    if (task.eta_seconds != null && Number.isFinite(task.eta_seconds)) {
      details.push(
        Number(task.eta_seconds) > 1
          ? `预计剩余 ${formatDuration(task.eta_seconds)}`
          : "即将完成",
      );
    }
    if (details.length) {
      msg += ` · ${details.join(" · ")}`;
    }
    els.taskMessage.textContent = msg;
    els.taskMessage.classList.remove("is-error");
  }

  /** 把带时间戳的逐字稿渲染成可扫描的分段视图，同时保留原文供复制。 */
  function syncTranscriptToolbar() {
    const activeTab = document.querySelector(".tab-btn.active");
    els.transcriptToolbar.hidden = !state.transcriptText || !activeTab || activeTab.dataset.target !== "transcriptOutput";
  }

  function renderTranscript(transcript, segments) {
    const text = String(transcript || "").trim();
    state.transcriptText = text;
    els.transcriptCopyStatus.textContent = "";
    if (!text) {
      syncTranscriptToolbar();
      els.transcriptOutput.textContent = "无逐字稿";
      return;
    }

    syncTranscriptToolbar();
    els.transcriptOutput.innerHTML = "";
    const fragment = document.createDocumentFragment();
    const sourceKind = state.currentTask?.result?.media?.source_kind;
    const isImagePost = sourceKind === 'image_post';
    const hasTimestamps = state.currentTask?.result?.diagnostics?.asr_timestamps !== false;
    const rows = window.VideoTranscript.readingParagraphs(text, segments, sourceKind, hasTimestamps);
    const speakers = [...new Set(rows.map(row => row.speaker).filter(Boolean))];
    const timed = rows.some(row => row.parts.some(part => Number.isFinite(part.start)));
    const hasVideo = !els.mediaVideo.hidden;
    const hasAudio = !els.mediaAudio.hidden;
    const task = state.currentTask;
    let source;
    if (timed && !hasVideo && !task?.request?.use_mock) {
      for (const url of [task?.result?.media?.source_url, task?.request?.url]) {
        source = window.VideoStudy?.bilibiliTimeLink(url, 0) || window.VideoTranscript.youtubeTimeLink(url, 0);
        if (source) break;
      }
    }
    const playable = hasVideo || source || hasAudio;
    const instruction = hasVideo ? '点原文定位视频' : source ? '点原文在原平台定位' : hasAudio ? '点原文定位音频' : '原片时间';
    const hint = document.querySelector('.transcript-toolbar-hint');
    hint.textContent = isImagePost
      ? [state.currentTask.result.media.image_count + ' 张图片', '按原图顺序'].join(' · ')
      : [rows.length + ' 段', speakers.length ? speakers.length + ' 位讲话人' : '',
         timed ? instruction : '无时间戳'].filter(Boolean).join(' · ');

    function cueElement(label, start, isTime = false) {
      const interactive = playable && Number.isFinite(start);
      const external = source && !(isTime && hasAudio);
      const tag = interactive && external ? 'a' : interactive && isTime ? 'button' : 'span';
      const cue = document.createElement(tag);
      cue.textContent = label;
      if (isTime) cue.className = 'transcript-time';
      if (!interactive) return cue;
      cue.classList.add('transcript-cue');
      cue.dataset.seconds = String(start);
      const time = formatTranscriptTime(start, true);
      const actionLabel = (external ? '在原平台定位到 ' : isTime ? '从 ' : '定位到 ') + time
        + (isTime && !external ? ' 播放' : '');
      cue.title = actionLabel;
      cue.setAttribute('aria-label', isTime ? actionLabel : label + '，' + actionLabel);
      if (external) {
        const url = new URL(source);
        url.searchParams.set('t', Math.floor(start));
        cue.href = url.href;
        cue.target = '_blank';
        cue.rel = 'noopener noreferrer';
      } else if (isTime) {
        cue.type = 'button';
      } else {
        cue.tabIndex = 0;
        cue.setAttribute('role', 'button');
      }
      return cue;
    }

    for (const row of rows) {
      const item = document.createElement('article');
      item.className = isImagePost ? 'transcript-segment transcript-segment-image' : 'transcript-segment';
      if (row.speaker || row.start !== null) {
        const meta = document.createElement('header');
        meta.className = 'transcript-meta';
        if (row.speaker) {
          const speaker = document.createElement('strong');
          speaker.className = 'transcript-speaker';
          speaker.dataset.tone = String(speakers.indexOf(row.speaker) % 4);
          speaker.textContent = /^\d+$/.test(row.speaker) ? '讲话人 ' + row.speaker : row.speaker;
          meta.append(speaker);
        }
        if (row.start !== null) {
          meta.append(cueElement(formatTranscriptTime(row.start), row.start, true));
        }
        item.append(meta);
      }
      const body = document.createElement('p');
      body.className = 'transcript-text';
      for (const part of row.parts) {
        const cue = cueElement(part.text, part.start);
        cue.dataset.paragraph = String(part.source);
        cue.dataset.offset = String(part.offset);
        if (part.join) body.append(part.join);
        body.append(cue);
      }
      item.append(body);
      fragment.append(item);
    }
    els.transcriptOutput.appendChild(fragment);
  }

  function parseTranscriptTime(value) {
    const parts = String(value).split(":").map(Number);
    if (parts.some((part) => !Number.isFinite(part))) return 0;
    if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
    if (parts.length === 2) return parts[0] * 60 + parts[1];
    return parts[0] || 0;
  }

  function formatTranscriptTime(value, precise = false) {
    const parsed = Math.max(0, parseTranscriptTime(value));
    const milliseconds = precise ? Math.round(parsed * 1000) : 0;
    const seconds = Math.floor(precise ? milliseconds / 1000 : parsed);
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    const time = hours ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}` : `${minutes}:${String(remainder).padStart(2, "0")}`;
    const fraction = milliseconds % 1000;
    return fraction ? time + "." + String(fraction).padStart(3, "0") : time;
  }

  function seekTranscript(seconds, { play = true, reveal = false } = {}) {
    const media = els.mediaVideo.hidden ? els.mediaAudio : els.mediaVideo;
    if (!media.hidden && Number.isFinite(seconds)) {
      media.currentTime = Number.isFinite(media.duration) ? Math.min(seconds, media.duration) : seconds;
      if (play) media.play().catch(() => {});
      if (reveal) media.scrollIntoView({ block: 'nearest' });
    }
  }

  function bindTranscriptCues() {
    const output = els.transcriptOutput;
    output.addEventListener('click', (event) => {
      const cue = event.target.closest('.transcript-cue');
      if (!cue) return;
      const isTime = cue.classList.contains('transcript-time');
      const selection = window.getSelection();
      if (!isTime && event.detail && selection && !selection.isCollapsed && output.contains(selection.anchorNode)) {
        event.preventDefault();
        return;
      }
      output.querySelector('.transcript-cue.is-selected')?.classList.remove('is-selected');
      output.querySelectorAll('.is-current').forEach(row => row.classList.remove('is-current'));
      cue.classList.add('is-selected');
      cue.closest('.transcript-segment')?.classList.add('is-current');
      if (cue.tagName !== 'A') seekTranscript(Number(cue.dataset.seconds), { play: isTime, reveal: !isTime });
    });
    output.addEventListener('keydown', (event) => {
      const cue = event.target.closest('.transcript-cue[role="button"]');
      if (cue && (event.key === 'Enter' || event.key === ' ')) {
        event.preventDefault();
        if (!event.repeat) cue.click();
      }
    });
  }

  function jumpToStudySource({ paragraph, offset, anchor_text: anchorText, start, query, play, fromStudy }) {
    document.getElementById("readerReadingTab")?.click();
    document.querySelector('.tab-btn[data-target="transcriptOutput"]')?.click();
    const output = els.transcriptOutput;
    output.querySelector('.transcript-cue.is-selected')?.classList.remove('is-selected');
    output.querySelector('.study-source-return')?.remove();
    output.querySelectorAll('.study-current-phrase').forEach(mark => {
      const parent = mark.parentNode;
      mark.replaceWith(mark.textContent);
      parent.normalize();
    });
    output.querySelectorAll('.is-current').forEach(row => row.classList.remove('is-current'));
    const legacyResult = state.currentTask?.result;
    if (fromStudy && legacyResult?.diagnostics?.legacy_study_transcript === true
        && typeof window.VideoTranscript?.legacyStudyAnchor === "function") {
      const location = window.VideoTranscript.legacyStudyAnchor(
        legacyResult.transcript, legacyResult.segments, paragraph, offset ?? 0,
      );
      if (location) ({ paragraph, offset } = location);
    }
    const pieces = Number.isInteger(paragraph)
      ? [...output.querySelectorAll('[data-paragraph="' + paragraph + '"]')] : [];
    let target = pieces[0];
    if (Number.isInteger(offset) && pieces.length && anchorText) {
      const result = state.currentTask?.result;
      const original = window.VideoTranscript.transcriptBlocks(result.transcript, result.segments,
        result.media?.source_kind, result.diagnostics?.asr_timestamps !== false)[paragraph]?.text || '';
      const at = Array.from(original).slice(0, offset).join('').length;
      for (const piece of pieces) {
        const relative = at - Number(piece.dataset.offset);
        if (relative < 0 || relative >= piece.textContent.length) continue;
        target = piece;
        const length = Math.min(anchorText.length, piece.textContent.length - relative);
        if (piece.textContent.slice(relative, relative + length) === anchorText.slice(0, length)) {
          const range = document.createRange();
          range.setStart(piece.firstChild, relative);
          range.setEnd(piece.firstChild, relative + length);
          const mark = document.createElement('mark');
          mark.className = 'study-current-phrase';
          range.surroundContents(mark);
          target = mark;
        }
        break;
      }
    }
    if (query) {
      const needle = query.toLocaleLowerCase();
      const matches = node => node.textContent.toLocaleLowerCase().includes(needle);
      target = pieces.find(matches) || [...output.querySelectorAll('.transcript-text')].find(matches) || target;
    }
    if (target) {
      const article = target.closest('.transcript-segment');
      article?.classList.add('is-current');
      if (fromStudy && article) {
        const back = document.createElement('button');
        back.type = 'button';
        back.className = 'mini-btn study-source-return';
        back.textContent = '返回学习资料';
        back.addEventListener('click', () => studyView?.focus());
        article.prepend(back);
        back.focus({ preventScroll: true });
      }
      target.scrollIntoView({block: 'center'});
    }
    if (play && Number.isFinite(start)) seekTranscript(start);
  }

  /** 统一剪贴板写入：优先 async API，失败回退到隐藏 textarea。 */
  async function copyToClipboard(text) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (error) {
      // 继续走 execCommand 回退：部分浏览器/WebView 拒绝 async 剪贴板 API。
    }
    const helper = document.createElement("textarea");
    helper.value = text;
    helper.setAttribute("readonly", "");
    helper.style.position = "fixed";
    helper.style.top = "0";
    helper.style.left = "0";
    helper.style.opacity = "0";
    document.body.appendChild(helper);
    const previousFocus = document.activeElement;
    let ok = false;
    try {
      // execCommand("copy") 依赖文档焦点，隐藏 textarea 必须先聚焦再全选。
      helper.focus();
      helper.select();
      helper.setSelectionRange(0, helper.value.length);
      ok = document.execCommand("copy");
    } finally {
      helper.remove();
      if (previousFocus && typeof previousFocus.focus === "function") {
        previousFocus.focus();
      }
    }
    if (!ok) throw new Error("浏览器未允许写入剪贴板。");
  }

  function taskUsedAt(task) {
    return state.usedTasks.get(task.task_id) || task.used_at || null;
  }

  function renderUsedBadge() {
    const usedAt = state.currentTask && taskUsedAt(state.currentTask);
    els.taskUsedBadge.hidden = !usedAt;
    els.taskUsedBadge.title = usedAt ? `首次复制：${formatTime(usedAt)}` : "";
  }

  function copyFeedback(taskId, message, error = false) {
    if (state.currentTaskId !== taskId) return;
    els.copyActionMessage.textContent = message;
    els.copyActionMessage.hidden = !message;
    els.copyActionMessage.classList.toggle("is-error", error);
  }

  async function copyTaskText(text) {
    const task = state.currentTask;
    if (!task || !String(text || "").trim()) return;
    const taskId = task.task_id;
    try {
      await copyToClipboard(String(text));
    } catch (error) {
      copyFeedback(taskId, `复制失败：${error.message} 请检查浏览器剪贴板权限后重试。`, true);
      return;
    }
    try {
      const knownUsedAt = taskUsedAt(task);
      const usedAt = knownUsedAt || (await fetchJson(`/tasks/${taskId}/used`, { method: "POST" }, 10000)).used_at;
      state.usedTasks.set(taskId, usedAt);
      if (state.currentTaskId === taskId) {
        state.currentTask.used_at = usedAt;
        renderUsedBadge();
      }
      queueView?.onTaskUsed(taskId, usedAt);
      copyFeedback(taskId, "已复制");
    } catch (error) {
      copyFeedback(taskId, `文本已复制，但“已使用”标记保存失败：${error.message} 请再次点击复制重试。`, true);
    }
  }

  async function copyTranscript() {
    if (!state.transcriptText) return;
    await copyTaskText(state.transcriptText);
    els.transcriptCopyStatus.textContent = els.copyActionMessage.classList.contains('is-error') ? '' : '已复制';
  }

  /* ---------- 结果区视图操作：复制 / 展开全文 ---------- */

  /* 每个面板复制时使用的原文（优先未渲染的纯文本，其次面板可见文本） */
  const PANEL_TEXT = {
    summaryOutput: () => state.summaryText || els.summaryOutput.textContent,
    transcriptOutput: () => state.transcriptText || els.transcriptOutput.textContent,
    commentsOutput: () => els.commentsOutput.textContent,
    rawOutput: () => els.rawOutput.textContent,
  };

  function activePanelId() {
    const activeTab = document.querySelector(".tab-btn.active");
    return activeTab ? activeTab.dataset.target : "summaryOutput";
  }

  /** 让「展开全文」按钮的文案与当前面板状态保持一致。 */
  function syncResultActions() {
    if (!els.expandPanelBtn) return;
    const panel = document.getElementById(activePanelId());
    const expanded = Boolean(panel && panel.classList.contains("is-expanded"));
    els.expandPanelBtn.textContent = expanded ? "收起" : "展开全文";
    els.expandPanelBtn.classList.toggle("is-active", expanded);
    els.expandPanelBtn.setAttribute("aria-pressed", String(expanded));
  }

  async function copyActivePanel() {
    const panelId = activePanelId();
    const text = String((PANEL_TEXT[panelId] || (() => ""))() || "").trim();
    // 以「面板实际可见内容」为准，而不是任务字段：失败任务没有 result，
    // 但 JSON 原文面板仍展示了完整任务信息（含错误），用户需要复制它。
    if (!text) return;
    if (panelId === "commentsOutput" && text === "暂无观众评论") return;
    await copyTaskText(text);
  }

  function toggleActivePanel() {
    const panel = document.getElementById(activePanelId());
    if (!panel) return;
    panel.classList.toggle("is-expanded");
    syncResultActions();
  }

  function bindResultActions() {
    document.getElementById("regenerateBtn")?.addEventListener("click",regenerateCurrentTask);
    if (els.copyPanelBtn) {
      els.copyPanelBtn.addEventListener("click", copyActivePanel);
    }
    if (els.expandPanelBtn) {
      els.expandPanelBtn.addEventListener("click", toggleActivePanel);
    }
    syncResultActions();
  }

  let regenerationRequest = null;
  function isRegeneration(task) { return Boolean(task?.request?.url?.startsWith("regenerate://")); }
  async function regenerateCurrentTask(override) {
    const explicit=Boolean(override?.task_id);
    const task=explicit?override:state.currentTask, epoch=accountStateEpoch;
    if(!identityResolved || !task) return;
    const button=document.getElementById("regenerateBtn");
    const mode=(explicit?task.request.mode:document.getElementById("regenerateMode")?.value) || "summary";
    const config=loadModelConfig();
    const signature=JSON.stringify([epoch,task.task_id,mode,config]);
    if(regenerationRequest?.signature!==signature) regenerationRequest={signature,key:window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random()}`};
    if(button) button.disabled=true;
    try {
      const data=await fetchJson(`/tasks/${task.task_id}/regenerate`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({
        mode,idempotency_key:regenerationRequest.key,
      })});
      if(epoch!==accountStateEpoch || (!explicit && state.currentTask?.task_id!==task.task_id)) return;
      regenerationRequest=null;
      queueView?.showDetail(data.task_id);
      startPolling(data.task_id);
      loadHistory().catch(()=>{});
    } catch(error) {
      if(epoch===accountStateEpoch) els.taskMessage.textContent=`重新生成失败：${error.message}`;
    } finally {
      if(button && epoch===accountStateEpoch) button.disabled=false;
    }
  }

  /** 把后端返回的 TaskRecord 渲染到页面上。 */
  function applyTask(task) {
    task = { ...task, used_at: taskUsedAt(task) };
    const previous = state.currentTask;
    const switched = state.renderedTaskId !== task.task_id;
    if (switched) {
      if (state.chatController) {
        state.chatController.abort();
        state.chatController = null;
        setChatBusy(false);
      }
      els.chatMessages.querySelectorAll(".is-thinking").forEach((node) => {
        node.classList.remove("is-thinking");
        node.textContent = "已停止生成。";
      });
      if (state.chatSessions.size > 20) state.chatSessions.delete(state.chatSessions.keys().next().value);
      restoreChatMessages(task);
      els.chatInput.value = "";
      state.transcriptText = "";
      state.summaryText = "";
      renderTranscript("");
      inlineComments?.dispose();
      inlineComments = null;
      els.commentsOutput.textContent = "暂无观众评论";
      state.pendingCookieRetry = null;
      els.copyActionMessage.hidden = true;
      els.copyActionMessage.textContent = "";
      els.transcriptCopyStatus.textContent = "";
    }
    state.currentTask = task;
    const regenerateButton=document.getElementById("regenerateBtn");
    if(regenerateButton) regenerateButton.disabled=!(task.result?.transcript && (task.status==="succeeded" || (task.status==="failed" && task.result?.diagnostics?.transcript_complete===true)));
    state.currentTaskId = task.task_id;
    state.renderedTaskId = task.task_id;
    renderUsedBadge();
    queueView?.onTask(task);
    rememberTask(task.task_id);

    els.taskId.textContent = task.task_id;
    els.taskSource.textContent = isRegeneration(task) ? "复用已有逐字稿生成" : (task.request && task.request.label ? task.request.label : (task.request ? task.request.url : "-"));
    if (activePanelId() === "rawOutput") els.rawOutput.textContent = JSON.stringify(task, null, 2);

    const imageCount = task.result?.media?.image_paths?.length || 0;
    const imageKey = imageCount ? `:images:${imageCount}` : "";
    const hasSubtitles = Boolean(task.result?.segments?.length && task.result.diagnostics?.asr_timestamps !== false);
    const mediaKey = `${task.task_id}:${task.status === "succeeded"}:${task.result?.media?.audio_path || ""}:${hasSubtitles}${imageKey}`;
    const mediaChanged = mediaKey !== state.mediaKey;
    if (mediaChanged) {
      renderMedia(task);
      state.mediaKey = mediaKey;
    }

    if (task.status === "queued") {
      // 保留当前进度宽度，避免打断轮询期间的平滑递增
      setTaskStatus("queued", "任务已提交，等待处理。", parseFloat(els.progressBar.style.width) || 0);
      if (!task.result?.output) els.summaryOutput.textContent = "任务排队中，完成后将显示 AI 总结。";
    } else if (task.status === "running") {
      const readingImages = task.stage === 'reading_images';
      const textLabel = task.result?.media?.source_kind === 'image_post' ? '图片正文' : '逐字稿';
      let message = '正在下载、转写并分析，较长视频可能需要一两分钟。';
      if (isRegeneration(task)) {
        message = `正在复用${textLabel}生成分析，下载和转写已跳过。`;
      } else if (task.result?.transcript) {
        message = `${textLabel}已就绪，AI 分析正在生成。`;
      } else if (readingImages) {
        message = '正在识别图片文字。';
      }
      setTaskStatus("running", message, parseFloat(els.progressBar.style.width) || 0);
      if (!task.result?.output) {
        els.summaryOutput.textContent = isRegeneration(task) || task.result?.transcript ? `${textLabel}已就绪，正在生成 AI 分析…` : readingImages ? '正在逐图识别文字…' : "正在转写/分析中，请稍候…";
      }
    } else if (task.status === "failed") {
      setTaskStatus("failed", task.error || "任务失败。");
      if (!task.result?.output) els.summaryOutput.textContent = els.taskMessage.textContent;
      const platform = isCookieFailure(task.error) && cookiePlatformForUrl(task.request?.url);
      if (platform) {
        state.pendingCookieRetry = {
          platform,
          url: String(task.request.url || ""),
          mode: task.request.mode || "summary",
          useMock: Boolean(task.request.use_mock),
          label: task.request.label,
          ...retryAsrChoice(task),
        };
      }
    } else if (task.status === "paused") {
      setTaskStatus("paused", task.error || "任务已暂停，已完成进度已保留，点击继续即可恢复。", parseFloat(els.progressBar.style.width) || 40);
      if (!task.result?.output) els.summaryOutput.textContent = task.error || "任务已暂停，点击上方「继续分析」即可从已有进度恢复。";
    } else if (task.status === "succeeded") {
      const diag = task.result?.diagnostics || {};
      const notes = window.AsrSettings?.formatCompletionNotes
        ? window.AsrSettings.formatCompletionNotes(diag)
        : [];
      setTaskStatus("succeeded", notes.length ? `分析完成（${notes.join(" · ")}）。` : "分析完成。");
    } else {
      els.commentsOutput.textContent = "暂无观众评论";
    }

    const progressActions = $("#taskProgressActions");
    const pauseBtn = $("#taskPauseBtn");
    const resumeBtn = $("#taskResumeBtn");
    if (progressActions) {
      const actionable = task.status === "queued" || task.status === "running" || task.status === "paused";
      progressActions.hidden = !actionable;
      if (pauseBtn) pauseBtn.hidden = task.status === "paused";
      if (resumeBtn) resumeBtn.hidden = task.status !== "paused";
    }
    const shareBtn = $("#shareCardBtn");
    if (shareBtn) shareBtn.disabled = !(task.result && (task.result.output || task.result.transcript));
    projectsView?.syncTask(task);

    if (task.result) {
      const transcriptTab = document.querySelector('.tab-btn[data-target="transcriptOutput"]');
      if (transcriptTab) transcriptTab.textContent = task.result.media?.source_kind === 'image_post' ? '图片正文' : '逐字稿';
      const output = String(task.result.output || "");
      if (output && (switched || output !== state.summaryText)) {
        state.summaryText = output;
        els.summaryOutput.innerHTML = renderMarkdown(output);
      }
      const transcript = String(task.result.transcript || "");
      if (mediaChanged || transcript !== state.transcriptText || JSON.stringify(previous?.result?.segments) !== JSON.stringify(task.result.segments)) {
        renderTranscript(transcript, task.result.segments);
      }
      const commentJobId = task.result.diagnostics?.comment_job_id;
      if (switched || previous?.result?.diagnostics?.comment_job_id !== commentJobId ||
          (!commentJobId && (previous?.status !== task.status || previous?.result?.comments !== task.result.comments))) {
        renderComments(task);
      }
    }
    if (switched) {
      const defaultPanel = task.request?.mode === 'transcript' ? 'transcriptOutput' : 'summaryOutput';
      document.querySelector(`.tab-btn[data-target="${defaultPanel}"]`)?.click?.();
    }
    studyView?.showTask(task);
    if (switched && task.result && window.location.pathname === "/view/" + task.task_id) {
      const target = new URLSearchParams(window.location.search);
      const query = target.get("transcript_query");
      if (query) {
        const paragraph = target.get("paragraph");
        jumpToStudySource({ query, paragraph: paragraph !== null ? Number(paragraph) : null });
      }
    }
    updateAgentContext();
    renderTiming(task);
    highlightHistory(task.task_id);
  }

  /** 渲染分析计时统计：原视频时长 / 转写用时 / 总用时 / 加速倍数。 */
  function renderTiming(task) {
    const diag = (task.result && task.result.diagnostics) || null;
    if (!diag || task.status !== "succeeded" || task.result?.media?.source_kind === 'image_post') {
      els.timingStats.hidden = true;
      return;
    }
    els.timingStats.hidden = false;
    els.timingDuration.textContent = formatDuration(diag.media_duration_seconds);
    els.timingTranscribe.textContent = diag.skipped_stages?.includes("asr") ? "已跳过" : formatDuration(diag.transcribe_seconds);
    els.timingTotal.textContent = formatDuration(diag.total_seconds);
    els.timingSpeed.textContent = diag.asr_speed_x ? `${diag.asr_speed_x}× 实时` : "—";
  }

  /** 渲染媒体播放器与下载链接（仅在任务成功后展示）。 */
  function renderMedia(task) {
    const isImagePost = task.result?.media?.source_kind === 'image_post';
    const isSubtitle = task.result?.media?.source_kind === 'subtitle';
    const isBilibiliSubtitle = task.result?.media?.source_kind === 'bilibili_subtitle';
    const hasSubtitles = Boolean(task.result?.segments?.length && task.result.diagnostics?.asr_timestamps !== false);
    if (els.imageSourcePanel) {
      const paths = isImagePost ? task.result.media.image_paths || [] : [];
      els.imageSourcePanel.hidden = !paths.length;
      els.imageSourceList.replaceChildren();
      els.imageSourceSummary.textContent = `查看原图（${paths.length} 张）`;
      paths.forEach((_, index) => {
        const link = document.createElement('a');
        link.href = `/tasks/${encodeURIComponent(task.task_id)}/images/${index + 1}`;
        link.target = '_blank';
        link.rel = 'noopener';
        const image = document.createElement('img');
        image.src = link.href;
        image.alt = `原图 ${index + 1}`;
        image.loading = 'lazy';
        const label = document.createElement('span');
        label.textContent = `图片 ${index + 1}`;
        link.append(image, label);
        els.imageSourceList.append(link);
      });
    }
    if (els.contentSourceNotice) {
      els.contentSourceNotice.hidden = !isImagePost && !isSubtitle && !isBilibiliSubtitle;
      const imageHasAudio = Boolean(task.result?.diagnostics?.audio_used_for_transcript);
      els.contentSourceNotice.textContent = isImagePost
        ? (imageHasAudio
          ? `图片文字按原图编号排列，共 ${task.result.media.image_count} 张，并已提取配乐/语音逐字稿。总结依据为图片文字、作品说明与配乐语音。`
          : `图片文字按原图编号排列，共 ${task.result.media.image_count} 张。总结依据为图片文字与作品说明。`)
        : isSubtitle ? '正文和时间轴来自上传的字幕。'
        : isBilibiliSubtitle ? '正文和时间轴来自 B 站字幕。' : '';
    }
    const biliLink = document.getElementById("bilibiliCaptionSource");
    if (biliLink) {
      const source = isBilibiliSubtitle ? task.result.media.source_url : "";
      biliLink.hidden = !/^https:\/\/www\.bilibili\.com\/video\//.test(source);
      biliLink.href = biliLink.hidden ? "#" : source;
    }
    for (const [id, format] of [["subtitleSrt", "srt"], ["subtitleVtt", "vtt"]]) {
      const link = document.getElementById(id);
      if (link) {
        link.hidden = !hasSubtitles;
        link.href = `/tasks/${encodeURIComponent(task.task_id)}/subtitles?format=${format}`;
      }
    }
    els.mediaPanel.hidden = !hasSubtitles;
    els.mediaVideo.hidden = true;
    els.mediaAudio.hidden = true;
    els.mediaVideo.removeAttribute("src");
    els.mediaAudio.removeAttribute("src");
    els.mediaVideo.load();
    els.mediaAudio.load();
    els.mediaDownloadMain.hidden = true;
    els.mediaDownloadAudio.hidden = true;
    els.mediaHint.hidden = true;
    delete els.mediaDownloadMain.dataset.onDemand;

    if (task.status !== "succeeded" || !task.result || !task.result.media) {
      return;
    }

    const audioPath = task.result.media.audio_path;
    if (!audioPath) {
      return;
    }
    els.mediaDownloadMain.hidden = false;

    const taskId = task.task_id;
    const filename = String(audioPath).split(/[\\/]/).pop() || "media";
    const isUpload = String(task.request.url).startsWith("upload://");

    if (VIDEO_EXT_RE.test(filename)) {
      els.mediaVideo.hidden = false;
      els.mediaVideo.src = `/tasks/${taskId}/media`;
      els.mediaVideo.load();
      els.mediaDownloadMain.href = `/tasks/${taskId}/media?download=1`;
      els.mediaDownloadMain.textContent = `下载视频（${filename}）`;
    } else if (AUDIO_EXT_RE.test(filename)) {
      els.mediaAudio.hidden = false;
      els.mediaAudio.src = `/tasks/${taskId}/media`;
      els.mediaAudio.load();
      if (isUpload || isImagePost) {
        // 上传任务没有源视频，只提供原始音频下载
        els.mediaDownloadMain.href = `/tasks/${taskId}/media?download=1`;
        els.mediaDownloadMain.textContent = `${isImagePost ? '下载配乐' : '下载音频'}（${filename}）`;
      } else {
        els.mediaDownloadMain.href = `/tasks/${taskId}/video?download=1`;
        els.mediaDownloadMain.textContent = "下载源视频（mp4）";
        els.mediaDownloadMain.dataset.onDemand = "1";
        els.mediaDownloadAudio.href = `/tasks/${taskId}/media?download=1`;
        els.mediaDownloadAudio.textContent = `下载音频（${filename}）`;
        els.mediaDownloadAudio.hidden = false;
      }
    } else {
      // 扩展名未知：尝试音频播放，同时给出下载入口
      els.mediaAudio.hidden = false;
      els.mediaAudio.src = `/tasks/${taskId}/media`;
      els.mediaAudio.load();
      els.mediaDownloadMain.href = `/tasks/${taskId}/media?download=1`;
      els.mediaDownloadMain.textContent = `下载文件（${filename}）`;
    }

    els.mediaPanel.hidden = false;
  }

  const commentPreferences = {sort:"likes", scope:"roots"};
  let inlineComments = null;

  /** 渲染观众评论（按后端归一化后的 comments 树）。无评论时显示原因/状态。 */
  function renderComments(task, inherit = true) {
    const box = els.commentsOutput;
    box.innerHTML = "";
    inlineComments?.dispose();
    inlineComments = null;
    const result = task.result || {};
    const comments = result.comments;
    const jobId = result.diagnostics?.comment_job_id;
    const sourceTaskId = inherit ? result.diagnostics?.source_task_id : null;
    if (jobId || sourceTaskId) {
      inlineComments = TaskComments.mount(box, {
        jobId, taskId: task.task_id, sourceTaskId, request: fetchJson, renderComment: buildCommentNode,
        onMissing: () => renderComments(task, false),
      });
      inlineComments.setActive(activePanelId() === "commentsOutput");
      return;
    }
    if (!comments || !comments.length) {
      const reason = result.diagnostics?.comments_source ||
        (isRegeneration(task) ? "原任务没有关联的评论记录。" :
          task.request?.with_comments === false ? "此任务未启用评论抓取。" : "暂无评论数据。");
      const empty = document.createElement("div");
      empty.className = "comments-empty";
      empty.textContent = reason;
      box.appendChild(empty);
      return;
    }
    const summary = document.createElement("div");
    summary.className = "comments-summary";
    const flat = CommentUtils.flatten(comments);
    const source = result.diagnostics?.comments_source || "";
    const limited = source.startsWith("抖音评论接口::");
    summary.textContent = `已获取 ${flat.length} 条 · 一级评论 ${comments.length} 条 · 子评论 ${flat.length-comments.length} 条`;
    box.appendChild(summary);
    if (limited) {
      const warning = document.createElement("p");
      warning.className = "comments-empty";
      warning.textContent = "旧版抖音热门样本，不含子评论；排序及前 10 仅针对这些样本，不代表完整评论区。";
      box.append(warning);
    }
    const toolbar = document.createElement("div");
    toolbar.className = "comments-filter-toolbar";
    const makeSelect = (name, key, options) => {
      const label = document.createElement("label");
      label.append(document.createTextNode(name));
      const select = document.createElement("select");
      select.setAttribute("aria-label", name);
      for (const [value, text] of options) {
        const option = document.createElement("option");
        option.value = value;option.textContent = text;select.append(option);
      }
      select.value = commentPreferences[key];
      select.onchange = () => {commentPreferences[key]=select.value;renderComments(task);};
      label.append(select);toolbar.append(label);
    };
    makeSelect("排序", "sort", [["likes","最热 · 点赞数"],["newest","最新 · 发布时间"],["top10","热评前 10"],["collected","采集顺序"]]);
    makeSelect("范围", "scope", [["roots","一级评论"],["all","全部评论"],["replies","仅子评论"]]);
    box.append(toolbar);
    const list = document.createElement("ul");
    list.className = "comment-list";
    const visible = CommentUtils.select(comments, commentPreferences.sort, commentPreferences.scope);
    visible.forEach((comment) => list.appendChild(buildCommentNode(comment, commentPreferences.scope==="roots")));
    if (!visible.length) {
      const empty = document.createElement("li");empty.className="comments-empty";empty.textContent="当前范围暂无已获取评论。";list.append(empty);
    }
    box.appendChild(list);
  }

  function buildCommentNode(comment, includeReplies = true, loadReplies) {
    const li = document.createElement("li");
    li.className = "comment-item";
    const head = document.createElement("div");
    head.className = "comment-head";
    const name = document.createElement("span");
    name.className = "comment-author";
    name.textContent = comment.author_nickname || "观众";
    const like = document.createElement("span");
    like.className = "comment-like";
    like.textContent = "👍 " + (comment.like_count || 0);
    head.appendChild(name);
    head.appendChild(like);
    const body = document.createElement("div");
    body.className = "comment-body";
    body.textContent = comment.content || "";
    li.appendChild(head);
    li.appendChild(body);
    const time = document.createElement("small");
    time.className = "comment-time";
    time.textContent = CommentUtils.formatTime(comment.create_time);
    if (comment.root_comment_id)time.textContent+=` · 回复 ${comment.parent_comment_id || comment.root_comment_id}`;
    li.append(time);
    const pictures = (comment.pictures || []).filter(url => /^https?:\/\//i.test(url));
    if (pictures.length) {
      const gallery = document.createElement("div");
      gallery.className = "comment-pictures";
      for (const url of pictures) {
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        const image = document.createElement("img");
        image.src = url;
        image.alt = "评论图片";
        image.loading = "lazy";
        image.referrerPolicy = "no-referrer";
        link.append(image);
        gallery.append(link);
      }
      li.append(gallery);
    }
    if (includeReplies && comment.sub_comments && comment.sub_comments.length) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = `回复 (${CommentUtils.flatten(comment.sub_comments).length})`;
      const sub = document.createElement("ul");
      sub.className = "comment-sublist";
      comment.sub_comments.forEach((subComment) => sub.appendChild(buildCommentNode(subComment)));
      details.append(summary,sub);li.append(details);
    } else if (includeReplies && loadReplies && !comment.root_comment_id && comment.reply_count > 0) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = `展开回复 (${comment.reply_count})`;
      const sub = document.createElement("ul");
      sub.className = "comment-sublist";
      const message = document.createElement("p");
      message.className = "comments-empty";
      message.setAttribute("role", "status");
      const more = document.createElement("button");
      more.type = "button";
      more.className = "btn btn-secondary";
      more.textContent = "更多回复";
      more.hidden = true;
      let offset = 0, loaded = false;
      async function readReplies() {
        if (more.disabled) return;
        more.disabled = true;
        message.textContent = "正在读取回复…";
        try {
          const page = await loadReplies(comment.comment_id, offset);
          if (!li.isConnected) return;
          sub.append(...page.items.map(row => buildCommentNode(row, false)));
          offset += page.items.length;
          loaded = true;
          more.textContent = "更多回复";
          more.hidden = offset >= page.total || !page.items.length;
          message.textContent = offset ? "" : "暂未抓取到回复。";
        } catch (error) {
          message.textContent = `读取回复失败。 ${error.message}`;
          more.textContent = "重试读取回复";
          more.hidden = false;
        } finally {
          more.disabled = false;
        }
      }
      more.onclick = readReplies;
      details.addEventListener("toggle", () => {
        summary.textContent = details.open ? "收起回复" : `展开回复 (${comment.reply_count})`;
        if (details.open && !loaded) readReplies();
      });
      details.append(summary, sub, message, more);
      li.append(details);
    }
    return li;
  }

  /* ======================================================================
   * 6. 任务提交与轮询
   * ==================================================================== */

  function stopPolling() {
    window.clearTimeout(state.pollTimer);
    state.pollTimer = null;
    state.watchVersion += 1;
    if (state.streamController) state.streamController.abort();
    state.streamController = null;
  }

  /**
   * 新建干净对话：清空当前展示的会话视图（任务状态 / 进度条 / 结果 / AI 对话），
   * 停止轮询，但**不删除任何历史任务记录**。
   * 目的在于让用户直接在新的输入框里粘贴链接，而不必去历史任务里重新复制。
   */
  function resetCurrentSession() {
    stopPolling();
    inlineComments?.dispose();
    inlineComments = null;
    if (state.chatController) state.chatController.abort();
    state.chatController = null;
    setChatBusy(false);
    rememberTask(null);
    state.currentTaskId = null;
    state.currentTask = null;
    studyView?.showTask(null);
    state.renderedTaskId = null;
    state.mediaKey = null;
    state.pendingCookieRetry = null;
    renderUsedBadge();
    els.copyActionMessage.hidden = true;

    // 任务状态卡片回到待命
    els.taskStatusBadge.className = "badge badge-muted";
    els.taskStatusBadge.textContent = "待命";
    els.taskId.textContent = "—";
    els.taskSource.textContent = "—";
    els.taskMessage.classList.remove("is-error");
    els.taskMessage.textContent = "已新建干净对话，粘贴链接或上传文件开始分析。";
    els.taskCookieNotice.hidden = true;
    els.progressBar.classList.remove("is-done", "is-failed");
    els.progressBar.style.width = "0%";
    els.progressPercent.textContent = "0%";

    // 计时统计
    els.timingStats.hidden = true;
    els.timingDuration.textContent = "—";
    els.timingTranscribe.textContent = "—";
    els.timingTotal.textContent = "—";
    els.timingSpeed.textContent = "—";

    // 结果区：回到默认，并切回「总结」Tab
    els.summaryOutput.innerHTML = "等待分析任务完成后显示结果...";
    els.transcriptOutput.textContent = "暂无逐字稿";
    els.transcriptToolbar.hidden = true;
    els.transcriptCopyStatus.textContent = "";
    state.transcriptText = "";
    state.summaryText = "";
    els.commentsOutput.textContent = "暂无观众评论";
    els.rawOutput.textContent = "{}";
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.target === "summaryOutput");
    });
    ["summaryOutput", "transcriptOutput", "commentsOutput", "rawOutput"].forEach((id) => {
      const panel = document.getElementById(id);
      if (panel) {
        panel.style.display = id === "summaryOutput" ? "block" : "none";
      }
    });
    syncResultActions();

    // 媒体区
    renderMedia({ status: "queued", result: null, request: { url: "" } });

    // AI 对话区：回到欢迎语
    els.chatMessages.innerHTML = WELCOME_HTML;
    updateAgentContext();

    // 清除历史列表高亮
    highlightHistory(null);
  }

  /** Prefer resumable events; fall back to non-overlapping, retryable polling. */
  function startPolling(taskId) {
    stopPolling();
    const version = state.watchVersion;
    state.currentTaskId = taskId;
    rememberTask(taskId);
    els.taskId.textContent = taskId;
    if (state.renderedTaskId !== taskId) {
      state.currentTask = null;
      els.progressBar.style.width = "0%";
      els.progressPercent.textContent = "0%";
      setTaskStatus("queued", "任务已提交，正在等待后端处理。");
    }
    let failures = 0;
    let nextStreamAt = 0;
    const current = () => state.watchVersion === version && state.currentTaskId === taskId;
    const accept = (task) => {
      if (!current()) return true;
      applyTask(task);
      if (task.status === "succeeded" || task.status === "failed") {
        stopPolling();
        loadHistory().catch(() => {});
        return true;
      }
      if (task.progress != null) setRealProgress(task);
      else easeProgress(task.status);
      return false;
    };

    const tick = async () => {
      if (!current()) return;
      if (Date.now() >= nextStreamAt) {
        const controller = new AbortController();
        state.streamController = controller;
        try {
          await fetchEvents(`/tasks/${taskId}/events`, {}, (event, data) => {
            if (!current()) return true;
            failures = 0;
            if (event === "snapshot" || event === "complete") return accept(data);
            if (!state.currentTask) return false;
            if (event === "progress") return accept(Object.assign({}, state.currentTask, data));
            if (event === "delta" && state.currentTask.result) {
              const result = Object.assign({}, state.currentTask.result, { output: state.currentTask.result.output + data.text });
              applyTask(Object.assign({}, state.currentTask, { result }));
            }
            return false;
          }, controller);
          return;
        } catch (error) {
          if (!current()) return;
          nextStreamAt = error.status === 404 ? Infinity : Date.now() + 30000;
        } finally {
          if (state.streamController === controller) state.streamController = null;
        }
      }
      try {
        const task = await fetchJson(`/tasks/${taskId}`, {}, 10000);
        if (accept(task)) return;
        failures = 0;
      } catch (error) {
        if (!current()) return;
        if ([401, 403, 404].includes(error.status)) {
          stopPolling();
          if (error.status === 404) rememberTask(null);
          els.taskMessage.textContent = error.status === 404 ? "任务不存在或已被删除。" : "登录或访问令牌已失效，请重新验证。";
          if (document.body.dataset.view === "detail") queueView?.onTaskError(els.taskMessage.textContent);
          return;
        }
        failures += 1;
        els.taskMessage.textContent = "连接暂时中断，正在重试；后台任务不受影响。";
        els.taskMessage.classList.remove("is-error");
      }
      if (current()) state.pollTimer = window.setTimeout(tick, Math.min(POLL_INTERVAL_MS * (2 ** failures), 15000));
    };

    tick();
  }

  function setUploadBusy(busy) {
    els.uploadSubmit.disabled = busy || !identityResolved;
    els.mediaFile.disabled = busy;
    els.uploadMode.disabled = busy;
    els.uploadReal.disabled = busy;
  }

  function renderUploadProgress(progress) {
    const percent = progress.stage === "hashing" ? progress.hashPercent || 0
      : Math.min(100, (progress.uploadedBytes || 0) / (progress.totalBytes || 1) * 100);
    els.uploadProgress.hidden = progress.stage === "cancelled";
    els.uploadProgressBar.value = percent;
    const amount = `${((progress.uploadedBytes || 0) / 1048576).toFixed(1)} / ${((progress.totalBytes || 0) / 1048576).toFixed(1)} MB`;
    const messages = {
      hashing: `正在校验文件 ${Math.floor(percent)}%`,
      uploading: `已上传 ${Math.floor(percent)}% · ${amount}${progress.retrying ? " · 连接中断，正在重试" : ""}`,
      completing: "上传完成，正在校验并加入分析队列…",
      paused: `已暂停 · ${amount}，点击继续即可续传。`,
      done: "上传完成，已加入分析队列。",
      cancelled: "上传已取消。",
    };
    els.uploadProgressText.textContent = messages[progress.stage] || "正在准备上传…";
    els.uploadPause.hidden = !["hashing", "uploading"].includes(progress.stage);
    els.uploadCancel.hidden = ["done", "cancelled"].includes(progress.stage);
    els.uploadCancel.disabled = progress.stage === "completing";
    if (progress.stage === "hashing") els.uploadSubmit.textContent = "正在校验文件…";
    if (progress.stage === "uploading") els.uploadSubmit.textContent = `上传中 ${Math.floor(percent)}%`;
    if (progress.stage === "completing") els.uploadSubmit.textContent = "正在提交分析…";
  }

  function getUploadClient() {
    if (!uploadClient) uploadClient = new window.ResumableUpload.ResumableUploader({
      request: fetchJson,
      storageKey: `videoinsight_uploads_v1:${state.uploadOwner || getClientId()}`,
      onProgress: renderUploadProgress,
    });
    return uploadClient;
  }

  function renderUploadResumeHint() {
    if (!identityResolved) return;
    const pending = getUploadClient().pending();
    els.uploadResumeHint.hidden = pending.length === 0;
    $("#workspaceUploadPending").hidden = pending.length === 0;
    if (pending.length) {
      els.uploadResumeHint.textContent = `有未完成的上传：${pending[0].filename}。重新选择原文件并点击上传即可续传；也可以取消此上传。`;
      els.uploadCancel.hidden = false;
    }
  }

  /** 分片上传文件，完成后接入原有分析队列。 */
  async function submitUpload(event) {
    event.preventDefault();
    if (!identityResolved) return;
    const file = els.mediaFile.files && els.mediaFile.files[0];
    if (!file) {
      setTaskStatus("failed", "请先选择音频、视频或字幕文件。");
      queueView?.notify("请先选择音频、视频或字幕文件。", true);
      return;
    }

    const mode = els.uploadMode.value;
    const useMock = mode === "transcript" ? false : !els.uploadReal.checked;
    const llmPayload = analysisModelPayload(mode, useMock);
    if (llmPayload === null) {
      return;
    }
    const asrOptions = /\.(srt|vtt)$/i.test(file.name) ? {} : asrPayload(useMock);
    if (asrOptions === null) return;

    setUploadBusy(true);
    els.uploadResumeHint.hidden = true;
    try {
      const data = await getUploadClient().upload(file, { mode, use_mock: useMock, ...asrOptions, ...llmPayload });
      if (!data) return;
      els.taskSource.textContent = file.name;
      await queueView.onSubmitted(data.task_id);
    } catch (error) {
      els.uploadProgress.hidden = false;
      els.uploadProgressText.textContent = `上传暂未完成：${error.message} 已确认的分片会保留，可点击继续或取消。`;
      els.uploadPause.hidden = true;
      els.uploadCancel.hidden = false;
      els.uploadCancel.disabled = false;
      queueView?.notify(`上传暂未完成：${error.message}`, true);
    } finally {
      setUploadBusy(false);
      syncAnalysisModeUi();
      renderUploadResumeHint();
    }
  }

  function retryAsrChoice(task) {
    const previous = task.request?.asr_provider || task.result?.diagnostics?.asr_provider;
    const provider = ["groq", "cloudflare", "siliconflow", "siliconflow_qwen", "faster_whisper"].includes(previous) ? previous : null;
    return { asrProvider: provider, requireTimestamps: task.request?.asr_require_timestamps !== false,
      asrConsent: provider === "siliconflow_qwen" ? { asr_paid_authorized: task.request?.asr_paid_authorized === true, asr_fallback_authorized: task.request?.asr_fallback_authorized === true } : {} };
  }

  function asrPayload(useMock, requireSelected = false, tryPlatformSubtitles = false) {
    const select = document.getElementById("asrProvider");
    const provider = select?.value;
    const blocked = select?.selectedOptions?.[0]?.disabled;
    const qwenTimestamps = document.getElementById("asrQwenTimestamps");
    const payload = window.AsrSettings?.resolveAsrSubmission
      ? window.AsrSettings.resolveAsrSubmission({
          provider,
          blocked: Boolean(blocked),
          useMock: Boolean(useMock),
          requireSelected: Boolean(requireSelected),
          tryPlatformSubtitles: Boolean(tryPlatformSubtitles),
          qwenTimestampsChecked: Boolean(qwenTimestamps?.checked),
          qwenTimestampsDisabled: Boolean(qwenTimestamps?.disabled),
        })
      : (!useMock && !tryPlatformSubtitles && (blocked || (requireSelected && !provider)))
        ? null
        : (provider ? { asr_provider: provider, asr_require_timestamps: provider !== "siliconflow" && (provider !== "siliconflow_qwen" || Boolean(qwenTimestamps && !qwenTimestamps.disabled && qwenTimestamps.checked)) } : {});
    if (payload === null) {
      const message = "请先在「转写服务」中选择可用服务。";
      select?.closest("details")?.setAttribute("open", "");
      setTaskStatus("failed", message);
      queueView?.notify(message, true);
      return null;
    }
    return payload;
  }

  const asrSettingsView = window.AsrSettings?.create({ document, request: (url, options) => fetchJson(url, options, 40000), onChange: (config, chosen) => renderAsrProviders(config, chosen) });

  function updateAsrSelection(select) {
    const option = select.selectedOptions?.[0];
    const issue = document.getElementById("asrProviderIssue");
    const qwenGroup = document.getElementById("asrQwenTimestampsGroup");
    const qwenCheckbox = document.getElementById("asrQwenTimestamps");
    const isQwen = select.value === "siliconflow_qwen";
    if (qwenGroup) qwenGroup.hidden = !isQwen || option?.dataset.fallbackOnly === "1";
    if (qwenCheckbox) {
      const unavailable = !isQwen || option?.dataset.timestampsUnavailable === "1";
      qwenCheckbox.disabled = unavailable;
      if (unavailable) qwenCheckbox.checked = false;
    }
    const statusText = isQwen && option?.dataset.fallbackOnly !== "1"
      ? (qwenCheckbox?.checked ? "Qwen3-ASR · 精确时间戳（离线 Whisper）" : "Qwen3-ASR · 快速纯文本")
      : (option?.textContent || "读取配置中");
    document.getElementById("asrSelectionStatus").textContent = statusText;
    issue.textContent = option?.dataset.issue || "";
    issue.hidden = !issue.textContent;
  }

  function renderAsrProviders(config, chosen) {
    const select = document.getElementById("asrProvider");
    if (!select || !config) return;
    const preferred = chosen || select.value;
    const names = {
      faster_whisper: "离线 Whisper · 时间戳 · 无 API 费用",
      siliconflow: "硅基流动 SenseVoice · 免费快速纯文本",
      siliconflow_qwen: "Qwen3-ASR · 付费云端（默认快转纯文本，可选时间戳）",
      cloudflare: "Cloudflare Whisper · 时间戳 · 需验证免费计划",
      groq: "Groq Whisper · 时间戳",
    };
    const available = item => item?.configured || item?.fallback_available || item?.plain_text_available;
    const defaultService = config.providers.find(item => item.id === config.default);
    select.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = defaultService ? "请选择可用的转写服务" : "服务器默认服务";
    placeholder.disabled = Boolean(defaultService);
    if (defaultService?.configuration_issue) placeholder.dataset.issue = `默认服务不可用。${defaultService.configuration_issue}。`;
    select.appendChild(placeholder);
    for (const item of config.providers) {
      const option = document.createElement("option");
      option.value = item.id;
      option.disabled = !available(item);
      if (item.id === "siliconflow_qwen" && !item.configured && item.plain_text_available) {
        option.textContent = "Qwen3-ASR · 付费云端（快速纯文本，无时间戳）";
        option.dataset.timestampsUnavailable = "1";
        option.dataset.issue = item.fallback_available
          ? `${item.configuration_issue}。当前将直连付费 Qwen 云端快速输出纯文本，失败后自动切换 SenseVoiceSmall 免费兜底。`
          : `${item.configuration_issue}。当前将直连付费 Qwen 云端快速输出纯文本。`;
      } else if (item.fallback_available) {
        option.textContent = "Qwen3-ASR · SenseVoiceSmall 免费兜底（纯文本）";
        option.dataset.timestampsUnavailable = "1";
        option.dataset.fallbackOnly = "1";
        option.dataset.issue = `${item.configuration_issue}。音频将由 SenseVoiceSmall 免费转写，只输出纯文本。`;
      } else {
        option.textContent = (names[item.id] || item.id) + (option.disabled ? "（暂不可用）" : "");
      }
      select.appendChild(option);
    }
    select.value = config.providers.some(item => item.id === preferred && available(item)) ? preferred : available(defaultService) ? config.default : "";
    select.onchange = () => updateAsrSelection(select);
    const qwenCheckbox = document.getElementById("asrQwenTimestamps");
    if (qwenCheckbox) qwenCheckbox.onchange = () => updateAsrSelection(select);
    updateAsrSelection(select);
  }

  function submitLinkTask(body, submissionKey) {
    const headers = { "Content-Type": "application/json" };
    if (submissionKey) headers["Idempotency-Key"] = submissionKey;
    return fetchJson("/analyze", { method: "POST", headers, body: JSON.stringify(body) }, 20000);
  }

  function batchAnalysisOptions() {
    const mode = els.linkMode.value;
    const useMock = mode === "transcript" ? false : !els.linkReal.checked;
    const llm = analysisModelPayload(mode, useMock);
    const asr = asrPayload(useMock, false, true);
    return llm && asr ? { mode, use_mock: useMock, ...asr, ...llm } : null;
  }

  async function startLinkAnalysis({ url, mode, useMock, label, asrProvider = null, requireTimestamps = true, asrConsent = {}, useCurrentAsr = false }, automaticRetry = false) {
    if (!identityResolved) return;
    if (!url) {
      setTaskStatus("failed", "请输入视频链接。");
      queueView?.notify("请输入视频链接。", true);
      return;
    }

    const llmPayload = analysisModelPayload(mode, useMock);
    if (llmPayload === null) {
      return;
    }
    const tryPlatformSubtitles = !useCurrentAsr && cookiePlatformForUrl(url) === "bili";
    const asrOptions = asrProvider ? { asr_provider: asrProvider, asr_require_timestamps: requireTimestamps, ...asrConsent } : asrPayload(useMock, useCurrentAsr, tryPlatformSubtitles);
    if (asrOptions === null) return;

    els.linkSubmit.disabled = true;
    els.linkSubmit.textContent = automaticRetry ? "登录成功，正在重试..." : "提交中...";
    try {
      const body = { url, mode, use_mock: useMock, ...asrOptions, ...llmPayload };
      if (useCurrentAsr) body.skip_transcript_reuse = true;
      const projectId = projectsView?.getNewTaskProjectId?.();
      if (projectId) body.project_id = projectId;
      if (label) {
        body.label = label;
      }
      const data = await submitLinkTask(body);
      state.pendingCookieRetry = null;
      await queueView.onSubmitted(data.task_id);
    } catch (error) {
      setTaskStatus("failed", `提交失败：${error.message}`);
      queueView?.notify(`提交失败：${error.message}`, true);
    } finally {
      els.linkSubmit.disabled = !identityResolved;
      syncAnalysisModeUi();
    }
  }

  /** 链接分析。 */
  async function submitLink(event) {
    event.preventDefault();
    const mode = els.linkMode.value;
    // 优先使用解析出的干净链接与标签；未解析（如纯链接）时退回输入框原文。
    const parsed = state.parsedLink?.input === els.videoUrl.value.trim() ? state.parsedLink : null;
    const url = (parsed && parsed.url) ? parsed.url : els.videoUrl.value.trim();
    const label = (parsed && parsed.url && els.linkLabel.value.trim()) ? els.linkLabel.value.trim() : (parsed ? parsed.label : null);
    await startLinkAnalysis({
      url: url,
      mode: mode,
      useMock: mode === "transcript" ? false : !els.linkReal.checked,
      label: label,
    });
  }

  /** 防抖解析分享文案：实时调用 /parse-link 预览干净链接与可编辑标签。 */
  function attachLinkParser() {
    let timer = null;
    let revision = 0;
    els.videoUrl.addEventListener("input", () => {
      const text = els.videoUrl.value.trim();
      const current = ++revision;
      clearTimeout(timer);
      // A submit during the debounce window must use the new input, not the old preview.
      state.parsedLink = null;
      els.linkPreview.classList.add("hidden");
      if (!text) return;
      timer = setTimeout(async () => {
        try {
          const data = await fetchJson("/parse-link", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: text }),
          }, 8000);
          if (current !== revision || els.videoUrl.value.trim() !== text) return;
          state.parsedLink = { ...data, input: text };
          renderLinkPreview(data);
        } catch {
          // Submission also parses raw share text on the server.
        }
      }, 350);
    });
  }

  /** 渲染解析预览：平台徽标 + 干净链接 + 可编辑标签。 */
  function renderLinkPreview(data) {
    els.linkPreviewBadge.textContent = data.platform || "未知平台";
    els.linkPreviewBadge.className = `platform-badge platform-${String(data.platform || "").toLowerCase()}`;
    els.linkPreviewUrl.textContent = data.url || "（未识别到链接）";
    els.linkLabel.value = data.label || "";
    els.linkPreviewNote.textContent = data.note || "";
    els.linkPreview.classList.toggle("hidden", !data.url);
  }

  async function retryPendingCookieTask(platform) {
    const pending = state.pendingCookieRetry;
    if (!pending || (platform && pending.platform !== platform)) return;
    state.pendingCookieRetry = null;
    await startLinkAnalysis(pending, true);
  }

  /* ======================================================================
   * 7. 历史任务
   * ==================================================================== */

  /** 侧栏与工作台共用轻量队列快照，避免独立轮询产生陈旧状态。 */
  async function loadHistory() {
    await queueView?.refresh(true);
  }

  /** 计算任务的显示标题：优先 AI 摘要标题，其次媒体标题，最后模式名。 */
  function taskDisplayTitle(task) {
    if (task.title && task.title.trim()) return task.title.trim();
    if (task.media_title && task.media_title.trim() && !task.media_title.startsWith("upload://")) return task.media_title;
    const result = task.result || {};
    if (result.title && result.title.trim()) {
      return result.title.trim();
    }
    const mediaTitle = result.media && result.media.title;
    if (mediaTitle && mediaTitle.trim() && !String(mediaTitle).startsWith("upload://")) {
      return mediaTitle.trim();
    }
    const mode = task.request && task.request.mode;
    if (task.request?.label) return task.request.label;
    if (task.request?.url?.startsWith("upload://")) return task.request.url.slice(9);
    return MODE_TEXT[mode] || mode || "任务";
  }

  /** 渲染历史任务列表。 */
  function renderHistory(tasks) {
    for (const task of tasks) {
      if (task.used_at) state.usedTasks.set(task.task_id, task.used_at);
    }
    renderUsedBadge();
    const signature = JSON.stringify(tasks.map((task) => [
      task.task_id, task.status, taskDisplayTitle(task), task.request?.label,
      task.request?.url, task.created_at, taskUsedAt(task),
    ]));
    const historyCount = $("#historyCount");
    if (historyCount) historyCount.textContent = tasks.length ? String(tasks.length) : "";
    els.historyMessage.textContent = "";
    if (signature === state.historySignature) return;
    state.historySignature = signature;
    els.historyList.innerHTML = "";

    if (!tasks.length) {
      const empty = document.createElement("div");
      empty.className = "history-empty";
      empty.textContent = "暂无历史任务";
      els.historyList.appendChild(empty);
      els.historyMessage.textContent = "";
      return;
    }

    let lastDate = "";
    const dayFormat = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" });
    tasks.forEach((task) => {
      const created = new Date(task.created_at);
      const day = Number.isNaN(created.valueOf()) ? "日期未知" : dayFormat.format(created);
      if (day !== lastDate) {
        const heading = document.createElement("div");
        heading.className = "history-day";
        heading.textContent = day;
        els.historyList.appendChild(heading);
        lastDate = day;
      }
      const item = document.createElement("div");
      item.className = "history-mini-item";
      item.dataset.taskId = task.task_id;

      const top = document.createElement("div");
      top.className = "history-mini-top";
      const mode = document.createElement("a");
      mode.href = "/view/" + encodeURIComponent(task.task_id);
      mode.className = "history-mini-mode";
      mode.textContent = truncate(taskDisplayTitle(task), 30);
      mode.title = taskDisplayTitle(task) + "\n" + formatTime(task.created_at);
      const badge = document.createElement("span");
      badge.className = `badge ${STATUS_BADGE[task.status] || "badge-muted"}`;
      badge.textContent = STATUS_TEXT[task.status] || task.status;
      top.append(mode, badge);

      const url = document.createElement("div");
      url.className = "history-mini-url";
      const labelText = task.request && task.request.label;
      url.textContent = isRegeneration(task) ? "复用已有逐字稿生成" : truncate(labelText || (task.request && task.request.url), 36);
      url.title = isRegeneration(task) ? "复用已有逐字稿生成" : (labelText ? `${labelText}\n${task.request && task.request.url || ""}` : (task.request && task.request.url) || "");

      const meta = document.createElement("div");
      meta.className = "history-mini-meta";
      const usedAt = taskUsedAt(task);
      if (usedAt) {
        const used = document.createElement("span");
        used.className = "task-used-badge";
        used.textContent = "已使用";
        used.title = `首次复制：${formatTime(usedAt)}`;
        meta.append(used);
      }
      const del = document.createElement("button");
      del.type = "button";
      del.className = "history-delete";
      del.textContent = "删除";
      del.addEventListener("click", (event) => {
        event.stopPropagation();
        deleteHistoryTask(task.task_id);
      });
      meta.append(del);

      item.append(top, url, meta);
      item.addEventListener("click", (event) => {
        if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        openHistoryTask(task.task_id);
      });
      els.historyList.appendChild(item);
    });

    highlightHistory(state.currentTaskId);
  }

  /** 高亮当前查看的任务。 */
  function highlightHistory(taskId) {
    els.historyList.querySelectorAll(".history-mini-item").forEach((item) => {
      item.classList.toggle("is-active", item.dataset.taskId === taskId);
    });
  }

  /** 回看某个历史任务。 */
  async function openHistoryTask(taskId, navigation) {
    els.taskCookieNotice.hidden = true;
    queueView?.showDetail(taskId, navigation);
    stopPolling();
    inlineComments?.setActive(false);
    const version = state.watchVersion;
    try {
      const task = await fetchJson(`/tasks/${taskId}`, {}, 10000);
      if (version !== state.watchVersion) return;
      applyTask(task);
      inlineComments?.setActive(activePanelId() === "commentsOutput");
      if (task.status === "queued" || task.status === "running") {
        startPolling(taskId);
      }
    } catch (error) {
      if (version !== state.watchVersion) return;
      if (error.status === 404) {
        rememberTask(null);
        setTaskStatus("failed", "任务不存在或已被删除。");
        queueView?.onTaskError("任务不存在、已被删除或当前会话无权访问。");
      } else if ([401, 403].includes(error.status)) {
        els.taskMessage.textContent = "登录或访问令牌已失效，请重新验证。";
        queueView?.onTaskError(els.taskMessage.textContent);
      } else {
        startPolling(taskId);
        els.taskMessage.textContent = "连接暂时中断，正在恢复任务状态。";
      }
    }
  }

  function forgetDeletedTask(taskId) {
    state.chatSessions.delete(taskId);
    try {
      const cache = JSON.parse(localStorage.getItem(chatStorageKey()) || "{}");
      delete cache[taskId];
      localStorage.setItem(chatStorageKey(), JSON.stringify(cache));
    } catch (error) { /* Storage may be disabled. */ }
    if (state.currentTaskId === taskId) {
      stopPolling();
      state.currentTaskId = null;
      state.currentTask = null;
      rememberTask(null);
      updateAgentContext();
      if (document.body.dataset.view === "detail") queueView?.showHome();
    }
    state.usedTasks.delete(taskId);
  }

  /** 删除历史任务并刷新列表。 */
  async function deleteHistoryTask(taskId) {
    const ok = window.VideoDialog
      ? await window.VideoDialog.confirm({
        title: "删除历史任务？",
        message: `任务 ${taskId.slice(0, 8)} 关联的结果文件与临时文件会一并删除且无法恢复。`,
        confirmText: "确认删除",
        danger: true,
      })
      : true;
    if (!ok) {
      return;
    }
    try {
      await fetchJson(`/tasks/${taskId}`, { method: "DELETE" }, 15000);
      forgetDeletedTask(taskId);
      await queueView.refresh(true);
    } catch (error) {
      els.historyMessage.textContent = `删除失败：${error.message}`;
    }
  }

  function refreshCookieStatus() {
    return platformCookies?.refresh();
  }

  /* ======================================================================
   * 10. AI Agent 对话
   * ==================================================================== */

  /** 更新对话框右上角的上下文徽章。 */
  function updateAgentContext() {
    const hasModel = Boolean(loadModelConfig() || serverModelConfig);
    const setup = document.getElementById("modelRequired");
    if (setup) setup.hidden = hasModel;
    if (!hasModel) {
      els.agentContext.className = "badge badge-danger";
      els.agentContext.textContent = "未配置 API Key";
      els.agentContext.title = "请先在模型设置中配置你的 API Key";
      return;
    }
    const task = state.currentTask;
    if (!task) {
      els.agentContext.className = "badge badge-muted";
      els.agentContext.textContent = "未选择任务";
      return;
    }
    if (task.status !== "succeeded") {
      els.agentContext.className = "badge badge-accent";
      els.agentContext.textContent = `任务${STATUS_TEXT[task.status] || task.status}，暂不可提问`;
      return;
    }
    const title = (task.result && task.result.media && task.result.media.title) || task.task_id.slice(0, 8);
    const config = loadModelConfig() || serverModelConfig;
    const modelLabel = config && config.model ? ` · ${config.model}` : "";
    els.agentContext.className = "badge badge-agent";
    els.agentContext.textContent = '基于当前视频';
    els.agentContext.title = `${title}${modelLabel} · ${task.task_id}`;
  }

  /**
   * 追加一条气泡消息。
   * @param {"user"|"agent"} role 发言角色
   * @param {string} text 文本内容
   * @param {{error?: boolean, thinking?: boolean}} [options] 附加样式
   * @returns {HTMLElement} 气泡内容节点，便于后续更新
   */
  function appendBubble(role, text, options = {}) {
    const bubble = document.createElement("div");
    bubble.className = `chat-bubble ${role}`;
    if (options.error) {
      bubble.classList.add("is-error");
    }

    const avatar = document.createElement("div");
    avatar.className = "chat-avatar";
    avatar.textContent = role === "user" ? "我" : "AI 助手";

    const content = document.createElement("div");
    content.className = "chat-content";
    if (options.thinking) {
      content.classList.add("is-thinking");
      content.textContent = text;
    } else if (role === "agent") {
      content.innerHTML = renderMarkdown(text);
    } else {
      content.textContent = text;
    }

    bubble.append(avatar, content);
    const log = els.chatMessages;
    const follow = log.scrollHeight - log.clientHeight - log.scrollTop < 56;
    log.appendChild(bubble);
    if (role === "user" || follow) scrollChatToBottom();
    return content;
  }

  function scrollChatToBottom() {
    els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
  }

  /** 切换发送按钮与快捷 Prompt 的可用状态。 */
  function setChatBusy(busy) {
    els.sendChatBtn.disabled = busy || !identityResolved;
    els.sendChatBtn.textContent = busy ? "思考中..." : "发送";
    els.promptChips.querySelectorAll(".chip-btn").forEach((chip) => {
      chip.disabled = busy || !identityResolved;
    });
  }

  /**
   * 发送问题到后端 /tasks/{id}/chat。
   * 未配置用户自己的 API Key 时，先提示去「模型设置」配置，不发起对话。
   * @param {string} rawQuestion 用户问题
   */
  async function sendChat(rawQuestion) {
    if (!identityResolved || state.chatController) return;
    const question = String(rawQuestion || "").trim();
    if (!question) {
      return;
    }

    // 已保存的模型配置由后端按当前身份加载。
    const llmConfig = loadModelConfig();
    if (!llmConfig && !serverModelConfig) {
      appendBubble(
        "agent",
        "开始对话前，请先在左侧「⚙️ 模型设置」中填写你自己的模型 API Key（如 DeepSeek / OpenAI）。\n\n配置完成后即可使用你自己的模型进行 AI 对话。",
        { error: true },
      );
      scrollToSettings();
      return;
    }

    let task = state.currentTask;
    if (!task) {
      // 未选中任务时，自动拾取最近一个成功任务作为对话上下文
      task = await pickRecentSucceededTask();
      if (!identityResolved) return;
      if (task) {
        applyTask(task);
        updateAgentContext();
        highlightHistory(task.task_id);
      }
    }
    if (!task) {
      appendBubble("agent", "还没有可对话的分析结果。请先上传文件或提交链接完成一次分析，完成后我就能基于转写稿回答你的问题。", { error: true });
      return;
    }
    if (task.status !== "succeeded") {
      appendBubble(
        "agent",
        `当前任务还${STATUS_TEXT[task.status] || "未完成"}，请等分析完成后再提问。`,
        { error: true },
      );
      return;
    }

    document.getElementById("promptMenu").open = false;
    const messages = loadChatMessages(task.task_id).slice();
    const chatEpoch=accountStateEpoch;
    const history = chatHistory(messages);
    const reply = { role: "assistant", content: "", complete: false };
    messages.push({ role: "user", content: question.slice(0, 20000), complete: true }, reply);
    saveChatMessages(task.task_id, messages);
    appendBubble("user", question);
    els.chatInput.value = "";
    const thinking = appendBubble("agent", "思考中...", { thinking: true });
    setChatBusy(true);
    const controller = new AbortController();
    state.chatController = controller;
    let answer = "";
    let failureMessage = "";
    let renderTimer = null;
    let lastSavedAt = 0;
    const render = (forceSave = false) => {
      renderTimer = null;
      if (!thinking.isConnected || chatEpoch!==accountStateEpoch) return;
      const follow = els.chatMessages.scrollHeight - els.chatMessages.clientHeight - els.chatMessages.scrollTop < 56;
      thinking.classList.remove("is-thinking");
      thinking.innerHTML = renderMarkdown(answer);
      window.VideoEvidence?.decorate(thinking, reply.sources, evidenceOptions(task));
      if(reply.invalidCitations?.length) {
        const warning=document.createElement("p"); warning.className="evidence-warning";
        warning.textContent="部分引用编号未通过来源校验，请展开原文核对。"; thinking.append(warning);
      }
      reply.content = answer.slice(0, 20000);
      const now = Date.now();
      if (forceSave || now - lastSavedAt >= 1500) {
        saveChatMessages(task.task_id, messages);
        lastSavedAt = now;
      }
      if (follow) scrollChatToBottom();
    };

    try {
      // 密钥留在后端；问答请求只携带问题和上下文。
      await fetchEvents(
        `/tasks/${task.task_id}/chat/stream`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question, history, retrieval:document.getElementById("retrievalEnabled")?.checked!==false }),
        },
        (event, data) => {
          if(chatEpoch!==accountStateEpoch) return true;
          if(event==="sources") reply.sources=window.VideoEvidence?.normalize(data.sources,task.task_id) || [];
          if (event === "delta") {
            answer += data.text;
            if (renderTimer === null) renderTimer = window.setTimeout(() => render(false), 100);
          }
          if (event === "done") {
            reply.complete = Boolean(answer.trim());
            reply.invalidCitations=data.diagnostics?.invalid_citation_ids || [];
          }
          return event === "done";
        },
        controller,
        130000,
      );
      if (renderTimer !== null) window.clearTimeout(renderTimer);
      render(true);
    } catch (error) {
      if (!thinking.isConnected) return;
      const follow = els.chatMessages.scrollHeight - els.chatMessages.clientHeight - els.chatMessages.scrollTop < 56;
      thinking.classList.remove("is-thinking");
      const message = error.name === "AbortError" ? "连接超时，请稍后重试。" : error.message;
      failureMessage = `提问失败：${message}`;
      thinking.innerHTML = renderMarkdown(answer ? `${answer}\n\n生成中断：${message}` : `提问失败：${message}`);
      thinking.parentElement.classList.add("is-error");
      if (follow) scrollChatToBottom();
    } finally {
      window.clearTimeout(renderTimer);
      if(chatEpoch!==accountStateEpoch) return;
      reply.content = (answer || failureMessage).slice(0, 20000);
      saveChatMessages(task.task_id, messages);
      if (!thinking.parentElement.classList.contains("is-error") && answer) render();
      if (state.chatController === controller) {
        state.chatController = null;
        setChatBusy(false);
        els.chatInput.focus();
      }
    }
  }

  /** 平滑滚动到模型设置区。 */
  function scrollToSettings() {
    if (location.hash !== "#settings") location.hash = "settings";
    else document.getElementById("settings").scrollIntoView({ block: "start" });
  }

  /** 从历史任务中取最近一个成功任务，作为默认对话上下文。 */
  async function pickRecentSucceededTask() {
    try {
      const tasks = await fetchJson("/tasks?limit=1&status=succeeded&view=summary", {}, 10000);
      return tasks.length ? await fetchJson(`/tasks/${tasks[0].task_id}`) : null;
    } catch (error) {
      return null;
    }
  }

  /**
   * 快捷 Prompt 入口：由页面上的 chip 按钮（onclick）调用。
   * @param {string} promptText 预设问题文本
   */
  window.sendPrompt = function sendPrompt(promptText) {
    sendChat(promptText);
  };

  /* ======================================================================
   * 9. 模型设置（用户自备 LLM / API Key）
   * ==================================================================== */

  const MODEL_CONFIG_KEY = "videoinsight_llm_config";
  const PROVIDER_DEFAULTS = {
    deepseek: { baseUrl: "https://api.deepseek.com/v1", model: "deepseek-flash", protocol: "chat_completions" },
    openai: { baseUrl: "https://api.openai.com/v1", model: "gpt-4o-mini", protocol: "chat_completions" },
    groq: { baseUrl: "https://api.groq.com/openai/v1", model: "openai/gpt-oss-20b", protocol: "chat_completions" },
    custom: { baseUrl: "", model: "", protocol: "chat_completions" },
  };

  let legacyModelConfig = null;
  let modelFormDirty = false;
  let modelFormVersion = 0;
  let modelListEpoch = 0;
  let modelOperationEpoch = 0;
  let modelTestEpoch = 0;
  let modelListLoading = false;
  let modelSaving = false;
  let modelTesting = false;
  let alternateModelSource = null;
  let discoveredModels = [];

  /** 旧版浏览器配置仅用于用户主动迁移。 */
  function modelConfigKey() {
    return state.accountId ? `${MODEL_CONFIG_KEY}:${state.accountId}` : MODEL_CONFIG_KEY;
  }

  /** 已保存配置以服务端返回的元数据为准，不在浏览器保存密钥。 */
  function loadModelConfig() {
    return identityResolved ? serverModelConfig : null;
  }

  function loadLegacyModelConfig() {
    if (!identityResolved) return null;
    try {
      const raw = localStorage.getItem(modelConfigKey());
      if (!raw) {
        return null;
      }
      const parsed = JSON.parse(raw);
      return parsed && parsed.apiKey ? parsed : null;
    } catch (error) {
      return null;
    }
  }

  /** 只读取当前身份的旧配置；共用旧 Key 无法确定归属。 */
  function applyAccountIdentity(account) {
    const accountId = account?.account_id ?? null;
    if (identityResolved && state.accountId !== accountId) clearStaleAccountState();
    state.accountId = accountId;
    state.uploadOwner = account?.username ?? null; // Keep existing resumable upload records accessible.

    identityResolved = true;

    let hadLegacy = false;
    if (state.accountId) {
      // 登录账号：旧的共用配置无法确认归属，直接清除并提示重新配置。
      try {
        hadLegacy = localStorage.getItem(MODEL_CONFIG_KEY) !== null;
        if (hadLegacy) localStorage.removeItem(MODEL_CONFIG_KEY);
      } catch (error) { /* 存储不可用 */ }
    }
    legacyConfigCleared = hadLegacy;

    legacyModelConfig = loadLegacyModelConfig();
    fillModelForm(null);
    resetModelList();
    renderModelState();
    updateAgentContext();
    setIdentityControls(true);
    if (hadLegacy) {
      setModelMessage("已切换到账号登录：旧版共用模型配置已清除，请为本账号重新配置 API Key。", "error");
    }
  }

  function setIdentityControls(ready) {
    platformCookies?.setEnabled(ready);
    syncModelControls(ready);
    els.linkSubmit.disabled = !ready;
    setUploadBusy(Boolean(uploadClient?.running));
    setChatBusy(Boolean(state.chatController));
  }

  function clearStaleAccountState() {
    accountStateEpoch++;
    identityResolved = false;
    studyView?.showTask(null);
    studyView?.clearSearch();
    batchView?.reset();
    els.taskCookieNotice.hidden = true;
    inlineComments?.dispose();
    inlineComments = null;
    stopPolling();
    state.chatController?.abort();
    state.chatController = null;
    uploadClient?.pause();
    uploadClient = null;
    state.pendingCookieRetry = null;
    serverModelConfig = null;
    legacyModelConfig = null;
    alternateModelSource = null;
    renderModelDependency();
    modelOperationEpoch++;
    modelTestEpoch++;
    modelSaving = false;
    modelTesting = false;
    resetModelList();
    asrSettingsView?.reset();
    const asrSelect = document.getElementById("asrProvider");
    if (asrSelect) {
      asrSelect.replaceChildren();
      updateAsrSelection(asrSelect);
    }
    fillModelForm(null);
    renderModelState();
    updateAgentContext();
    setModelMessage("");
    setIdentityControls(false);
  }

  /** 把表单内容填入 UI。 */
  function fillModelForm(config) {
    config = config || serverModelConfig;
    const provider = (config && config.provider) || "deepseek";
    const defaults = PROVIDER_DEFAULTS[provider] || PROVIDER_DEFAULTS.custom;
    els.llmProvider.value = provider;
    els.llmProvider.dataset.previous = provider;
    els.llmBaseUrl.value = (config && (config.baseUrl || config.base_url)) || defaults.baseUrl;
    els.llmProtocol.value = (config && config.protocol) || defaults.protocol;
    els.llmModel.value = (config && config.model) || defaults.model;
    els.llmApiKey.value = "";
    modelFormDirty = false;
    modelFormVersion++;
    renderModelCredentialHint();
  }

  function modelDraft() {
    return { provider: els.llmProvider.value, baseUrl: els.llmBaseUrl.value.trim(),
      protocol: els.llmProtocol.value, model: els.llmModel.value.trim(), apiKey: els.llmApiKey.value.trim() };
  }

  function modelEndpointSignature(config) {
    return JSON.stringify([config.provider, String(config.baseUrl || config.base_url || "").trim().replace(/\/+$/, ""), config.protocol || "chat_completions"]);
  }

  function canReuseModelCredential(config) {
    if (!serverModelConfig) return false;
    const base = value => String(value || "").trim().replace(/\/+$/, "");
    return config.provider === serverModelConfig.provider && base(config.baseUrl) === base(serverModelConfig.baseUrl);
  }

  function syncModelControls(ready = identityResolved) {
    const disabled = !ready || modelSaving;
    for (const control of [els.llmProvider, els.llmBaseUrl, els.llmProtocol, els.llmModel, els.llmApiKey,
      els.saveModelConfig, els.clearModelConfig, els.migrateModelConfig]) control.disabled = disabled;
    const switchSource = $("#switchModelSource");
    if (switchSource) {
      switchSource.hidden = !ready || !alternateModelSource;
      switchSource.disabled = disabled;
      switchSource.textContent = alternateModelSource === "server" ? "使用服务器默认模型" : "使用已保存的账号模型";
    }
    els.testModelConfig.disabled = disabled || modelTesting;
    els.refreshModelList.disabled = disabled || modelListLoading;
    els.llmModelSelect.disabled = disabled || !discoveredModels.length;
    els.refreshModelList.textContent = modelListLoading ? "拉取中…" : "拉取模型列表";
    els.testModelConfig.textContent = modelTesting ? "测试中…" : "测试连接";
    els.saveModelConfig.textContent = modelSaving ? "保存中…" : "保存配置";
  }

  function renderModelCredentialHint() {
    const reusable = canReuseModelCredential(modelDraft());
    els.llmApiKey.placeholder = reusable
      ? (serverModelConfig.credential_saved ? "已保存，留空保留原密钥" : "留空使用服务器默认密钥")
      : "填写当前接口的 API Key";
    els.migrateModelConfig.hidden = !legacyModelConfig;
    const scope = state.accountId ? "登录同一账号后，可在其他设备加载。" : "当前按浏览器身份保存；启用账号登录后，同一账号才能多端同步。";
    const source = serverModelConfig?.source === "account" ? "已使用你保存的模型配置。" : serverModelConfig ? "当前使用服务器默认模型。" : "尚未保存模型配置。";
    els.modelStorageStatus.textContent = source + scope + (legacyModelConfig ? "检测到此身份的旧版配置，可主动迁移。" : "");
  }

  function resetModelList(message = "填写 Key 或使用已保存配置后，可拉取接口模型列表。") {
    modelListEpoch++;
    modelListLoading = false;
    discoveredModels = [];
    renderModelList();
    els.modelListStatus.textContent = message;
    syncModelControls();
  }

  function renderModelList() {
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = discoveredModels.length ? "选择接口提供的模型" : "暂无模型列表，可手动填写下方 ID";
    const options = discoveredModels.map(model => {
      const option = document.createElement("option");
      option.value = model.id;
      option.textContent = model.name && model.name !== model.id ? `${model.id} · ${model.name}` : model.id;
      return option;
    });
    els.llmModelSelect.replaceChildren(placeholder, ...options);
    els.llmModelSelect.value = discoveredModels.some(model => model.id === els.llmModel.value.trim()) ? els.llmModel.value.trim() : "";
  }

  function markModelDraftChanged(endpointChanged = false) {
    modelFormDirty = true;
    modelFormVersion++;
    modelTestEpoch++;
    modelTesting = false;
    if (endpointChanged) {
      els.llmApiKey.value = "";
      resetModelList("接口已变更。请确认地址并填写新 Key，再拉取模型列表。");
    }
    renderModelCredentialHint();
    syncModelControls();
  }

  function applyModelMetadata(metadata) {
    serverModelConfig = metadata?.configured ? {
      configured: true, provider: metadata.provider, baseUrl: metadata.base_url,
      model: metadata.model, protocol: metadata.protocol || "chat_completions",
      credential_saved: metadata.credential_saved === true,
      source: metadata.source || "server", sync_scope: metadata.sync_scope || (state.accountId ? "account" : "browser"),
    } : null;
    alternateModelSource = metadata?.account_profile_saved
      ? (metadata.source !== "account" ? "account" : metadata.server_default_configured ? "server" : null)
      : null;
    syncModelControls();
    renderModelDependency();
    renderModelState();
    renderModelCredentialHint();
    updateAgentContext();
  }

  /** provider 切换时：仅在输入为空或仍为旧默认值时才替换为新的默认 base_url / model。 */
  function applyProviderDefaults(provider, previous) {
    const prevDefaults = PROVIDER_DEFAULTS[previous] || PROVIDER_DEFAULTS.custom;
    const defaults = PROVIDER_DEFAULTS[provider] || PROVIDER_DEFAULTS.custom;
    if (!els.llmBaseUrl.value || (previous && els.llmBaseUrl.value === prevDefaults.baseUrl)) {
      els.llmBaseUrl.value = defaults.baseUrl;
    }
    if (!els.llmModel.value || (previous && els.llmModel.value === prevDefaults.model)) {
      els.llmModel.value = defaults.model;
    }
    if (!els.llmProtocol.value || (previous && els.llmProtocol.value === prevDefaults.protocol)) {
      els.llmProtocol.value = defaults.protocol;
    }
  }

  /** 更新右上角状态徽章与提示。 */
  function renderModelState() {
    const config = loadModelConfig();
    if (!config) {
      els.modelState.className = "badge badge-danger";
      els.modelState.textContent = "未配置（逐字稿可用）";
      els.modelState.title = "AI 总结、观点提取和对话需要 API Key；逐字稿不需要";
      return;
    }
    els.modelState.className = "badge badge-success";
    const providerLabel = {
      deepseek: "DeepSeek",
      openai: "OpenAI",
      groq: "Groq",
      custom: "自定义",
    }[config.provider] || config.provider;
    const sourceLabel = config.source === "server" ? "服务器默认" : config.sync_scope === "account" ? "账号已同步" : "此浏览器已保存";
    els.modelState.textContent = `${providerLabel} · ${config.model || "默认模型"} · ${sourceLabel}`;
    els.modelState.title = config.baseUrl || "";
  }

  /** Validate display names only for the official endpoint; gateways may use aliases. */
  function validateModelId(baseUrl, model) {
    try {
      const url = new URL(/^https?:\/\//i.test(baseUrl) ? baseUrl : `https://${baseUrl}`);
      if (url.hostname === "api.deepseek.com" && /\s/.test(model)) {
        setModelMessage("模型名称请填 deepseek-flash 或 deepseek-v4-flash，不能填 DeepSeek V4 Flash 这样的显示名称。", "error");
        els.llmModel.focus();
        return false;
      }
    } catch (error) {
      // URL validation remains the responsibility of the request layer.
    }
    return true;
  }

  function validateModelDraft(config, needsModel = true) {
    if (!config.baseUrl) {
      setModelMessage("请填写 API Base URL。", "error");
      return false;
    }
    if (!config.apiKey && !canReuseModelCredential(config)) {
      setModelMessage("请填写当前接口的 API Key。切换服务商或地址后，需要重新填写。", "error");
      return false;
    }
    return !needsModel || validateModelId(config.baseUrl, config.model);
  }

  function forgetLegacyModelConfig() {
    try { localStorage.removeItem(modelConfigKey()); } catch (error) { /* 服务端已保存；浏览器清理失败不影响新配置。 */ }
    legacyModelConfig = null;
  }

  /** 密钥只在用户保存时提交，响应仅包含元数据。 */
  async function persistModelConfig(config) {
    if (!identityResolved || modelSaving || !validateModelDraft(config)) return;
    const epoch = accountStateEpoch, operation = ++modelOperationEpoch, version = modelFormVersion;
    modelSaving = true;
    syncModelControls();
    setModelMessage("正在保存模型配置…");
    try {
      const data = await fetchJson("/llm/settings", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: config.provider, base_url: config.baseUrl,
          model: config.model, protocol: config.protocol, ...(config.apiKey ? { api_key: config.apiKey } : {}) }),
      });
      if (!identityResolved || epoch !== accountStateEpoch || operation !== modelOperationEpoch) return;
      forgetLegacyModelConfig();
      applyModelMetadata(data);
      if (version === modelFormVersion) fillModelForm(serverModelConfig);
      setModelMessage(data.sync_scope === "account" ? "已保存到当前账号。同一账号在其他设备登录后可加载，Key 不会回显。" : "已按此浏览器身份保存。需要登录同一账号才能多端同步。", "ok");
    } catch (error) {
      if (identityResolved && epoch === accountStateEpoch && operation === modelOperationEpoch) setModelMessage(`保存失败：${error.message}`, "error");
    } finally {
      if (epoch === accountStateEpoch && operation === modelOperationEpoch) {
        modelSaving = false;
        syncModelControls();
      }
    }
  }

  function saveModelConfig() {
    return persistModelConfig(modelDraft());
  }

  async function refreshModelList() {
    if (!identityResolved || modelListLoading || modelSaving) return;
    const config = modelDraft();
    if (!validateModelDraft(config, false)) return;
    const epoch = accountStateEpoch, request = ++modelListEpoch, signature = modelEndpointSignature(config);
    modelListLoading = true;
    syncModelControls();
    els.modelListStatus.textContent = "正在向当前接口拉取模型列表…";
    try {
      const data = await fetchJson("/llm/models", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider: config.provider, base_url: config.baseUrl, protocol: config.protocol,
          ...(config.apiKey ? { api_key: config.apiKey } : {}) }),
      }, 60000);
      if (!identityResolved || epoch !== accountStateEpoch || request !== modelListEpoch || signature !== modelEndpointSignature(modelDraft())) return;
      const ids = new Set();
      discoveredModels = (Array.isArray(data.models) ? data.models : []).filter(model => {
        if (!model || typeof model.id !== "string" || !model.id.trim() || ids.has(model.id)) return false;
        ids.add(model.id);
        return true;
      });
      renderModelList();
      els.modelListStatus.textContent = discoveredModels.length
        ? `已获取 ${discoveredModels.length} 个模型，请在列表中选择。${data.has_more ? "接口还有更多模型，可手动填写其他模型 ID。" : ""}`
        : "接口未返回可选模型。可在下方手动填写模型 ID。";
    } catch (error) {
      if (identityResolved && epoch === accountStateEpoch && request === modelListEpoch) {
        discoveredModels = [];
        renderModelList();
        els.modelListStatus.textContent = `拉取失败：${error.message}。可重试或手动填写模型 ID。`;
      }
    } finally {
      if (epoch === accountStateEpoch && request === modelListEpoch) {
        modelListLoading = false;
        syncModelControls();
      }
    }
  }

  /** 用一条极短请求验证「Base URL + 模型 + Key + 协议」是否真的可用。 */
  async function testModelConnection() {
    if (!identityResolved || modelTesting || modelSaving) return;
    const config = modelDraft();
    if (!validateModelDraft(config)) return;
    const { provider, baseUrl, protocol, model, apiKey } = config;
    const epoch = accountStateEpoch, request = ++modelTestEpoch, version = modelFormVersion;
    modelTesting = true;
    syncModelControls();
    setModelMessage("正在连接模型接口，请稍候…");
    try {
      const data = await fetchJson(
        "/llm/test",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            llm_provider: provider,
            llm_base_url: baseUrl,
            llm_protocol: protocol,
            llm_model: model,
            ...(apiKey ? { llm_api_key: apiKey } : {}),
          }),
        },
        60000,
      );
      if (!identityResolved || epoch !== accountStateEpoch || request !== modelTestEpoch || version !== modelFormVersion) return;
      if (data && data.ok) {
        setModelMessage(
          `连接成功：${data.protocol_label || data.protocol} · ${data.model || model} · ${data.latency_ms}ms` +
            (data.endpoint ? ` · ${data.endpoint}` : ""),
          "ok",
        );
      } else {
        setModelMessage(`连接失败：${(data && data.error) || "未知错误"}`, "error");
      }
    } catch (error) {
      if (identityResolved && epoch === accountStateEpoch && request === modelTestEpoch) setModelMessage(`连接失败：${error.message}`, "error");
    } finally {
      if (epoch === accountStateEpoch && request === modelTestEpoch) {
        modelTesting = false;
        syncModelControls();
      }
    }
  }

  /** 删除当前身份在数据库中保存的模型配置。 */
  async function clearModelConfig() {
    if (!identityResolved || modelSaving) return;
    const epoch = accountStateEpoch, operation = ++modelOperationEpoch;
    modelSaving = true;
    syncModelControls();
    setModelMessage("正在清除已保存的模型配置…");
    try {
      const data = await fetchJson("/llm/settings", { method: "DELETE" });
      if (!identityResolved || epoch !== accountStateEpoch || operation !== modelOperationEpoch) return;
      forgetLegacyModelConfig();
      applyModelMetadata(data);
      fillModelForm(serverModelConfig);
      resetModelList();
      setModelMessage(serverModelConfig ? "已移除你保存的模型配置，恢复使用服务器默认模型。" : "已移除你保存的模型配置。逐字稿提取仍可使用。", "ok");
    } catch (error) {
      if (identityResolved && epoch === accountStateEpoch && operation === modelOperationEpoch) setModelMessage(`清除失败：${error.message}`, "error");
    } finally {
      if (epoch === accountStateEpoch && operation === modelOperationEpoch) {
        modelSaving = false;
        syncModelControls();
      }
    }
  }

  async function switchModelSource() {
    const source = alternateModelSource;
    if (!identityResolved || modelSaving || modelTesting || !source) return;
    const epoch = accountStateEpoch, operation = ++modelOperationEpoch, version = modelFormVersion;
    modelSaving = true;
    syncModelControls();
    try {
      const data = await fetchJson("/llm/source", {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source }),
      });
      if (!identityResolved || epoch !== accountStateEpoch || operation !== modelOperationEpoch) return;
      applyModelMetadata(data);
      if (version === modelFormVersion) {
        fillModelForm(serverModelConfig);
        resetModelList();
      }
      setModelMessage(source === "server" ? "正在使用服务器默认模型。账号模型仍可切回。" : "正在使用已保存的账号模型。", "ok");
    } catch (error) {
      if (identityResolved && epoch === accountStateEpoch && operation === modelOperationEpoch) {
        setModelMessage(`切换失败：${error.message}`, "error");
      }
    } finally {
      if (epoch === accountStateEpoch && operation === modelOperationEpoch) {
        modelSaving = false;
        syncModelControls();
      }
    }
  }

  function setModelMessage(message, kind = "") {
    els.modelMessage.textContent = message;
    els.modelMessage.className = `cookie-message${kind ? ` is-${kind}` : ""}`;
  }

  function bindModelSettings() {
    els.llmProvider.addEventListener("change", () => {
      const next = els.llmProvider.value;
      applyProviderDefaults(next, els.llmProvider.dataset.previous);
      els.llmProvider.dataset.previous = next;
      markModelDraftChanged(true);
    });
    els.llmBaseUrl.addEventListener("input", () => markModelDraftChanged(true));
    els.llmProtocol.addEventListener("change", () => markModelDraftChanged(true));
    els.llmModel.addEventListener("input", () => { markModelDraftChanged(); renderModelList(); });
    els.llmApiKey.addEventListener("input", () => markModelDraftChanged());
    els.llmModelSelect.addEventListener("change", () => {
      if (!els.llmModelSelect.value) return;
      els.llmModel.value = els.llmModelSelect.value;
      markModelDraftChanged();
    });
    els.refreshModelList.addEventListener("click", refreshModelList);
    els.migrateModelConfig.addEventListener("click", () => legacyModelConfig ? persistModelConfig(legacyModelConfig) : undefined);
    els.saveModelConfig.addEventListener("click", saveModelConfig);
    els.testModelConfig.addEventListener("click", testModelConnection);
    els.clearModelConfig.addEventListener("click", clearModelConfig);
    $("#switchModelSource")?.addEventListener("click", switchModelSource);
    // 模型配置的加载延后到 refreshServiceState 拿到账号身份之后（applyAccountIdentity）。
    renderModelState();
  }

  /* ======================================================================
   * 9.5 主题切换（深色 / 浅色）
   * ==================================================================== */

  const THEME_KEY = "videoinsight_theme";

  /** 应用主题到 <html> 并同步按钮文案。 */
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const isDark = theme !== "light";
    const useEl = els.themeToggleIcon?.querySelector("use");
    if (useEl) {
      useEl.setAttribute("href", isDark ? "#icon-sun" : "#icon-moon");
    } else if (els.themeToggleIcon) {
      els.themeToggleIcon.textContent = isDark ? "☀" : "☾";
    }
    els.themeToggleText.textContent = isDark ? "浅色模式" : "深色模式";
  }

  /** 读取本地主题偏好，默认浅色阅读主题。 */
  function loadTheme() {
    try {
      return localStorage.getItem(THEME_KEY) || "light";
    } catch (error) {
      return "light";
    }
  }

  function bindThemeToggle() {
    applyTheme(loadTheme());
    els.themeToggle.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      applyTheme(next);
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch (error) {
        // 忽略存储失败
      }
    });
  }

  /* ======================================================================
   * 11. 访问令牌（仅在服务端启用鉴权时出现）
   * ==================================================================== */

  /**
   * 用已保存的令牌换取 HttpOnly Cookie。
   * 媒体由 `<video src>` / `<a href>` 原生发起，带不了 Authorization 头，
   * 只有 Cookie 能让它们通过鉴权。
   * @returns {Promise<boolean>} 令牌是否有效
   */
  async function ensureAuthSession() {
    const token = getAuthToken();
    if (!token) {
      return false;
    }
    try {
      return await syncAuthSession(token);
    } catch (error) {
      return false;
    }
  }

  function renderAuthState(valid) {
    const token = getAuthToken();
    if (!token) {
      els.authState.className = "badge badge-danger";
      els.authState.textContent = "未设置";
      return;
    }
    if (valid === false) {
      els.authState.className = "badge badge-danger";
      els.authState.textContent = "令牌无效";
      return;
    }
    els.authState.className = "badge badge-success";
    els.authState.textContent = "已验证";
  }

  function setAuthMessage(message, kind = "") {
    els.authMessage.textContent = message;
    els.authMessage.className = `cookie-message${kind ? ` is-${kind}` : ""}`;
  }

  async function saveAuthToken() {
    const token = els.authToken.value.trim();
    if (!token) {
      setAuthMessage("请填写访问令牌。", "error");
      return;
    }
    let ok = false;
    try {
      ok = await syncAuthSession(token);
    } catch (error) {
      setAuthMessage(`验证失败：${error.message}`, "error");
      return;
    }
    if (!ok) {
      setAuthMessage("访问令牌不正确。", "error");
      renderAuthState(false);
      return;
    }
    try {
      localStorage.setItem(AUTH_TOKEN_KEY, token);
    } catch (error) {
      setAuthMessage(`保存失败：${error.message}`, "error");
      return;
    }
    platformCookies?.setEnabled(false);
    platformCookies?.setEnabled(identityResolved);
    renderAuthState(true);
    setAuthMessage("令牌已验证，媒体预览与下载也已生效。", "ok");
    // 鉴权通过后把之前失败的请求补上
    await refreshCookieStatus();
    await loadHistory();
    queueView?.start();
  }

  async function clearAuthToken() {
    platformCookies?.setEnabled(false);
    try {
      localStorage.removeItem(AUTH_TOKEN_KEY);
    } catch (error) {
      // 忽略清除失败
    }
    els.authToken.value = "";
    try {
      await fetch("/auth/session", { method: "DELETE" });
    } catch (error) {
      // 清除 Cookie 失败不影响本地令牌移除
    }
    renderAuthState();
    setAuthMessage("已清除本地令牌。", "ok");
    platformCookies?.setEnabled(identityResolved);
    await refreshCookieStatus();
  }

  function bindAuthSettings() {
    els.saveAuthToken.addEventListener("click", saveAuthToken);
    els.clearAuthToken.addEventListener("click", clearAuthToken);
    els.authToken.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        saveAuthToken();
      }
    });
    els.authToken.value = getAuthToken();
  }

  /* ======================================================================
   * 12. 服务状态
   * ==================================================================== */

  let commentServiceConfigured = false;

  async function refreshCommentDependency() {
    const status = $("#commentDependency");
    if (!status) return;
    if (!commentServiceConfigured) {
      status.textContent = "未配置独立服务";
      return;
    }
    const epoch = accountStateEpoch;
    try {
      const result = await fetchJson("/comment-api/health", {}, 3500);
      if (epoch === accountStateEpoch) status.textContent = result?.status === "ok" ? "已连接" : "暂不可用";
    } catch (error) {
      if (epoch === accountStateEpoch) status.textContent = "暂不可用";
    }
  }

  function renderModelDependency(message) {
    const status = $("#modelDependency");
    const button = $("#modelDependencyTest");
    if (!status || !button) return;
    const model = serverModelConfig;
    status.textContent = message || (model ? `${model.model} · 待验证` : "未配置");
    button.disabled = !identityResolved || !model;
  }

  async function checkModelDependency() {
    const model = serverModelConfig;
    const button = $("#modelDependencyTest");
    if (!identityResolved || !model || button.disabled) return;
    const epoch = accountStateEpoch;
    renderModelDependency(`${model.model} · 检查中`);
    button.disabled = true;
    let message;
    try {
      const result = await fetchJson("/llm/test", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      }, 60000);
      message = result?.ok ? `${model.model} · 连接正常` : (result?.error || "连接失败");
    } catch (error) {
      message = `连接失败：${error.message}`;
    }
    if (epoch === accountStateEpoch && model === serverModelConfig) renderModelDependency(message);
  }

  /** 拉取 /health 并展示服务与默认模式。 */
  async function refreshServiceState() {
    try {
      const health = await fetchJson("/health", {}, 8000);
      if (typeof health?.login_required !== "boolean") throw new Error("Invalid health response");
      els.statusDot.classList.remove("is-offline");
      els.serviceState.textContent = `服务在线 · ${health.mock_mode ? "Mock" : "真实"} 模式`;
      commentServiceConfigured = health.comment_source === "mediacrawler-service";

      accountLoginEnabled = health.login_required;
      document.getElementById("accountLogout").hidden = !accountLoginEnabled;
      document.getElementById("accountSecurity").hidden = !accountLoginEnabled;
      if (accountLoginEnabled) {
        const account = await fetchJson("/auth/me");
        if (account?.authenticated !== true) {
          window.location.replace("/login");
          return;
        }
        if (typeof account.account_id !== "string" || !account.account_id) {
          els.serviceState.textContent = "无法确认当前账号，请刷新页面重试。";
          return;
        }
        applyAccountIdentity(account);
        document.getElementById("accountLogout").title = account.username || "退出登录";
      } else {
        applyAccountIdentity(null);
      }
      if (health.auth_required && !accountLoginEnabled) {
        els.authSection.hidden = false;
        const valid = await ensureAuthSession();
        renderAuthState(valid);
        if (!valid) {
          setAuthMessage("本服务已启用访问鉴权，请填写访问令牌后使用。", "error");
        }
      }
    } catch (error) {
      els.statusDot.classList.add("is-offline");
      els.serviceState.textContent = "服务未连接";
    }
  }

  /* ======================================================================
   * 12. 事件绑定与初始化
   * ==================================================================== */

  function bindTabs() {
    document.querySelectorAll(".tab-btn").forEach((button) => {
      button.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((item) => item.classList.remove("active"));
        button.classList.add("active");
        const target = document.getElementById(button.dataset.target);
        if (button.dataset.target === "rawOutput") els.rawOutput.textContent = JSON.stringify(state.currentTask || {}, null, 2);
        ["summaryOutput", "transcriptOutput", "commentsOutput", "rawOutput"].forEach((id) => {
          const panel = document.getElementById(id);
          if (panel) {
            panel.style.display = panel === target ? "block" : "none";
          }
        });
        inlineComments?.setActive(target === els.commentsOutput);
        syncTranscriptToolbar();
        syncResultActions();
      });
    });
  }

  function bindSidebarNav() {
    document.querySelectorAll(".sidebar-nav-item").forEach((item) => {
      item.addEventListener("click", (event) => {
        if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        if (item.getAttribute("href") === "#agent" && (document.body.dataset.view !== "detail" || document.body.dataset.panel)) {
          event.preventDefault();
          if (state.currentTaskId) {
            const id = state.currentTaskId;
            openHistoryTask(id, { chat: true }).then(() => {
              if (location.hash === "#agent" && state.currentTaskId === id) {
                document.getElementById("agent").scrollIntoView({ block: "start" });
              }
            });
          } else {
            if (document.body.dataset.panel) queueView?.showHome();
            queueView?.notify("请先打开一条视频任务。");
            document.getElementById("queueDashboard").scrollIntoView({ block: "start" });
            return;
          }
        }
        document.querySelectorAll(".sidebar-nav-item").forEach((nav) => nav.classList.remove("active"));
        item.classList.add("active");
      });
    });
  }

  function bindDropZone() {
    const setFile = (file) => {
      if (!file) {
        return;
      }
      try {
        const transfer = new DataTransfer();
        transfer.items.add(file);
        els.mediaFile.files = transfer.files;
      } catch (error) {
        // 部分浏览器不允许写入 input.files，此时仅提示文件名
      }
      els.fileName.textContent = file.name;
    };

    ["dragenter", "dragover"].forEach((name) => {
      els.dropZone.addEventListener(name, (event) => {
        event.preventDefault();
        els.dropZone.classList.add("dragover");
      });
    });
    ["dragleave", "dragend"].forEach((name) => {
      els.dropZone.addEventListener(name, () => els.dropZone.classList.remove("dragover"));
    });
    els.dropZone.addEventListener("drop", (event) => {
      event.preventDefault();
      els.dropZone.classList.remove("dragover");
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      setFile(file);
    });
    // 阻止拖放到页面其他位置时浏览器直接打开文件
    window.addEventListener("dragover", (event) => event.preventDefault());
    window.addEventListener("drop", (event) => event.preventDefault());

    els.mediaFile.addEventListener("change", () => {
      const file = els.mediaFile.files && els.mediaFile.files[0];
      els.fileName.textContent = file ? file.name : "点击选择或拖入文件";
    });
  }

  function bindImportMethods() {
    const methods = $("#workspaceImportMethods");
    const tabs = [...methods.querySelectorAll('[role="tab"]')];
    const panels = tabs.map(tab => document.getElementById(tab.getAttribute("aria-controls")));
    let selected = 0;

    function render() {
      tabs.forEach((tab, index) => {
        const active = index === selected;
        tab.setAttribute("aria-selected", String(active));
        tab.tabIndex = active ? 0 : -1;
        panels[index].hidden = !active;
        panels[index].setAttribute("role", "tabpanel");
        panels[index].setAttribute("aria-labelledby", tab.id);
      });
    }

    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => {
        selected = index;
        render();
      });
      tab.addEventListener("keydown", event => {
        if (event.key === "Home") selected = 0;
        else if (event.key === "End") selected = tabs.length - 1;
        else if (event.key === "ArrowLeft") selected = (index + tabs.length - 1) % tabs.length;
        else if (event.key === "ArrowRight") selected = (index + 1) % tabs.length;
        else return;
        event.preventDefault();
        render();
        tabs[selected].focus();
      });
    });

    // Keep both drafts mounted when switching, including the native file input.
    $("#workspace").addEventListener("dragenter", event => {
      if (event.dataTransfer?.types.includes("Files") && selected !== 1) {
        selected = 1;
        render();
      }
    });
    render();
  }

  function bindEvents() {
    bindTranscriptCues();
    bindImportMethods();
    els.uploadForm.addEventListener("submit", submitUpload);
    els.uploadPause.addEventListener("click", () => uploadClient?.pause());
    els.uploadCancel.addEventListener("click", async () => {
      if (!identityResolved) return;
      els.uploadCancel.disabled = true;
      try {
        await getUploadClient().cancel();
        els.uploadResumeHint.hidden = true;
        syncAnalysisModeUi();
        renderUploadResumeHint();
      } catch (error) {
        els.uploadProgress.hidden = false;
        els.uploadProgressText.textContent = `取消失败：${error.message}`;
      } finally { els.uploadCancel.disabled = false; }
    });
    els.linkForm.addEventListener("submit", submitLink);
    attachLinkParser();
    els.uploadMode.addEventListener("change", syncAnalysisModeUi);
    els.linkMode.addEventListener("change", syncAnalysisModeUi);
    syncAnalysisModeUi();
    bindTabs();
    bindResultActions();
    bindSidebarNav();
    bindDropZone();

    els.refreshHistory.addEventListener("click", loadHistory);

    platformCookies = window.PlatformCookies?.mount({
      panel: $("#cookies"),
      request: fetchJson,
      sidebarBadge: els.sidebarCookieStatus,
      onActive: platform => void retryPendingCookieTask(platform),
    });
    window.addEventListener("hashchange", () => {
      if (window.location.hash === "#cookies" && identityResolved) void refreshCookieStatus();
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && accountLoginEnabled && identityResolved) void refreshCookieStatus();
    });

    els.sendChatBtn.addEventListener("click", () => sendChat(els.chatInput.value));
    els.newChatBtn.addEventListener("click", () => {
      resetCurrentSession();
      queueView?.showHome();
      $("#workspaceLinkTab").click();
      window.scrollTo({top: 0});
      els.videoUrl.focus({preventScroll:true});
    });
    els.copyTranscriptBtn.addEventListener("click", copyTranscript);
    els.chatInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        sendChat(els.chatInput.value);
      }
    });
    els.promptChips.addEventListener("click", (event) => {
      const chip = event.target.closest(".chip-btn");
      if (chip && !chip.disabled && chip.dataset.prompt) {
        sendChat(chip.dataset.prompt);
      }
    });

    els.mediaDownloadMain.addEventListener("click", () => {
      if (els.mediaDownloadMain.dataset.onDemand === "1") {
        els.mediaHint.hidden = false;
        els.mediaHint.textContent = "正在下载源视频，短视频约需 5~60 秒，请稍候…";
      }
    });

    bindModelSettings();
    bindAuthSettings();
    document.getElementById("accountLogout").addEventListener("click", async () => {
      if (!identityResolved || !state.accountId) return;
      identityResolved = false;
      setIdentityControls(false);
      try {
        await fetchJson("/auth/logout", { method: "POST" });
      } catch (error) {
        if (error.status !== 409 && error.status !== 401) {
          identityResolved = true;
          setIdentityControls(true);
          void refreshCookieStatus();
          if (window.VideoDialog) window.VideoDialog.toast(`退出失败：${error.message}`, { tone: "error" });
        }
        return;
      }
      try { localStorage.removeItem(modelConfigKey()); } catch (error) { /* 浏览器禁止写入时仍清空当前页面 */ }
      try { localStorage.removeItem(AUTH_TOKEN_KEY); } catch (error) { /* 登录 Cookie 已在服务端撤销 */ }
      clearStaleAccountState();
      window.location.replace("/login");
    });
    window.addEventListener("pagehide", () => platformCookies?.setEnabled(false));
    window.addEventListener("pageshow", (event) => {
      if (!event.persisted) return;
      if (accountLoginEnabled) {
        clearStaleAccountState();
        window.location.reload();
      } else {
        platformCookies?.setEnabled(identityResolved);
        void refreshCookieStatus();
      }
    });
    bindThemeToggle();
  }

  /** 页面初始化。 */
  async function boot() {
    setIdentityControls(false);
    bindEvents();
    $("#modelDependencyTest")?.addEventListener("click", checkModelDependency);
    studyView = window.VideoStudy?.mount({
      document, request: fetchJson, copy: copyToClipboard,
      jump: (row) => jumpToStudySource({ ...row, fromStudy: true }),
      openComments() {
        document.getElementById("readerReadingTab")?.click();
        document.querySelector('.tab-btn[data-target="commentsOutput"]')?.click();
        els.commentsOutput.scrollIntoView({ block: "start" });
      },
    });
    projectsView = window.VideoProjects?.mount({
      document,
      fetchJson,
      renderMarkdown,
      openTask: openHistoryTask,
      getAllTasks: () => queueView?.getTasks?.() || [],
      onProjectChanged(stay = false) {
        void queueView?.refresh(true);
        if (!stay) queueView?.showHome();
      },
      streamSse(url, payload, signal, onEvent) {
        const controller = new AbortController();
        const forwardAbort = () => controller.abort();
        if (signal?.aborted) controller.abort();
        else signal?.addEventListener("abort", forwardAbort, { once: true });
        return fetchEvents(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }, (event, data) => {
          onEvent(event, data);
          return event === "done" || event === "error";
        }, controller, 180000).finally(() => {
          signal?.removeEventListener("abort", forwardAbort);
        });
      },
    });
    shareCardView = window.VideoShareCard?.mount({
      document,
      getTask: () => state.currentTask,
      getPlatformName(task) {
        const url = task?.request?.url || "";
        if (url.startsWith("upload://")) return "本地上传";
        if (/bilibili|b23\.tv/i.test(url)) return "B 站";
        if (/douyin/i.test(url)) return "抖音";
        if (/kuaishou|gifshow/i.test(url)) return "快手";
        if (/xiaohongshu|xhslink/i.test(url)) return "小红书";
        return "在线视频";
      },
      getModeName: (mode) => MODE_TEXT[mode] || "AI 总结",
    });
    window.VideoMcpGuideInstance = window.VideoMcpGuide?.mount({ fetchJson });
    if ((location?.hash || "").split("?")[0] === "#mcp") {
      window.VideoMcpGuideInstance?.onActivate();
    }
    $("#shareCardBtn")?.addEventListener("click", () => shareCardView?.open());
    $("#taskPauseBtn")?.addEventListener("click", async () => {
      if (!state.currentTaskId) return;
      try {
        const updated = await fetchJson(`/tasks/${encodeURIComponent(state.currentTaskId)}/pause`, { method: "POST" });
        stopPolling();
        renderTask(updated);
        queueView?.onTask(updated);
        void queueView?.refresh(true);
      } catch (error) {
        setTaskStatus("failed", error.message);
      }
    });
    $("#taskResumeBtn")?.addEventListener("click", async () => {
      if (!state.currentTaskId) return;
      try {
        await fetchJson(`/tasks/${encodeURIComponent(state.currentTaskId)}/resume`, { method: "POST" });
        const fresh = await fetchJson(`/tasks/${encodeURIComponent(state.currentTaskId)}`);
        renderTask(fresh);
        queueView?.onTask(fresh);
        watchTask(fresh.task_id);
        void queueView?.refresh(true);
      } catch (error) {
        queueView?.notify(error.message, true);
      }
    });
    $("#taskDeleteRunningBtn")?.addEventListener("click", async () => {
      if (!state.currentTaskId) return;
      const ok = window.VideoDialog
        ? await window.VideoDialog.confirm({
          title: "终止并删除当前任务？",
          message: "任务执行会立即中止，并清理相关临时文件与记录。",
          confirmText: "终止并删除",
          danger: true,
        })
        : true;
      if (!ok) return;
      const targetId = state.currentTaskId;
      try {
        await fetchJson(`/tasks/${encodeURIComponent(targetId)}`, { method: "DELETE" });
        forgetDeletedTask(targetId);
        queueView?.showHome();
        queueView?.notify("任务已删除。");
        void queueView?.refresh(true);
      } catch (error) {
        queueView?.notify(error.message, true);
      }
    });
    queueView = window.VideoQueue.create({
      fetchJson,
      openTask: openHistoryTask,
      onNavigate() {
        projectsView?.hideWorkspace();
      },
      stopWatching() {
        stopPolling();
        inlineComments?.setActive(false);
      },
      title: taskDisplayTitle,
      isCookieFailure,
      usedAt: taskUsedAt,
      onTasks: renderHistory,
      onDeleted: forgetDeletedTask,
      onRefreshError: (error) => {
        els.historyMessage.textContent = `状态更新暂时中断，正在重试：${error.message}`;
      },
      retry: (task, useCurrentAsr = false) => isRegeneration(task) ? regenerateCurrentTask(task) : startLinkAnalysis({
        url: task.request.url,
        mode: task.request.mode,
        useMock: task.request.use_mock,
        label: task.request.label,
        ...(useCurrentAsr ? { useCurrentAsr } : retryAsrChoice(task)),
      }),
    });
    queueView.prepare();
    batchView = window.BilibiliBatch?.mount({
      document, request: fetchJson, submit: submitLinkTask, options: batchAnalysisOptions,
      canSubmit: () => identityResolved,
      onSubmitted(count) {
        queueView.notify("已将 " + count + " 项加入处理队列。");
        void queueView.refresh(true);
      },
    });
    updateAgentContext();
    await refreshServiceState();
    if (!identityResolved) return;
    renderUploadResumeHint();
    queueView.start();
    void projectsView?.refresh();
    const cookieStatus = refreshCookieStatus();
    const commentDependency = refreshCommentDependency();
    try {
      const configEpoch = accountStateEpoch;
      const configModelOperation = modelOperationEpoch;
      const config = await fetchJson("/config");
      if (!identityResolved || configEpoch !== accountStateEpoch) return;
      platformCookies?.setHttpsUrl(config.platform_cookie_https_url);
      renderAsrProviders(config.asr);
      asrSettingsView?.load(config.asr, config.asr?.default);
      if (configModelOperation === modelOperationEpoch) applyModelMetadata(config.llm);
      if (configModelOperation === modelOperationEpoch && !modelFormDirty) {
        fillModelForm(serverModelConfig || legacyModelConfig);
        if (!legacyConfigCleared && !legacyModelConfig) {
          setModelMessage(serverModelConfig
            ? (serverModelConfig.source === "account" ? "已加载账号保存的模型配置。可先测试连接。" : "已配置服务器默认模型。可先测试连接，也可填写自己的 Key。")
            : "填写模型接口和 Key 后，可先拉取模型列表，再保存配置。", serverModelConfig ? "ok" : "");
        } else if (legacyModelConfig) {
          setModelMessage("检测到当前身份的旧版浏览器配置。点击「迁移旧配置」后，将加密保存到服务器。Key 不会回填到页面。");
        }
      }
    } catch (error) { /* Service state already reports connection errors. */ }
    await Promise.all([cookieStatus, commentDependency]);
  }

  boot();
})();
