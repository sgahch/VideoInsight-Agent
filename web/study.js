(function (root) {
  "use strict";

  function mindMapTree(markdown) {
    const nodes = [];
    const headings = [{ level: 0, children: nodes }];
    const bullets = [];
    let fence = "";
    for (const line of String(markdown || "").split(/\r?\n/)) {
      const fenceMatch = line.trimStart().match(/^(\x60{3,}|~{3,})/);
      if (fenceMatch) {
        if (!fence) fence = fenceMatch[0][0];
        else if (fence === fenceMatch[0][0]) fence = "";
        continue;
      }
      if (fence) continue;
      const heading = line.match(/^\s{0,3}(#{1,6})\s+(.+)/);
      if (heading) {
        while (headings.at(-1).level >= heading[1].length) headings.pop();
        const node = { text: heading[2].trim(), children: [] };
        headings.at(-1).children.push(node);
        headings.push({ level: heading[1].length, children: node.children });
        bullets.length = 0;
        continue;
      }
      const bullet = line.match(/^([ \t]*)(?:[-*+]|\d+\.)\s+(.+)/);
      if (bullet) {
        const indent = bullet[1].replace(/\t/g, "    ").length;
        while (bullets.length && bullets.at(-1).indent >= indent) bullets.pop();
        const node = { text: bullet[2].trim(), children: [] };
        (bullets.at(-1)?.children || headings.at(-1).children).push(node);
        bullets.push({ indent, children: node.children });
      }
    }
    return nodes;
  }

  function frameSeconds(timestamp) {
    const parts = timestamp.trim().split(":");
    if (parts.length > 3 || !parts.every((part, index) => (
      (index === parts.length - 1 ? /^\d+(?:\.\d{1,3})?$/ : /^\d+$/).test(part)
    ))) return null;
    if (parts.slice(1).some((part) => Number(part) >= 60)) return null;
    return parts.reduce((total, part) => total * 60 + Number(part), 0);
  }

  function bilibiliSource(value) {
    let source;
    try { source = new URL(value); } catch (error) { return null; }
    if (!["https:", "http:"].includes(source.protocol) || source.username || source.password || source.port
        || !["www.bilibili.com", "bilibili.com", "m.bilibili.com"].includes(source.hostname)
        || !/^\/video\/(?:BV[A-Za-z0-9]{10}|av[0-9]{1,20})\/?$/.test(source.pathname)) return null;
    const url = new URL("https://www.bilibili.com" + source.pathname.replace(/\/?$/, "/"));
    const part = source.searchParams.get("p");
    if (part && /^[1-9][0-9]{0,4}$/.test(part)) url.searchParams.set("p", part);
    return url;
  }

  function bilibiliTimeLink(value, start) {
    const url = bilibiliSource(value);
    if (!url || !Number.isFinite(start) || start < 0) return null;
    url.searchParams.set("t", Math.floor(start));
    return url.href;
  }

  function bilibiliCommentLink(value, id) {
    const url = bilibiliSource(value);
    if (!url || typeof id !== "string" || !/^[1-9][0-9]{0,23}$/.test(id)) return null;
    url.hash = "reply" + id;
    return url.href;
  }

  function commentCenterLink(jobId, commentId, taskId) {
    if (!/^[a-f0-9]{32}$/.test(jobId) || typeof commentId !== "string"
        || !commentId.trim() || commentId.length > 200) return null;
    const params = new URLSearchParams({ job: jobId, comment: commentId });
    if (taskId) params.set("task_id", taskId);
    return "/comments?" + params;
  }

  function douyinVideoPage(value) {
    try {
      const url = new URL(value);
      if (url.protocol === "https:" && !url.username && !url.password && !url.port
          && ["douyin.com", "www.douyin.com", "v.douyin.com"].includes(url.hostname)) return url.href;
    } catch (error) {
      return null;
    }
    return null;
  }

  let markmapLoad;
  function loadMarkmap(document) {
    const registry = document.defaultView.customElements;
    if (registry.get("markmap-view")) return Promise.resolve();
    if (!markmapLoad) {
      markmapLoad = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = "/static/vendor/markmap-1.1.2.js";
        script.onload = () => registry.get("markmap-view") ? resolve() : reject(new Error("思维导图加载失败。"));
        script.onerror = () => reject(new Error("思维导图加载失败。"));
        document.head.append(script);
      }).catch((error) => {
        markmapLoad = null;
        throw error;
      });
    }
    return markmapLoad;
  }

  function mapMarkdown(title, nodes) {
    const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;" };
    const escaped = (text) => text.replace(/[\\&<>"'`*_{}\[\]()#+.!|~\-]/g,
      (character) => entities[character] || "\\" + character);
    const lines = ["# " + escaped(title)];
    const addNodes = (items, indent) => {
      for (const node of items) {
        lines.push(indent + "- " + escaped(node.text));
        addNodes(node.children, indent + "  ");
      }
    };
    addNodes(nodes, "");
    return lines.join("\n");
  }

  function mount({ document, request, jump, openComments }) {
    const panel = document.getElementById("taskStudy");
    const deck = document.getElementById("studySection");
    const status = document.getElementById("studyStatus");
    const exportLink = document.getElementById("studyObsidian");
    const tabs = Array.from(panel.querySelectorAll("[data-study-view]"));
    let scope = null;
    let active = "chapters";

    function element(tag, text, className) {
      const item = document.createElement(tag);
      if (text) item.textContent = text;
      if (className) item.className = className;
      return item;
    }

    function action(text, onClick, disabled = false) {
      const button = element("button", text, "mini-btn");
      button.type = "button";
      button.disabled = disabled;
      button.addEventListener("click", onClick);
      return button;
    }

    function stamp(seconds) {
      const millis = Math.round(seconds * 1000);
      const h = Math.floor(millis / 3600000);
      const m = Math.floor(millis / 60000) % 60;
      const s = String(Math.floor(millis / 1000) % 60).padStart(2, "0");
      const fraction = millis % 1000;
      return (h ? h + ":" + String(m).padStart(2, "0") : String(m)) + ":" + s
        + (fraction ? "." + String(fraction).padStart(3, "0") : "");
    }

    function externalLink(text, url, className = "download-link") {
      const link = element("a", text, className);
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      return link;
    }

    function timelineLink(row) {
      if (!Number.isFinite(row.start)) {
        return action("片段 " + row.id, () => jump({ ...row, play: false }));
      }
      const media = scope.task.result.media;
      const url = media?.source_kind === "bilibili_subtitle" && bilibiliTimeLink(media.source_url, row.start);
      if (url) {
        const link = externalLink(stamp(row.start), url, "study-stamp");
        link.setAttribute("aria-label", "在 B 站从 " + stamp(row.start) + " 播放");
        link.title = "在 B 站播放此时间点";
        link.addEventListener("click", () => jump({ ...row, play: false }));
        return link;
      }
      const button = action(stamp(row.start), () => jump({ ...row, play: true }));
      button.classList.add("study-stamp");
      return button;
    }

    function api(current, path, body) {
      const options = { signal: current.controller.signal };
      if (body !== undefined) Object.assign(options, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      return request(current.url + path, options, body === undefined ? 20000 : 130000);
    }

    async function run(key, message, load, apply) {
      const current = scope;
      if (!current || current.busy.has(key)) return;
      current.busy.add(key);
      status.textContent = message;
      render();
      try {
        const value = await load(current);
        if (scope === current) {
          apply(current, value);
          status.textContent = value?.warning || "";
        }
      } catch (error) {
        if (scope === current) status.textContent = error.message;
      } finally {
        current.busy.delete(key);
        if (scope === current) render();
      }
    }

    function loadSummary() {
      if (scope && !scope.data) {
        return run("load", "正在读取学习资料…", (current) => api(current, ""),
          (current, data) => {
            current.data = data;
            current.language = data.target_language || current.language;
          });
      }
    }

    function generate(key, message, path, body) {
      return run(key, message, (current) => api(current, path, body),
        (current, response) => Object.assign(current.data, response));
    }

    function renderChapters(current) {
      if (!current.data.can_chapter) {
        deck.append(element("p", "这份任务没有可用的原文。"));
        return;
      }
      if (!current.data.has_timeline) {
        deck.append(element("p", "这份任务的章节可以定位到原文片段。", "study-note"));
      }
      if (!current.data.chapters.length) {
        const label = current.data.has_timeline ? "生成时间章节" : "生成原文章节";
        deck.append(action(label, () => generate("chapters", "正在整理章节…", "/chapters", {}),
          current.busy.has("chapters")));
        return;
      }
      const list = element("ol", null, "study-list study-chapters");
      for (const chapter of current.data.chapters) {
        const row = element("li");
        const copy = element("div");
        const title = action(chapter.title, () => jump({ ...chapter, play: false }));
        title.className = "study-chapter-title";
        copy.append(title);
        if (chapter.summary) copy.append(element("p", chapter.summary));
        row.append(timelineLink(chapter), copy);
        list.append(row);
      }
      deck.append(list);
    }

    function openFrameVideo(current, start) {
      if (!current.frameVideo) {
        const video = element("video", null, "study-frame-video");
        video.src = current.data.video_url;
        video.controls = true;
        video.preload = "metadata";
        video.addEventListener("error", () => {
          if (scope === current && active === "frames") status.textContent = "视频预览加载失败。也可以直接输入时间截帧。";
        });
        current.frameVideo = video;
        render();
      }
      if (Number.isFinite(start)) {
        const video = current.frameVideo;
        if (video.readyState >= 1) video.currentTime = start;
        else video.addEventListener("loadedmetadata", () => { video.currentTime = start; }, { once: true });
        video.scrollIntoView({ block: "nearest" });
      }
    }

    function renderFrames(current) {
      const { can_capture: canCapture, frames } = current.data;
      if (canCapture) {
        if (Number.isFinite(current.data.duration) && current.data.duration > 0) {
          deck.append(element("p", "视频时长 " + stamp(current.data.duration), "study-note"));
        }
        if (current.frameVideo) deck.append(current.frameVideo);
        else deck.append(action("预览视频", () => openFrameVideo(current)));
        const form = element("form", null, "study-controls");
        const label = element("label", "截图时间");
        const input = element("input", null, "form-input");
        input.type = "text";
        input.placeholder = "例如 01:23.5";
        input.value = current.captureTime;
        input.required = true;
        input.addEventListener("input", () => { current.captureTime = input.value; });
        label.append(input);
        const submit = element("button", "附上截图", "mini-btn");
        submit.type = "submit";
        submit.disabled = current.busy.has("frame");
        form.append(label, submit);
        if (current.frameVideo) {
          form.append(action("截取当前画面", () => {
            const video = current.frameVideo;
            if (video.readyState < 1) {
              status.textContent = "视频还在加载。";
              return;
            }
            current.captureTime = stamp(video.currentTime);
            void generate("frame", "正在截取视频画面…", "/frames", { seconds: video.currentTime });
          }, current.busy.has("frame")));
        }
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          const seconds = frameSeconds(input.value);
          if (seconds === null) {
            status.textContent = "请输入有效的时间，格式如 01:23.5。";
            return;
          }
          void generate("frame", "正在截取视频画面…", "/frames", { seconds });
        });
        deck.append(form);
      } else {
        deck.append(element("p", "这份任务没有可截帧的视频来源。"));
      }
      const gallery = element("div", null, "study-frames");
      for (const row of frames) {
        const figure = element("figure");
        const image = element("img");
        image.src = row.url;
        image.alt = stamp(row.start) + " 的视频截图";
        image.loading = "lazy";
        const caption = element("figcaption", row.text);
        caption.prepend(action(stamp(row.start), () => openFrameVideo(current, row.start), !canCapture));
        figure.append(image, caption);
        gallery.append(figure);
      }
      if (frames.length) deck.append(gallery);
    }

    function renderMap(current) {
      const nodes = mindMapTree(current.task.result.output);
      if (!nodes.length || current.task.request?.mode === "transcript") {
        deck.append(element("p", "生成含标题或列表的总结后即可展开导图。"));
        return;
      }
      const title = current.task.result.title || current.task.result.media?.title || "视频内容";
      const map = element("markmap-view", null, "study-markmap");
      map.setAttribute("toolbar", "");
      map.setAttribute("theme", "cards");
      const source = element("script", mapMarkdown(title.replace(/\s+/g, " "), nodes));
      source.type = "text/markdown";
      map.append(source);
      const loading = element("p", "正在加载思维导图…", "study-note");
      deck.append(loading, map);
      loadMarkmap(document).then(() => loading.remove(), () => {
        if (!map.isConnected) return;
        map.remove();
        loading.replaceWith(action("思维导图加载失败，点击重试", render));
      });
    }

    function loadTranslation(page = 1, submit = false) {
      if (!scope?.data?.has_text) return;
      const language = scope.language;
      return run("translation", submit ? "正在翻译该页…" : "正在读取字幕…", async (current) => {
        if (!submit) return api(current, "/translation?" + new URLSearchParams({ language, page }));
        current.stopTranslation = false;
        let previous = current.translation?.remaining ?? Infinity;
        while (true) {
          const batch = await api(current, "/translation", { language, page });
          if (scope !== current || current.stopTranslation || !batch.remaining || batch.warning || batch.remaining >= previous) {
            return batch;
          }
          current.translation = batch;
          previous = batch.remaining;
          status.textContent = "已译 " + (batch.rows.length - batch.remaining) + " / " + batch.rows.length + " 段…";
          render();
        }
      },
      (current, data) => { current.translation = data; });
    }

    function renderTranslation(current) {
      if (!current.data.has_text) {
        deck.append(element("p", "这份任务没有可翻译的原文。"));
        return;
      }
      const controls = element("div", null, "study-controls");
      const language = element("select", null, "form-select");
      language.setAttribute("aria-label", "翻译目标语言");
      for (const [value, name] of [["en", "英语"], ["zh", "简体中文"]]) {
        const option = element("option", name);
        option.value = value;
        language.append(option);
      }
      language.value = current.language;
      const busy = current.busy.has("translation");
      language.disabled = busy;
      language.addEventListener("change", () => {
        current.language = language.value;
        current.translation = null;
        void loadTranslation();
      });
      controls.append(language);
      const batch = current.translation;
      if (!batch) {
        if (!busy) controls.append(action("读取原文", () => loadTranslation()));
        deck.append(controls);
        return;
      }
      if (batch.remaining) {
        const label = batch.remaining === batch.rows.length ? "翻译本页" : "继续翻译（" + batch.remaining + " 段）";
        controls.append(action(label, () => loadTranslation(batch.page, true), busy));
      }
      if (busy && batch.remaining) {
        controls.append(action(current.stopTranslation ? "正在停止" : "停止翻译", () => {
          current.stopTranslation = true;
          status.textContent = "当前小批结束后停止。";
          render();
        }, current.stopTranslation));
      }
      controls.append(action("上一批", () => loadTranslation(batch.page - 1), busy || batch.page === 1),
        element("span", batch.page + " / " + batch.pages),
        action("下一批", () => loadTranslation(batch.page + 1), busy || batch.page === batch.pages));
      const list = element("ol", null, "study-list study-bilingual");
      for (const row of batch.rows) {
        const item = element("li");
        const pair = element("div", null, "study-text-pair");
        pair.append(element("p", row.text, "study-original"),
          element("p", row.translation || "待翻译", "study-translated"));
        if (row.start !== null) {
          const timing = element("div", null, "study-time-range");
          timing.append(timelineLink(row));
          if (Number.isFinite(row.end)) timing.append(element("span", "– " + stamp(row.end)));
          item.append(timing);
        }
        item.append(pair);
        list.append(item);
      }
      deck.append(controls, list);
    }

    function loadCommentSource() {
      if (!scope?.data) return;
      return run("comment-source", "正在核对评论采集状态…", (current) => api(current, "/comment-source"),
        (current, data) => { current.commentSource = data; });
    }

    function renderComments(current) {
      const report = current.data.comment_report;
      if (!report) {
        const source = current.commentSource;
        if (!source) {
          if (!current.busy.has("comment-source")) deck.append(action("刷新评论状态", loadCommentSource));
          return;
        }
        if (!source.total) {
          deck.append(element("p", source.message || "这条任务还没有采集到可分析的评论。", "study-note"));
          const video = douyinVideoPage(current.task.result.media?.source_url)
            || douyinVideoPage(current.task.request?.url);
          if (video && /核验|人机验证/.test(source.message)) {
            deck.append(externalLink("打开抖音原视频", video));
          }
          deck.append(action("查看观众评论", openComments));
          deck.append(action("刷新评论状态", loadCommentSource, current.busy.has("comment-source")));
          return;
        }
        deck.append(element("p", "已取得 " + source.total + " 条评论。", "study-note"));
        deck.append(action("生成评论观点对照", () => generate("comments", "正在整理评论样本…", "/comment-report", {}),
          current.busy.has("comments") || current.busy.has("comment-source")));
        return;
      }
      deck.append(element("p", "样本 " + report.sample_size + " 条。 " + report.scope));
      const list = element("ol", null, "study-list study-comment-findings");
      deck.append(action("查看观众评论", openComments));
      const sources = new Map(report.sources.map((source) => [source.id, source]));
      for (const finding of report.findings) {
        const row = element("li");
        row.append(element("strong", finding.topic), element("p", finding.summary));
        for (const id of finding.source_ids) {
          const source = sources.get(id);
          if (!source) continue;
          const quote = element("details");
          const author = source.author || "观众";
          quote.append(element("summary", author + " · 赞 " + source.likes),
            element("blockquote", source.content + (source.truncated ? "…" : "")));
          const url = bilibiliCommentLink(current.task.result.media?.source_url || current.task.request?.url, source.comment_id);
          if (url) quote.append(externalLink("在 B 站打开原评", url));
          const record = commentCenterLink(current.task.result.diagnostics?.comment_job_id, source.comment_id, current.task.task_id);
          if (record) quote.append(externalLink("定位采集原评", record));
          row.append(quote);
        }
        list.append(row);
      }
      deck.append(list);
    }

    const views = { chapters: renderChapters, frames: renderFrames, map: renderMap,
      translation: renderTranslation, comments: renderComments };

    function render() {
      deck.replaceChildren();
      for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.studyView === active));
      if (!scope) return;
      if (scope.data?.mock) {
        deck.append(element("p", "当前任务使用示例模型。", "study-note"));
      }
      if (scope.data) views[active](scope);
      else if (!scope.busy.has("load")) deck.append(action("读取学习资料", loadSummary));
    }

    for (const tab of tabs) {
      tab.addEventListener("click", () => {
        active = tab.dataset.studyView;
        status.textContent = "";
        render();
        if (active === "translation" && !scope?.translation) void loadTranslation();
        if (active === "comments") void loadCommentSource();
      });
    }
    panel.addEventListener("toggle", async () => {
      if (!panel.open) return;
      await loadSummary();
      if (active === "translation" && !scope?.translation) void loadTranslation();
      if (active === "comments") void loadCommentSource();
    });

    function showTask(task) {
      const id = task?.status === "succeeded" && task.result ? task.task_id : null;
      if (id && scope?.task.task_id === id) return;
      scope?.controller.abort();
      scope = id ? { task, url: "/tasks/" + encodeURIComponent(id) + "/study",
        controller: new AbortController(), busy: new Set(), data: null,
        language: "en", translation: null, captureTime: "" } : null;
      panel.hidden = !scope;
      panel.open = false;
      exportLink.href = id ? scope.url + "/obsidian" : "#";
      active = "chapters";
      status.textContent = "";
      render();
    }

    const form = document.getElementById("libraryTranscriptForm");
    const input = document.getElementById("libraryTranscriptQuery");
    const results = document.getElementById("libraryTranscriptResults");
    const searchStatus = document.getElementById("libraryTranscriptStatus");
    const pages = document.getElementById("libraryTranscriptPages");
    let searchController = null;

    async function search(query, offset = 0) {
      searchController?.abort();
      const controller = new AbortController();
      searchController = controller;
      searchStatus.textContent = "正在查找原文…";
      pages.replaceChildren();
      try {
        const data = await request("/library/transcript-search?" + new URLSearchParams({ q: query, offset }),
          { signal: controller.signal }, 20000);
        if (searchController !== controller) return;
        results.replaceChildren();
        for (const row of data.items) {
          const item = element("li");
          const link = element("a", row.title + (row.start === null ? "" : " · " + stamp(row.start)));
          const target = new URLSearchParams({ transcript_query: query });
          if (Number.isInteger(row.paragraph)) target.set("paragraph", row.paragraph);
          link.href = "/view/" + encodeURIComponent(row.task_id) + "?" + target;
          item.append(link, element("p", row.excerpt));
          results.append(item);
        }
        searchStatus.textContent = data.items.length ? "当前页 " + data.items.length + " 个原文片段。" : "没有匹配的原文。";
        if (offset) pages.append(action("上一页", () => search(query, Math.max(0, offset - 20))));
        if (data.next_offset !== null) pages.append(action("下一页", () => search(query, data.next_offset)));
      } catch (error) {
        if (searchController === controller) {
          results.replaceChildren();
          searchStatus.textContent = error.message;
        }
      }
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const query = input.value.trim();
      if (query) void search(query);
    });

    function clearSearch() {
      searchController?.abort();
      searchController = null;
      results.replaceChildren();
      pages.replaceChildren();
      input.value = "";
      searchStatus.textContent = "";
    }

    return { showTask, clearSearch };
  }

  const api = { mindMapTree, frameSeconds, mapMarkdown, bilibiliTimeLink, bilibiliCommentLink, commentCenterLink, mount };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VideoStudy = api;
})(typeof window !== "undefined" ? window : globalThis);
