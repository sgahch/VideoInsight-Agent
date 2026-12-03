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

  function findFrameAnchor(anchors, timestamp) {
    const parts = timestamp.trim().split(":");
    if (parts.length > 3 || !parts.every((part, index) => (
      (index === parts.length - 1 ? /^\d+(?:\.\d{1,3})?$/ : /^\d+$/).test(part)
    ))) return null;
    if (parts.slice(1).some((part) => Number(part) >= 60)) return null;
    const seconds = parts.reduce((total, part) => total * 60 + Number(part), 0);
    const exact = anchors.filter((anchor) => anchor.start <= seconds && seconds < anchor.end);
    return exact.reduce((best, anchor) => !best || best.start < anchor.start ? anchor : best, null);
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

  function mount({ document, request, jump }) {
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
          status.textContent = "";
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
          (current, data) => { current.data = data; });
      }
    }

    function generate(key, message, path, body) {
      return run(key, message, (current) => api(current, path, body),
        (current, response) => Object.assign(current.data, response));
    }

    function renderChapters(current) {
      if (!current.data.can_chapter) {
        deck.append(element("p", "这份原文没有可定位的时间戳。"));
        return;
      }
      if (!current.data.chapters.length) {
        deck.append(action("生成时间章节", () => generate("chapters", "正在整理章节…", "/chapters", {}),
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

    function renderFrames(current) {
      const { anchors, can_capture: canCapture, frames } = current.data;
      if (canCapture && anchors.length) {
        const form = element("form", null, "study-controls");
        const label = element("label", "片段时间");
        const input = element("input", null, "form-input");
        input.type = "text";
        input.placeholder = stamp(anchors[0].start);
        input.value = current.captureTime;
        input.required = true;
        input.addEventListener("input", () => { current.captureTime = input.value; });
        label.append(input);
        const submit = element("button", "附上截图", "mini-btn");
        submit.type = "submit";
        submit.disabled = current.busy.has("frame");
        form.append(label, submit);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          const anchor = findFrameAnchor(anchors, input.value);
          if (!anchor) {
            status.textContent = "请选择落在原文片段内的时间。";
            return;
          }
          void generate("frame", "正在截取片段起始画面…", "/frames", { block_id: anchor.id });
        });
        deck.append(form);
      } else {
        deck.append(element("p", "截图需要已保存的视频画面和带时间的原文。"));
      }
      const gallery = element("div", null, "study-frames");
      for (const row of frames) {
        const figure = element("figure");
        const image = element("img");
        image.src = row.url;
        image.alt = stamp(row.start) + " 的视频截图";
        image.loading = "lazy";
        const caption = element("figcaption", row.text);
        caption.prepend(timelineLink(row));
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
      function branches(items, depth = 0) {
        const list = element("ul", null, depth ? "study-map-nodes" : "study-map-branches");
        for (const node of items) {
          const item = element("li");
          if (node.children.length) {
            const branch = element("details");
            branch.open = depth === 0;
            branch.append(element("summary", node.text), branches(node.children, depth + 1));
            item.append(branch);
          } else {
            item.append(element("span", node.text));
          }
          list.append(item);
        }
        return list;
      }
      const title = current.task.result.title || current.task.result.media?.title || "视频内容";
      deck.append(element("strong", title, "study-map-root"), branches(nodes));
    }

    function loadTranslation(page = 1, submit = false) {
      if (!scope?.data?.has_text) return;
      const language = scope.language;
      return run("translation", submit ? "正在翻译该批字幕…" : "正在读取字幕…", (current) => submit
        ? api(current, "/translation", { language, page })
        : api(current, "/translation?" + new URLSearchParams({ language, page })),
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
      if (batch.rows.some((row) => !row.translation)) {
        controls.append(action("翻译本批", () => loadTranslation(batch.page, true), busy));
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

    function renderComments(current) {
      const report = current.data.comment_report;
      if (!report) {
        deck.append(action("生成评论观点对照", () => generate("comments", "正在整理评论样本…", "/comment-report", {}),
          current.busy.has("comments")));
        return;
      }
      deck.append(element("p", "样本 " + report.sample_size + " 条。 " + report.scope));
      const list = element("ol", null, "study-list study-comment-findings");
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
      });
    }
    panel.addEventListener("toggle", async () => {
      if (!panel.open) return;
      await loadSummary();
      if (active === "translation" && !scope?.translation) void loadTranslation();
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

  const api = { mindMapTree, findFrameAnchor, bilibiliTimeLink, bilibiliCommentLink, mount };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VideoStudy = api;
})(typeof window !== "undefined" ? window : globalThis);
