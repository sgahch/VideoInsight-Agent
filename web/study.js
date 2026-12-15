(function (root) {
  "use strict";

  function stripInlineMarkdown(text) {
    return String(text || "")
      .replace(/\[([^\]]+)\]\((?:https?:\/\/|\/|#)[^)\s]+\)/g, "$1")
      .replace(/`([^`\n]+)`/g, "$1")
      .replace(/\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*/g, "$1")
      .replace(/(^|[^A-Za-z0-9_])__([^\s_](?:[^_]*?[^\s_])?)__(?![A-Za-z0-9_])/g,
        (match, prefix, inner) => (/^[A-Za-z0-9_]+$/.test(inner) ? match : prefix + inner))
      .trim();
  }

  function hasStructuredTree(nodes) {
    return Array.isArray(nodes) && (nodes.length >= 2 || nodes.some((node) => node.children && node.children.length > 0));
  }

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
        const label = stripInlineMarkdown(heading[2]);
        if (!label) continue;
        const node = { text: label, children: [] };
        headings.at(-1).children.push(node);
        headings.push({ level: heading[1].length, children: node.children });
        bullets.length = 0;
        continue;
      }
      const bullet = line.match(/^([ \t]*)(?:[-*+]|\d+\.)\s+(.+)/);
      if (bullet) {
        const indent = bullet[1].replace(/\t/g, "    ").length;
        while (bullets.length && bullets.at(-1).indent >= indent) bullets.pop();
        const label = stripInlineMarkdown(bullet[2]);
        if (!label) continue;
        const node = { text: label, children: [] };
        (bullets.at(-1)?.children || headings.at(-1).children).push(node);
        bullets.push({ indent, children: node.children });
      }
    }
    return nodes;
  }

  function chapterMap(guide) {
    return guide.map((chapter) => {
      const detail = chapter.summary || chapter.excerpt;
      return { text: chapter.title, anchor: chapter, children: detail ? [{ text: detail, children: [] }] : [] };
    });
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

  function mapMarkdown(title, nodes, { sourceLinks = false, labelLimit = Infinity } = {}) {
    const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;" };
    const escaped = (text) => {
      const characters = Array.from(text);
      const label = characters.length > labelLimit ? characters.slice(0, labelLimit).join("") + "…" : text;
      return label.replace(/[\\&<>"'`*_{}\[\]()#+.!|~\-]/g,
        (character) => entities[character] || "\\" + character);
    };
    const lines = ["# " + escaped(title)];
    const addNodes = (items, indent) => {
      for (const node of items) {
        const label = escaped(node.text);
        const id = node.anchor?.id;
        const body = sourceLinks && Number.isSafeInteger(id) && id > 0 ? "[" + label + "](#study-source-" + id + ")" : label;
        lines.push(indent + "- " + body);
        addNodes(node.children, indent + "  ");
      }
    };
    addNodes(nodes, "");
    return lines.join("\n");
  }

  function mount({ document, request, jump, copy, openComments }) {
    const panel = document.getElementById("taskStudy");
    const deck = document.getElementById("studySection");
    const status = document.getElementById("studyStatus");
    const exportLink = document.getElementById("studyObsidian");
    const workspace = document.getElementById("studyWorkspaceView");
    const overview = document.getElementById("studyOverview");
    const tabs = Array.from(panel.querySelectorAll("[data-study-view]"));
    const autoChaptersState = new Map();
    const autoFramesAttempted = new Set();
    const translationFailures = new Set();
    const translationPausedKeys = new Set();
    let scope = null;
    let active = "chapters";

    function studyKey(current) {
      return current ? current.task.task_id + "::" + (current.data?.version || "") : "";
    }

    function translationPauseKey(current, language = current?.language) {
      return studyKey(current) + "::" + (language || "");
    }

    function isTranslationPaused(current, language = current?.language) {
      return Boolean(current && translationPausedKeys.has(translationPauseKey(current, language)));
    }

    function setTranslationPaused(current, paused, language = current?.language) {
      if (!current) return;
      const key = translationPauseKey(current, language);
      if (paused) translationPausedKeys.add(key);
      else translationPausedKeys.delete(key);
    }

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

    function controls(...children) {
      const row = element("div", null, "study-controls");
      row.append(...children);
      return row;
    }

    function heading(title, detail, ...actions) {
      const header = element("header", null, "study-view-heading");
      const copy = element("div");
      copy.append(element("h3", title));
      if (detail) copy.append(element("p", detail, "study-view-detail"));
      header.append(copy);
      if (actions.length) header.append(controls(...actions));
      deck.append(header);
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
        return action("片段 " + row.id, () => jumpToSource(row));
      }
      const media = scope.task.result.media;
      const url = media?.source_kind === "bilibili_subtitle" && bilibiliTimeLink(media.source_url, row.start);
      if (url) {
        const link = externalLink(stamp(row.start), url, "study-stamp");
        link.setAttribute("aria-label", "在 B 站从 " + stamp(row.start) + " 播放");
        link.title = "在 B 站播放此时间点";
        link.addEventListener("click", () => jumpToSource(row));
        return link;
      }
      const button = action(stamp(row.start), () => jumpToSource(row, true));
      button.classList.add("study-stamp");
      return button;
    }

    function jumpToSource(row, play = false) {
      if (deck.contains(document.activeElement)) scope.sourceTrigger = document.activeElement;
      const anchor = row.anchor_text || row.text?.slice(0, 60);
      jump({ ...row, anchor_text: anchor, play });
    }

    function api(current, path, body, method = body === undefined ? "GET" : "POST") {
      const options = { signal: current.controller.signal, method };
      if (body !== undefined) Object.assign(options, {
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      return request(current.url + path, options, method === "POST" ? 130000 : 20000);
    }

    function setMessage(current, view, text, error = false) {
      current.messages.set(view, { text, error });
      if (current === scope && (active === view || view === "load")) updateStatus();
    }

    function updateStatus() {
      const message = scope?.messages.get(scope.data ? active : "load");
      status.textContent = message?.text || "";
      status.classList.toggle("is-error", !!message?.error);
    }

    async function run(key, message, load, apply, view = key) {
      const current = scope;
      if (!current || current.busy.has(key)) return;
      current.busy.add(key);
      setMessage(current, view, message);
      if (active === view || view === "load") render();
      try {
        const value = await load(current);
        if (scope === current) {
          setMessage(current, view, apply(current, value) || value?.warning || "");
        }
      } catch (error) {
        if (scope === current) setMessage(current, view, error.message, true);
      } finally {
        current.busy.delete(key);
        if (scope === current && (active === view || view === "load")) render();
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
        (current, response) => { Object.assign(current.data, response); });
    }

    function resolvedMapSource(current) {
      const summary = current.task.result.mode === "transcript" ? [] : mindMapTree(current.task.result.output);
      const chapters = chapterMap(current.data?.chapter_guide || []);
      const preferred = current.mapSource;
      if (preferred === "summary" && summary.length) return "summary";
      if (preferred === "chapters" && chapters.length) return "chapters";
      if (hasStructuredTree(summary)) return "summary";
      if (chapters.length) return "chapters";
      return summary.length ? "summary" : "chapters";
    }

    function generateChapters(current, { refresh = false, auto = false } = {}) {
      if (!current?.data?.can_chapter || current.busy.has("chapters")) return;
      const key = studyKey(current);
      const message = refresh ? "正在重新提炼 AI 章节大纲…" : "正在用 AI 提炼章节大纲…";
      return run("chapters", message, async (target) => {
        try {
          return await api(target, "/chapters", { refresh });
        } catch (error) {
          if (auto) {
            if (target.controller.signal.aborted) autoChaptersState.delete(key);
            else autoChaptersState.set(key, "failed");
          }
          throw error;
        }
      },
        (target, response) => {
          Object.assign(target.data, response);
          autoChaptersState.set(key, "done");
          if (scope === target && active === "map" && resolvedMapSource(target) === "chapters") {
            render();
          }
          return refresh ? "AI 章节大纲已更新。" : "";
        }, "chapters");
    }

    function maybeAutoChapters(current) {
      if (!current?.data || current.data.mock || !current.data.can_chapter || current.data.chapter_kind !== "source") return;
      const key = studyKey(current);
      if (autoChaptersState.has(key) || current.busy.has("chapters")) return;
      autoChaptersState.set(key, "pending");
      void generateChapters(current, { refresh: false, auto: true });
    }

    function renderChapters(current) {
      const { chapter_guide: guide, chapter_kind: kind, has_timeline: timed } = current.data;
      if (!guide.length) {
        heading("章节", "这份任务没有可整理的原文。");
        return;
      }
      const busy = current.busy.has("chapters");
      const detail = {
        source: busy ? "按原文顺序分段（AI 正在提炼）" : "按原文顺序分段",
        ai: "AI 提炼",
        sample: "示例章节",
      }[kind];
      const actions = [];
      if (!current.data.mock) {
        if (kind === "source") {
          const btn = action(busy ? "提炼中…" : "生成 AI 章节", () => generateChapters(current, { refresh: false }), busy);
          btn.classList.add("study-primary");
          actions.push(btn);
        } else if (kind === "ai") {
          actions.push(action(busy ? "重新提炼中…" : "重新生成", () => generateChapters(current, { refresh: true }), busy));
        }
      }
      const title = kind === "source" ? "原文目录" : kind === "ai" ? "AI 章节大纲" : "章节目录";
      heading(title, detail + " · " + guide.length + " 节" + (timed ? " · 点击标题或时间定位原文" : ""), ...actions);
      const list = element("ol", null, "study-list study-chapters");
      for (const chapter of guide) {
        const row = element("li");
        const index = element("div", null, "study-chapter-location");
        if (Number.isFinite(chapter.start)) {
          index.append(timelineLink(chapter));
          if (chapter.range_end > chapter.start) index.append(element("span", "– " + stamp(chapter.range_end)));
        } else {
          index.append(element("span", "片段 " + chapter.id + (chapter.last_id === chapter.id ? "" : "–" + chapter.last_id)));
        }
        const content = element("div");
        const label = action(chapter.title, () => jumpToSource(chapter));
        label.className = "study-chapter-title";
        label.setAttribute("aria-label", "定位原文 · " + chapter.title);
        content.append(label);
        if (chapter.summary) content.append(element("p", chapter.summary, "study-chapter-summary"));
        if (chapter.excerpt) {
          if (kind === "ai" && chapter.summary) {
            const raw = element("details", null, "study-chapter-excerpt");
            raw.append(element("summary", "查看原文节选"), element("p", chapter.excerpt, "study-excerpt"));
            content.append(raw);
          } else {
            content.append(element("p", chapter.excerpt, "study-excerpt"));
          }
        }
        row.append(index, content);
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
          setMessage(current, "frames", "视频预览加载失败。可以尝试按时间截帧。", true);
        });
        current.frameVideo = video;
      }
      if (!current.framePreview) {
        current.framePreview = true;
        render();
      }
      if (Number.isFinite(start)) {
        const video = current.frameVideo;
        if (video.readyState >= 1) video.currentTime = start;
        else video.onloadedmetadata = () => { video.currentTime = start; };
        video.scrollIntoView({ block: "nearest" });
      }
    }

    function changeFrame(path, method, body, message, apply) {
      return run("frame", message, (current) => api(current, path, body, method), (current, response) => {
        current.data.frames = response.frames;
        if (response.video_ready) current.data.video_ready = true;
        return apply(current, response);
      }, "frames");
    }

    function extractAutoFrames(current, { allowDownload = false } = {}) {
      if (!current?.data?.can_capture || current.busy.has("frame")) return;
      const key = studyKey(current);
      autoFramesAttempted.add(key);
      const message = allowDownload
        ? "正在下载视频并自动提取关键帧，请稍候…"
        : "正在自动提取视频关键帧…";
      return run("frame", message, async (target) => {
        try {
          return await api(target, "/frames/auto", { allow_download: allowDownload });
        } catch (error) {
          if (target.controller.signal.aborted) autoFramesAttempted.delete(key);
          else if (!allowDownload && /尚未缓存|下载视频/.test(error.message || "")) {
            target.data.video_ready = false;
          }
          throw error;
        }
      },
        (target, response) => {
          target.data.frames = response.frames;
          if (response.video_ready) target.data.video_ready = true;
          if (response.added > 0) {
            return "已自动提取 " + response.added + " 张关键帧" + (response.failed ? "（" + response.failed + " 处画面不可截）" : "") + "。";
          }
          if (response.frames.length) return "已有关键帧，无需重复提取。";
          return "";
        }, "frames");
    }

    function capture(current, seconds) {
      const duration = current.data.duration;
      if (!Number.isFinite(seconds) || seconds < 0 || seconds > 1_000_000 || (duration > 0 && seconds >= duration)) {
        setMessage(current, "frames", "请输入视频范围内的截图时间，例如 01:23.5 或 83.5 秒。", true);
        return;
      }
      const note = current.captureNote.trim();
      if (current.data.frames.some((row) => Math.round(row.start * 1000) === Math.round(seconds * 1000))) {
        setMessage(current, "frames", "这个时间已有截图，可以在下方编辑笔记。");
        return;
      }
      const body = note ? { seconds, note } : { seconds };
      void changeFrame("/frames", "POST", body, "正在截取视频画面…", (saved) => {
        saved.captureNote = "";
        return "截图已保存 · " + stamp(seconds);
      });
    }

    function noteInput(value, update, name) {
      const field = element("textarea", null, "form-textarea study-note-input");
      field.value = value;
      field.rows = 2;
      field.maxLength = 1200;
      field.setAttribute("aria-label", name);
      field.addEventListener("input", () => { update(field.value); });
      return field;
    }

    function frameCard(current, row) {
      const card = element("figure");
      card.dataset.frameId = row.id;
      const image = element("img");
      image.src = row.url;
      image.alt = stamp(row.start) + " 的视频截图";
      image.loading = "lazy";
      const imageLink = externalLink("查看原图", row.url, "study-frame-img");
      imageLink.replaceChildren(image);
      const caption = element("figcaption");
      const captionHead = controls(element("strong", stamp(row.start)));
      const busy = current.busy.has("frame");
      if (Number.isInteger(row.paragraph)) captionHead.append(action("定位原文", () => jumpToSource(row)));
      if (current.data.can_capture) captionHead.append(action("回到画面", () => openFrameVideo(current, row.start)));
      caption.append(captionHead);
      if (row.text) caption.append(element("p", row.text, "study-excerpt"));
      const path = "/frames/" + encodeURIComponent(row.id);
      if (current.frameEditor?.id === row.id) {
        const form = element("form", null, "study-frame-editor");
        const field = noteInput(current.frameEditor.note, (note) => { current.frameEditor.note = note; }, "编辑截图笔记");
        const save = element("button", "保存笔记", "mini-btn study-primary");
        save.type = "submit";
        field.disabled = save.disabled = busy;
        form.append(field, controls(save, action("取消", () => { current.frameEditor = null; render(); }, busy)));
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          void changeFrame(path, "PATCH", { note: field.value }, "正在保存笔记…", () => {
            current.frameEditor = null;
            return "笔记已保存。";
          });
        });
        caption.append(form);
      } else {
        if (row.note) caption.append(element("p", row.note, "study-frame-note"));
        if (current.confirmFrame === row.id) {
          const cancel = action("取消", () => { current.confirmFrame = null; render(); }, busy);
          cancel.dataset.studyDeleteCancel = "";
          caption.append(controls(element("span", "删除这张截图和笔记？"),
            action("确认删除", () => changeFrame(path, "DELETE", undefined, "正在删除截图…", () => {
              autoFramesAttempted.add(studyKey(current));
              current.confirmFrame = null;
              return "截图已删除。";
            }), busy),
            cancel));
        } else {
          caption.append(controls(
            action(row.note ? "编辑笔记" : "添加笔记", () => {
              current.confirmFrame = null;
              current.frameEditor = { id: row.id, note: row.note || "" };
              render();
              deck.querySelector(".study-frame-editor textarea")?.focus();
            }, busy),
            action("删除截图", () => {
              current.frameEditor = null;
              current.confirmFrame = row.id;
              render();
              deck.querySelector("[data-study-delete-cancel]")?.focus();
            }, busy)));
        }
      }
      card.append(imageLink, caption);
      return card;
    }

    function renderFrames(current) {
      const { can_capture: canCapture, video_ready: videoReady, frames, frame_limit: limit, duration } = current.data;
      const busy = current.busy.has("frame");
      const full = frames.length >= limit;
      const length = Number.isFinite(duration) && duration > 0 ? " · 视频时长 " + stamp(duration) : "";
      const detail = canCapture ? "已保存 " + frames.length + " / " + limit + " 张" + length
        : "这份任务没有可截帧的视频。";
      const headerActions = [];
      if (canCapture && !full) {
        const autoLabel = videoReady
          ? (frames.length ? "补充自动关键帧" : "自动提取关键帧")
          : "下载视频并提取关键帧";
        const autoBtn = action(autoLabel, () => extractAutoFrames(current, { allowDownload: !videoReady }), busy);
        if (!frames.length) autoBtn.classList.add("study-primary");
        headerActions.push(autoBtn);
      }
      if (canCapture) {
        headerActions.push(current.framePreview
          ? action("收起预览", () => {
            current.frameVideo.pause();
            current.framePreview = false;
            render();
          })
          : action("预览视频", () => openFrameVideo(current), busy));
      }
      heading("截图笔记", detail, ...headerActions);
      if (canCapture && current.framePreview) deck.append(current.frameVideo);
      if (frames.length) {
        const gallery = element("div", null, "study-frames");
        gallery.append(...frames.map((row) => frameCard(current, row)));
        deck.append(gallery);
      } else if (!busy) {
        const empty = element("div", null, "study-empty-card");
        if (!canCapture) {
          empty.append(element("p", "当前任务为纯音频、字幕或图文来源，不包含可截取的视频画面。"));
        } else if (!videoReady) {
          empty.append(
            element("p", "原视频尚未缓存在服务器。点击下方按钮会按需获取视频并按章节自动提取关键画面，生成可编辑的图文笔记。"),
            controls(
              (() => {
                const btn = action("下载视频并提取关键帧", () => extractAutoFrames(current, { allowDownload: true }), busy);
                btn.classList.add("study-primary");
                return btn;
              })(),
              action("先预览视频", () => openFrameVideo(current), busy),
            ),
          );
        } else {
          empty.append(
            element("p", "还没有保存的视频截图，可以一键按章节自动提取关键帧，或在下方按时间手动截取。"),
            controls(
              (() => {
                const btn = action("自动提取关键帧", () => extractAutoFrames(current, { allowDownload: false }), busy);
                btn.classList.add("study-primary");
                return btn;
              })(),
            ),
          );
        }
        deck.append(empty);
      }
      if (canCapture) {
        const manual = element("details", null, "study-manual-capture");
        manual.open = Boolean(current.framePreview || current.manualCaptureOpen);
        manual.addEventListener("toggle", () => { current.manualCaptureOpen = manual.open; });
        manual.append(element("summary", frames.length ? "手动按时间补充截图" : "手动输入时间截图"));
        const form = element("form", null, "study-capture");
        const row = controls();
        const label = element("label", "截图时间");
        const input = element("input", null, "form-input");
        input.type = "text";
        input.placeholder = "01:23.5 或 83.5";
        input.value = current.captureTime;
        input.required = true;
        input.disabled = busy || full;
        input.addEventListener("input", () => { current.captureTime = input.value; });
        label.append(input);
        const submit = element("button", "保存截图", "mini-btn study-primary");
        submit.type = "submit";
        submit.disabled = busy || full;
        row.append(label, submit);
        if (current.framePreview) {
          row.append(action("截取当前画面", () => {
            const video = current.frameVideo;
            if (video.readyState < 1) {
              setMessage(current, "frames", "视频还在加载。");
              return;
            }
            current.captureTime = stamp(video.currentTime);
            capture(current, video.currentTime);
          }, busy || full));
        }
        const note = noteInput(current.captureNote, (text) => { current.captureNote = text; }, "截图笔记（可选）");
        note.placeholder = "写下这帧值得记住的内容（可选）";
        note.disabled = busy || full;
        form.append(row, note);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          capture(current, frameSeconds(input.value));
        });
        manual.append(form);
        if (full) manual.append(element("p", "已达截图上限。删除一张后可以继续保存。", "study-note"));
        deck.append(manual);
      }
    }

    function toggleControls(label, values, chosen, select) {
      const group = controls();
      group.setAttribute("role", "group");
      group.setAttribute("aria-label", label);
      for (const [key, text] of values) {
        const button = action(text, () => select(key));
        button.setAttribute("aria-pressed", String(key === chosen));
        group.append(button);
      }
      return group;
    }

    function renderOutline(nodes) {
      const list = element("ul", null, "study-map-outline");
      for (const node of nodes) {
        const row = element("li");
        if (node.children.length) {
          const branch = element("details");
          branch.open = true;
          branch.append(element("summary", node.text));
          if (node.anchor) branch.append(action("定位原文", () => jumpToSource(node.anchor)));
          branch.append(renderOutline(node.children));
          row.append(branch);
        } else {
          row.append(element("span", node.text));
          if (node.anchor) row.append(action("定位原文", () => jumpToSource(node.anchor)));
        }
        list.append(row);
      }
      return list;
    }

    function renderMap(current) {
      const summary = current.task.result.mode === "transcript" ? [] : mindMapTree(current.task.result.output);
      const chapters = chapterMap(current.data.chapter_guide);
      const source = resolvedMapSource(current);
      const nodes = source === "chapters" ? chapters : summary;
      if (!nodes.length) {
        heading("思维导图", "这份任务没有原文目录或可展开的总结结构。");
        return;
      }
      const title = current.task.result.title || current.task.result.media?.title || "视频内容";
      const mode = current.mapMode;
      const name = title.replace(/\s+/g, " ");
      const chapterLabel = current.data.chapter_kind === "ai" ? "AI 章节" : "原文目录";
      const detail = source === "chapters"
        ? (mode === "outline" ? "展开节点可定位到对应原文。" : "点击章节节点可以定位原文。")
        : "基于分析总结生成知识脉络，滚轮缩放、拖拽移动画布。";
      const headerActions = [];
      if (mode === "chart") {
        headerActions.push(action(current.mapFullscreen ? "退出全屏" : "全屏查看", () => {
          current.mapFullscreen = !current.mapFullscreen;
          render();
        }));
      }
      headerActions.push(action("复制 Markdown", async () => {
        try {
          await copy(mapMarkdown(name, nodes));
          setMessage(current, "map", "大纲已复制。");
        } catch (error) {
          setMessage(current, "map", error.message, true);
        }
      }));
      heading("思维导图", detail, ...headerActions);
      const toolbar = element("div", null, "study-map-controls");
      if (chapters.length && summary.length) {
        toolbar.append(toggleControls("导图内容", [["summary", "分析总结"], ["chapters", chapterLabel]],
          source, (value) => { current.mapSource = value; render(); }));
      }
      toolbar.append(toggleControls("导图显示", [["chart", "图形"], ["outline", "大纲"]], mode, (value) => {
        current.mapMode = value;
        current.mapFullscreen = false;
        setMessage(current, "map", "");
        render();
      }));
      deck.append(toolbar);
      if (mode === "outline") {
        deck.append(renderOutline(nodes));
        return;
      }
      const stage = element("div", null, "study-map-stage" + (current.mapFullscreen ? " is-fullscreen" : ""));
      if (current.mapFullscreen) {
        const bar = element("div", null, "study-map-fullscreen-bar");
        bar.append(element("strong", name), action("退出全屏 (Esc)", () => {
          current.mapFullscreen = false;
          render();
        }));
        stage.append(bar);
      }
      const map = element("markmap-view", null, "study-markmap");
      map.setAttribute("toolbar", "");
      map.setAttribute("theme", "cards");
      map.setAttribute("color-scheme", document.documentElement.dataset.theme || "light");
      map.setAttribute("aria-label", "思维导图 · " + name);
      const names = new Map(chapters.map(item => ["#study-source-" + item.anchor.id, item.text]));
      const tools = {"Zoom in":"放大", "Zoom out":"缩小", "Fit to view":"适应画布", "Expand all":"展开全部"};
      // Markmap renders the clickable area as an empty SVG rectangle.
      map.addEventListener("render", () => {
        const root = map.shadowRoot;
        if (!root) return;
        for (const link of root.querySelectorAll("a[href]")) {
          const label = names.get(link.getAttribute("href"));
          if (label) link.setAttribute("aria-label", "定位原文 · " + label);
        }
        for (const button of root.querySelectorAll("button[title]")) {
          const label = tools[button.title];
          if (label) {
            button.title = label;
            button.setAttribute("aria-label", label);
          }
        }
      });
      const sourceLinks = source === "chapters";
      if (sourceLinks) {
        map.tabIndex = 0;
        const locations = new Map(chapters.map((chapter) => ["#study-source-" + chapter.anchor.id, chapter.anchor]));
        map.addEventListener("click", (event) => {
          const link = event.composedPath().find((item) => locations.has(item.getAttribute?.("href")));
          if (!link) return;
          event.preventDefault();
          current.mapFullscreen = false;
          jumpToSource(locations.get(link.getAttribute("href")));
        }, true);
      }
      const input = element("script", mapMarkdown(name, nodes, { sourceLinks, labelLimit: 64 }));
      input.type = "text/markdown";
      map.append(input);
      const loading = element("p", "正在加载思维导图…", "study-note");
      stage.append(loading, map);
      deck.append(stage);
      loadMarkmap(document).then(() => loading.remove(), () => {
        if (scope !== current || !map.isConnected) return;
        current.mapMode = "outline";
        current.mapFullscreen = false;
        setMessage(current, "map", "图形暂时无法加载，已打开文字大纲。", true);
        render();
      });
    }

    function translationFailKey(current, language, page) {
      return studyKey(current) + "::" + language + "::" + page;
    }

    async function loadTranslation(page = 1, mode = "auto") {
      const current = scope;
      if (!current?.data?.has_text) return;
      const language = current.language;
      if (mode === "page" || mode === "all") {
        setTranslationPaused(current, false, language);
        translationFailures.delete(translationFailKey(current, language, page));
      }
      const rev = ++current.translationRevision;
      let activePage = page;
      current.stopTranslation = false;
      current.busy.add("translation");
      current.translating = mode === "page" || mode === "all";
      const initialMsg = mode === "read" || mode === "auto"
        ? "正在读取双语字幕…"
        : "正在翻译，已完成的片段会逐批保存…";
      setMessage(current, "translation", initialMsg);
      if (active === "translation") render();

      const stale = () => scope !== current || current.translationRevision !== rev || current.language !== language;
      try {
        let batch = current.translation;
        if (mode === "read" || mode === "auto" || !batch || batch.language !== language || batch.page !== page) {
          activePage = page;
          batch = await api(current, "/translation?" + new URLSearchParams({ language, page }));
          if (stale()) return;
          current.translation = batch;
          if (active === "translation") render();
        }
        const paused = isTranslationPaused(current, language);
        const failKey = translationFailKey(current, language, batch.page);
        const shouldTranslate = (
          mode === "page"
          || mode === "all"
          || (mode === "auto" && batch.remaining > 0 && !paused
              && !translationFailures.has(failKey) && active === "translation" && panel.open)
        );
        if (!shouldTranslate) {
          const msg = paused && batch.remaining
            ? "自动翻译已暂停，点击“继续翻译本页”可恢复。"
            : (batch.warning || "");
          setMessage(current, "translation", msg);
          return;
        }
        current.translating = true;
        let target = mode === "all"
          ? (batch.remaining ? batch.page : batch.progress.next_page)
          : batch.page;
        let targetRemaining = batch.remaining;
        while (target && !stale() && !current.stopTranslation && !isTranslationPaused(current, language)) {
          if (mode === "auto" && (active !== "translation" || !panel.open)) {
            setMessage(current, "translation", "");
            return;
          }
          activePage = target;
          const doneOnPage = batch.page === target ? (batch.rows.length - batch.remaining) : 0;
          const totalOnPage = batch.page === target ? batch.rows.length : 0;
          setMessage(current, "translation", totalOnPage
            ? "正在自动翻译第 " + target + " 页（已译 " + doneOnPage + " / " + totalOnPage + " 段）…"
            : "正在翻译第 " + target + " 页…");
          if (active === "translation") render();
          const nextBatch = await api(current, "/translation", { language, page: target });
          if (stale()) return;
          const samePage = nextBatch.page === target && batch.page === target;
          const stalled = samePage && nextBatch.remaining > 0 && nextBatch.remaining >= targetRemaining;
          batch = nextBatch;
          current.translation = batch;
          targetRemaining = batch.remaining;
          if (batch.warning || stalled) {
            translationFailures.add(translationFailKey(current, language, batch.page));
            setMessage(current, "translation", batch.warning || "部分片段暂未完成翻译，可点击重试。", !batch.warning);
            return;
          }
          if (batch.remaining > 0) {
            target = batch.page;
          } else if (mode === "all") {
            target = batch.progress.next_page;
            targetRemaining = Infinity;
          } else {
            target = null;
          }
          if (active === "translation") render();
        }
        if (stale()) return;
        if (current.stopTranslation || isTranslationPaused(current, language)) {
          setMessage(current, "translation", "已暂停，已译片段已保存。");
        } else if (!batch.progress.next_page) {
          setMessage(current, "translation", "全文翻译已保存。");
        } else if (!batch.remaining) {
          setMessage(current, "translation", "本页翻译已完成并自动保存。");
        } else {
          setMessage(current, "translation", "");
        }
      } catch (error) {
        if (!stale()) {
          if (mode === "auto") {
            translationFailures.add(translationFailKey(current, language, activePage));
          }
          setMessage(current, "translation", error.message, true);
        }
      } finally {
        if (current.translationRevision === rev) {
          current.translating = false;
          current.busy.delete("translation");
          if (scope === current && active === "translation") render();
        }
      }
    }

    function renderTranslation(current) {
      if (!current.data.has_text) {
        heading("双语字幕", "这份任务没有可翻译的原文。");
        return;
      }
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
        setTranslationPaused(current, false, current.language);
        current.translation = null;
        void loadTranslation(1, "auto");
      });
      const batch = current.translation;
      const toolbar = controls(language);
      if (!batch) {
        if (!busy) toolbar.append(action("读取双语字幕", () => loadTranslation(1, "auto")));
        heading("双语字幕", "切换至此标签时自动翻译当前页");
        deck.append(toolbar);
        return;
      }
      const { translated, total, next_page: nextPage, timed } = batch.progress;
      if (translated) toolbar.append(action("已译片段制卡", () => {
        active = "cards";
        void changeCards({ source: "translation", language: batch.language });
      }, busy || current.busy.has("cards")));
      heading("双语字幕", "全篇已译 " + translated + " / " + total + " 段" + (timed ? "" : " · 无时间戳"),
        ...(batch.download_ready ? [translationDownload(current, batch)] : []));
      const progress = element("progress", null, "study-translation-progress");
      progress.value = translated;
      progress.max = total;
      progress.setAttribute("aria-label", "全文翻译进度");
      deck.append(progress);
      if (!busy && batch.remaining) {
        const failed = translationFailures.has(translationFailKey(current, batch.language, batch.page));
        const paused = isTranslationPaused(current, batch.language);
        const translate = action(failed ? "重试翻译本页" : (paused ? "继续翻译本页" : "翻译本页"),
          () => loadTranslation(batch.page, "page"));
        translate.classList.add("study-primary");
        toolbar.append(translate);
      }
      if (!busy && nextPage && (batch.pages > 1 || !batch.remaining)) {
        toolbar.append(action(translated ? "继续翻译全文" : "翻译全文", () => loadTranslation(batch.page, "all")));
      }
      if (busy && current.translating) {
        toolbar.append(action(current.stopTranslation ? "暂停中" : "暂停翻译", () => {
          setTranslationPaused(current, true, current.language);
          current.stopTranslation = true;
          setMessage(current, "translation", "当前批次保存后暂停。");
          render();
        }, current.stopTranslation));
      }
      if (batch.pages > 1) toolbar.append(translationPager(batch, busy));
      const list = element("ol", null, "study-list study-bilingual");
      for (const row of batch.rows) {
        const item = element("li");
        const pair = element("div", null, "study-text-pair");
        const pendingText = busy && current.translating ? "自动翻译中…" : "待翻译";
        const translatedNode = element("p", row.translation || pendingText,
          "study-translated" + (!row.translation && busy && current.translating ? " is-pending" : ""));
        pair.append(element("p", row.text, "study-original"), translatedNode);
        const timing = element("div", null, "study-time-range");
        timing.append(timelineLink(row));
        if (Number.isFinite(row.end)) timing.append(element("span", "– " + stamp(row.end)));
        item.append(timing);
        item.append(pair);
        list.append(item);
      }
      deck.append(toolbar, list);
    }

    function translationPager(batch, busy) {
      const form = element("form", null, "study-pager");
      const page = element("input", null, "form-input");
      page.type = "number";
      page.min = "1";
      page.max = String(batch.pages);
      page.value = String(batch.page);
      page.required = true;
      page.disabled = busy;
      page.setAttribute("aria-label", "字幕页码");
      const submit = element("button", "前往", "mini-btn");
      submit.type = "submit";
      submit.disabled = busy;
      form.append(action("上一页", () => loadTranslation(batch.page - 1, "auto"), busy || batch.page === 1),
        page, element("span", "/ " + batch.pages), submit,
        action("下一页", () => loadTranslation(batch.page + 1, "auto"), busy || batch.page === batch.pages));
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        void loadTranslation(page.valueAsNumber, "auto");
      });
      return form;
    }

    function translationDownload(current, batch) {
      const partial = batch.progress.next_page !== null;
      const label = batch.progress.timed ? "下载 SRT" : "下载对照文稿";
      const link = element("a", label + (partial ? "（已译部分）" : ""), "download-link");
      link.href = current.url + "/translation/download?" + new URLSearchParams({ language: batch.language });
      link.download = "";
      return link;
    }

    function loadCommentSource() {
      if (!scope?.data) return;
      return run("comment-source", "正在核对评论采集状态…", (current) => api(current, "/comment-source"),
        (current, data) => { current.commentSource = data; }, "comments");
    }

    function renderComments(current) {
      const report = current.data.comment_report;
      const busy = current.busy.has("comments") || current.busy.has("comment-source");
      const audience = action("查看观众评论", openComments);
      const generateReport = (refresh) => generate("comments", "正在整理评论样本与视频原文…",
        "/comment-report", { refresh });
      if (!report) {
        const source = current.commentSource;
        if (!source?.total) {
          const detail = source?.message || (source ? "此任务还没有可分析的评论。" : "");
          heading("评论观点", detail, audience);
          const video = douyinVideoPage(current.task.result.media?.source_url)
            || douyinVideoPage(current.task.request?.url);
          const actions = controls(action("刷新评论状态", loadCommentSource, busy));
          if (video && /核验|人机验证/.test(detail)) actions.append(externalLink("打开抖音原视频", video));
          deck.append(actions);
          return;
        }
        heading("评论观点", "可用评论 " + source.total + " 条",
          action("整理样本观点", () => generateReport(false), busy), audience);
        return;
      }
      heading("评论观点", "本轮样本 " + report.sample_size + " 条。 " + report.scope,
        action("更新观点", () => generateReport(true), busy), audience);
      const list = element("ol", null, "study-list study-comment-findings");
      const sources = new Map(report.sources.map((source) => [source.id, source]));
      const transcript = new Map((report.transcript_sources || []).map((source) => [source.id, source]));
      const labels = [["support", "赞同"], ["question", "提问"], ["challenge", "质疑"],
        ["addition", "补充"], ["other", "其他"]];
      const kinds = labels.filter(([key]) => report.findings.some((row) => (row.kind || "other") === key));
      const filter = kinds.some(([key]) => current.commentKind === key) ? current.commentKind : "all";
      if (kinds.length > 1) {
        deck.append(toggleControls("观点分类", [["all", "全部"], ...kinds], filter,
          (key) => { current.commentKind = key; render(); }));
      }
      for (const finding of report.findings) {
        if (filter !== "all" && filter !== (finding.kind || "other")) continue;
        const row = element("li");
        const kind = labels.find(([key]) => key === finding.kind)?.[1];
        const head = element("div", null, "study-finding-heading");
        head.append(element("h4", finding.topic));
        if (kind && finding.kind !== "other") head.append(element("span", kind));
        row.append(head, element("p", finding.summary));
        const evidence = element("div", null, "study-evidence");
        const comments = element("div", null, "study-evidence-group");
        comments.append(element("h5", "观众原评"));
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
          comments.append(quote);
        }
        evidence.append(comments);
        if (finding.transcript_ids?.length) {
          const video = element("div", null, "study-evidence-group");
          video.append(element("h5", "视频原文"));
          for (const id of finding.transcript_ids) {
            const excerpt = transcript.get(id);
            if (!excerpt) continue;
            const quote = element("div", null, "study-source-quote");
            quote.append(element("blockquote", excerpt.text),
              action(Number.isFinite(excerpt.start) ? "定位原文 · " + stamp(excerpt.start) : "定位原文片段 " + id,
                () => jumpToSource(excerpt)));
            video.append(quote);
          }
          evidence.append(video);
        }
        row.append(evidence);
        list.append(row);
      }
      deck.append(list);
    }

    function changeCards(body, id) {
      const removing = id && !body;
      const path = "/cards" + (id ? "/" + id : "");
      const message = id ? "正在保存…" : body ? "正在制卡…" : "正在读取卡片…";
      return run("cards", message, current => api(current, path, body, removing ? "DELETE" : undefined),
        (current, result) => {
          if (result.review) {
            const card = current.cards.find(item => item.id === result.review.id);
            Object.assign(card, result.review, { due: false });
          } else {
            current.cards = result.cards;
            current.cardLimit = result.limit;
          }
          current.revealed = current.confirmRemove = null;
          current.cardIndex = 0;
          if (removing) return "卡片已移除。";
          current.browseCards = false;
          if (result.review) return "下次复习在 " + result.review.days + " 天后。";
          if (!body) return "";
          if (body.source === "keyword") current.keyword = "";
          return "新增 " + result.added + " 张" + (result.skipped ? "，跳过重复 " + result.skipped + " 张" : "")
            + (result.full ? "。已达上限，剩余片段未导入。" : "。");
        });
    }

    function renderCardTools(current, disabled) {
      const form = element("form", null, "study-controls");
      const keyword = element("input", null, "form-input");
      keyword.placeholder = "输入原文中的词，如「文件指纹」";
      keyword.setAttribute("aria-label", "挖空关键词");
      keyword.value = current.keyword || "";
      keyword.required = true;
      keyword.maxLength = 80;
      keyword.disabled = disabled;
      keyword.addEventListener("input", () => { current.keyword = keyword.value; });
      const submit = element("button", "关键词挖空", "mini-btn study-primary");
      submit.type = "submit";
      submit.disabled = disabled;
      form.addEventListener("submit", event => {
        event.preventDefault();
        void changeCards({ source: "keyword", keyword: keyword.value });
      });
      const ai = action(current.data.mock ? "生成示例题" : "AI 出题",
        () => changeCards({ source: "ai" }), disabled);
      form.append(keyword, submit, ai, action("去双语字幕制卡",
        () => tabs.find(tab => tab.dataset.studyView === "translation").click(), disabled));
      const note = current.cards.length >= current.cardLimit ? "已达卡片上限，移除后可继续制卡。"
        : current.data.mock ? "示例题使用原文片段，不调用模型。"
        : "挖空和导入已译片段不调用模型。AI 出题会将原文节选发给当前模型，最多生成 10 道题。";
      deck.append(form, element("p", note, "study-note"));
    }

    function renderCards(current) {
      const { cards, browseCards } = current;
      const busy = current.busy.has("cards");
      const refresh = action("刷新卡片", () => changeCards(), busy);
      if (!cards) {
        heading("复习卡片", "", refresh);
        return;
      }
      const due = cards.filter(card => card.due).sort((a, b) => a.next_review - b.next_review);
      const actions = [refresh];
      if (cards.length) {
        const download = element("a", "导出 Anki", "download-link");
        download.download = "";
        download.href = current.url + "/cards/download";
        actions.push(action(browseCards ? "回到复习" : "浏览全部", () => {
          current.browseCards = !browseCards;
          current.cardIndex = 0;
          current.revealed = current.confirmRemove = null;
          render();
        }, busy), download);
      }
      heading("复习卡片", "待复习 " + due.length + " 张 · 共 " + cards.length + " / " + current.cardLimit + " 张", ...actions);
      if (!current.data.has_text) {
        deck.append(element("p", "这份任务没有可制卡的原文。", "study-note"));
        return;
      }
      renderCardTools(current, busy || cards.length >= current.cardLimit);
      const queue = browseCards ? cards : due;
      const card = queue[current.cardIndex];
      const date = seconds => new Date(seconds * 1000).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });
      if (!card) {
        if (cards.length) deck.append(element("p", "本轮已完成。下次复习时间为 " +
          date(Math.min(...cards.map(item => item.next_review))) + "。", "study-review"));
        return;
      }
      const box = element("article", null, "study-review");
      const source = { keyword: "关键词挖空", translation: "双语字幕", ai: current.data.mock ? "示例题" : "AI 问答" }[card.source];
      box.append(element("span", source + (browseCards ? " · " + (current.cardIndex + 1) + " / " + cards.length : "")
        + (card.due ? "" : " · 下次复习 " + date(card.next_review)), "study-note"),
        element("p", card.front, "study-review-question"));
      const row = controls();
      if (current.revealed === card.id) {
        box.append(element("p", card.back, "study-review-answer"));
        const origin = element("div", null, "study-review-source");
        origin.append(timelineLink(card.block));
        if (card.block.text !== card.front && card.block.text !== card.back) origin.append("  " + card.block.text);
        box.append(origin);
        if (!browseCards) {
          for (const [grade, label] of [["again", "忘了"], ["hard", "吃力"], ["good", "记得"], ["easy", "轻松"]]) {
            row.append(action(label, () => changeCards({ grade }, card.id), busy));
          }
        }
      } else {
        const reveal = action("显示答案", () => { current.revealed = card.id; render(); }, busy);
        reveal.classList.add("study-primary");
        row.append(reveal);
      }
      if (browseCards) {
        const move = delta => {
          current.cardIndex += delta;
          current.revealed = current.confirmRemove = null;
          render();
        };
        row.append(action("上一张", () => move(-1), busy || !current.cardIndex),
          action("下一张", () => move(1), busy || current.cardIndex === cards.length - 1));
      }
      if (current.confirmRemove === card.id) {
        row.append(action("确认移除", () => changeCards(undefined, card.id), busy),
          action("取消", () => { current.confirmRemove = null; render(); }, busy));
      } else {
        row.append(action("移除", () => { current.confirmRemove = card.id; render(); }, busy));
      }
      box.append(row);
      deck.append(box);
    }

    const views = { chapters: renderChapters, frames: renderFrames, map: renderMap, cards: renderCards,
      translation: renderTranslation, comments: renderComments };

    function render() {
      const oldFocus = document.activeElement;
      const focusInDeck = deck.contains(oldFocus);
      const focusName = focusInDeck && (oldFocus.getAttribute("aria-label") || oldFocus.textContent);
      const focusFrame = focusInDeck && oldFocus.closest("[data-frame-id]")?.dataset.frameId;
      deck.replaceChildren();
      for (const tab of tabs) {
        const selected = tab.dataset.studyView === active;
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        if (selected) workspace.setAttribute("aria-labelledby", tab.id);
      }
      updateStatus();
      exportLink.hidden = !scope?.data;
      overview.textContent = "";
      if (!scope) return;
      if (scope.data) {
        const { chapter_guide: guide, frames, mock } = scope.data;
        overview.textContent = [guide.length ? guide.length + " 节" : "",
          frames.length ? frames.length + " 张截图" : "", mock ? "示例任务" : ""].filter(Boolean).join(" · ");
        views[active](scope);
      } else if (!scope.busy.has("load")) {
        deck.append(action("读取学习资料", async () => { await loadSummary(); loadActiveView(); }));
      }
      if (focusInDeck) {
        const control = Array.from(deck.querySelectorAll("button, select, input, textarea, a[href]"))
          .find((item) => !item.disabled && (item.getAttribute("aria-label") || item.textContent) === focusName
            && (!focusFrame || item.closest("[data-frame-id]")?.dataset.frameId === focusFrame));
        (control || workspace).focus({ preventScroll: true });
      }
    }

    function loadActiveView() {
      if (!scope?.data) return;
      if (active === "chapters") maybeAutoChapters(scope);
      if (active === "cards") void changeCards();
      if (active === "translation") {
        if (!scope.busy.has("translation")) {
          if (!scope.translation) void loadTranslation(1, "auto");
          else if (scope.translation.remaining > 0 && !isTranslationPaused(scope, scope.language)
                   && !translationFailures.has(translationFailKey(scope, scope.language, scope.translation.page))) {
            void loadTranslation(scope.translation.page, "auto");
          }
        }
      }
      if (active === "frames") {
        const key = studyKey(scope);
        if (scope.data.can_capture && scope.data.video_ready && !scope.data.frames.length && !autoFramesAttempted.has(key)) {
          void extractAutoFrames(scope, { allowDownload: false });
        }
      }
      if (active === "comments" && !scope.data.comment_report && !scope.commentSource) void loadCommentSource();
    }

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && scope?.mapFullscreen) {
        scope.mapFullscreen = false;
        if (active === "map") render();
      }
    });

    for (const tab of tabs) {
      tab.addEventListener("click", () => {
        if (scope?.frameVideo && tab.dataset.studyView !== "frames") scope.frameVideo.pause();
        if (scope?.mapFullscreen && tab.dataset.studyView !== "map") scope.mapFullscreen = false;
        active = tab.dataset.studyView;
        render();
        loadActiveView();
      });
      tab.addEventListener("keydown", (event) => {
        const index = tabs.indexOf(tab);
        const next = { ArrowLeft: (index - 1 + tabs.length) % tabs.length, ArrowRight: (index + 1) % tabs.length,
          Home: 0, End: tabs.length - 1 }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        tabs[next].focus();
        tabs[next].click();
      });
    }
    panel.addEventListener("toggle", async () => {
      if (!panel.open) {
        scope?.frameVideo?.pause();
        if (scope?.mapFullscreen) scope.mapFullscreen = false;
        return;
      }
      const current = scope;
      await loadSummary();
      if (scope === current && panel.open) loadActiveView();
    });

    function showTask(task) {
      const id = task?.status === "succeeded" && task.result ? task.task_id : null;
      if (id && scope?.task.task_id === id) return;
      scope?.frameVideo?.pause();
      scope?.controller.abort();
      scope = id ? { task, url: "/tasks/" + encodeURIComponent(id) + "/study",
        controller: new AbortController(), busy: new Set(), messages: new Map(), data: null,
        language: "en", translation: null, translationPaused: false, stopTranslation: false,
        translating: false, translationRevision: 0, captureTime: "", captureNote: "",
        manualCaptureOpen: false, mapMode: "chart", mapFullscreen: false } : null;
      panel.hidden = !scope;
      panel.open = false;
      exportLink.href = id ? scope.url + "/obsidian" : "#";
      active = "chapters";
      render();
    }

    function focus() {
      if (!scope) return;
      panel.open = true;
      const target = scope.sourceTrigger?.isConnected ? scope.sourceTrigger : tabs.find((tab) => tab.dataset.studyView === active);
      target?.focus({ preventScroll: true });
      target?.scrollIntoView({ block: "center" });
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

    return { showTask, clearSearch, focus };
  }

  const api = { mindMapTree, hasStructuredTree, chapterMap, frameSeconds, mapMarkdown, bilibiliTimeLink, bilibiliCommentLink, commentCenterLink, mount };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VideoStudy = api;
})(typeof window !== "undefined" ? window : globalThis);
