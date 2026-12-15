(function (root) {
  "use strict";

  const THEMES = {
    light: {
      bg: "#FAF8F4",
      card: "#FFFFFF",
      border: "#E6E1D6",
      title: "#14221E",
      text: "#2B3A35",
      muted: "#6B7974",
      accent: "#1F6E5C",
      accentSoft: "#EAF4F0",
      gold: "#B88435",
      goldSoft: "#FBF4E6",
      watermark: "rgba(31, 110, 92, 0.048)",
      footerBg: "#F3EFE6",
    },
    dark: {
      bg: "#0D1513",
      card: "#14201D",
      border: "#263933",
      title: "#F2EFE9",
      text: "#D6DFDC",
      muted: "#8FA39C",
      accent: "#4BB89B",
      accentSoft: "rgba(75, 184, 155, 0.14)",
      gold: "#DFB062",
      goldSoft: "rgba(223, 176, 98, 0.14)",
      watermark: "rgba(242, 239, 233, 0.045)",
      footerBg: "#101A17",
    },
  };

  function sanitizeSensitive(text) {
    return String(text || "")
      .replace(/\b(?:sk|rk|pk)-[A-Za-z0-9_-]{12,}\b/g, "[已脱敏]")
      .replace(/((?:[?&]|(?<![A-Za-z0-9_]))(?:task_id|xsec_token|access_token|auth_token|token|api_key|secret|auth|signature|sig|cookie)=)[^&\s)'"）]+/gi, "$1[已脱敏]")
      .replace(/(?:[A-Za-z]:\\|\/(?:tmp|var|opt|home|Users)\/)[^\s"'<>）)]+/g, "[本地路径]");
  }

  function stripInline(text) {
    return sanitizeSensitive(
      String(text || "")
        .replace(/\[([^\]]+)\]\((?:https?:\/\/|\/|#)[^)\s]+\)/g, "$1")
        .replace(/`([^`\n]+)`/g, "$1")
        .replace(/\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*/g, "$1")
        .replace(/(^|[^A-Za-z0-9_])__([^\s_](?:[^_]*?[^\s_])?)__(?![A-Za-z0-9_])/g,
          (match, prefix, inner) => (/^[A-Za-z0-9_]+$/.test(inner) ? match : prefix + inner))
        .replace(/\s+/g, " ")
        .trim(),
    );
  }

  function parseMarkdownBlocks(markdown, { compact = false } = {}) {
    const blocks = [];
    let fence = false;
    for (const rawLine of String(markdown || "").split(/\r?\n/)) {
      const trimmed = rawLine.trim();
      if (/^(`{3,}|~{3,})/.test(trimmed)) {
        fence = !fence;
        continue;
      }
      if (fence || !trimmed) continue;
      if (/^[-*_]{3,}$/.test(trimmed)) continue;
      const heading = trimmed.match(/^(#{1,4})\s+(.+)/);
      if (heading) {
        const text = stripInline(heading[2]);
        if (text) blocks.push({ kind: "heading", level: heading[1].length, text });
        continue;
      }
      const bullet = trimmed.match(/^(?:[-*+]|\d+\.)\s+(.+)/);
      if (bullet) {
        const text = stripInline(bullet[1]);
        if (text) blocks.push({ kind: "bullet", text });
        continue;
      }
      const quote = trimmed.match(/^>\s*(.+)/);
      if (quote) {
        const text = stripInline(quote[1]);
        if (text) blocks.push({ kind: "quote", text });
        continue;
      }
      const text = stripInline(trimmed);
      if (text) blocks.push({ kind: "paragraph", text });
    }
    if (!compact) return blocks;
    const picked = [];
    let chars = 0;
    for (const block of blocks) {
      if (picked.length >= 16 || chars >= 780) break;
      picked.push(block);
      chars += block.text.length;
    }
    return picked;
  }

  function wrapByWidth(text, maxWidth, measure) {
    const lines = [];
    let current = "";
    for (const ch of Array.from(String(text || ""))) {
      const next = current + ch;
      if (current && measure(next) > maxWidth) {
        lines.push(current.trimEnd());
        current = ch === " " ? "" : ch;
      } else {
        current = next;
      }
    }
    if (current.trim()) lines.push(current.trimEnd());
    return lines.length ? lines : [""];
  }

  function buildCardPages(blocks, {
    width = 880,
    paddingX = 60,
    maxPageBodyHeight = 2500,
    maxPages = 12,
    measure,
  }) {
    const contentWidth = width - paddingX * 2;
    const measured = [];
    for (const block of blocks) {
      const isHeading = block.kind === "heading";
      const isBullet = block.kind === "bullet";
      const indent = isBullet ? 26 : block.kind === "quote" ? 20 : 0;
      const fontSize = isHeading ? (block.level <= 2 ? 23 : 20) : 18;
      const lineHeight = isHeading ? 33 : 31;
      const spaceBefore = isHeading ? 20 : 8;
      const spaceAfter = isHeading ? 8 : 10;
      const lines = wrapByWidth(block.text, contentWidth - indent, (t) => measure(t, fontSize, isHeading));
      const height = spaceBefore + lines.length * lineHeight + spaceAfter;
      measured.push({ ...block, indent, fontSize, lineHeight, spaceBefore, spaceAfter, lines, height });
    }
    const pages = [];
    let current = [];
    let currentHeight = 0;
    let truncated = false;

    const flushPage = () => {
      if (current.length) {
        pages.push({ items: current, bodyHeight: currentHeight });
        current = [];
        currentHeight = 0;
      }
    };

    for (const item of measured) {
      const remainingLines = item.lines.slice();
      let isFirstSlice = true;
      while (remainingLines.length) {
        if (pages.length >= maxPages) {
          truncated = true;
          break;
        }
        const sliceBefore = isFirstSlice ? item.spaceBefore : 4;
        const minNeeded = sliceBefore + item.lineHeight + item.spaceAfter;
        if (current.length && currentHeight + minNeeded > maxPageBodyHeight) {
          flushPage();
          if (pages.length >= maxPages) {
            truncated = true;
            break;
          }
        }
        const available = maxPageBodyHeight - currentHeight;
        const maxLines = Math.max(1, Math.floor((available - sliceBefore - item.spaceAfter) / item.lineHeight));
        const chunkLines = remainingLines.splice(0, maxLines);
        const isLastSlice = remainingLines.length === 0;
        const sliceAfter = isLastSlice ? item.spaceAfter : 4;
        const sliceHeight = sliceBefore + chunkLines.length * item.lineHeight + sliceAfter;
        current.push({
          ...item,
          kind: isFirstSlice ? item.kind : (item.kind === "bullet" ? "paragraph" : item.kind),
          continuation: !isFirstSlice,
          spaceBefore: sliceBefore,
          spaceAfter: sliceAfter,
          lines: chunkLines,
          height: sliceHeight,
        });
        currentHeight += sliceHeight;
        isFirstSlice = false;
        if (!isLastSlice) flushPage();
      }
      if (truncated) break;
    }
    if (current.length && pages.length < maxPages) {
      flushPage();
    } else if (current.length && pages.length >= maxPages) {
      truncated = true;
    }
    if (!pages.length) {
      pages.push({ items: [], bodyHeight: 120 });
    }
    if (truncated && pages.length) {
      const notice = {
        kind: "quote",
        indent: 20,
        fontSize: 16,
        lineHeight: 26,
        spaceBefore: 12,
        spaceAfter: 8,
        lines: [`内容超长，已自动分页展示前 ${maxPages} 页；完整分析请返回工作台查看或导出 Markdown。`],
        height: 46,
      };
      const last = pages[pages.length - 1];
      last.items.push(notice);
      last.bodyHeight += notice.height;
    }
    pages.truncated = truncated;
    return pages;
  }

  function drawRoundedRect(ctx, x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
  }

  function renderPageCanvas({
    title,
    platform,
    modeLabel,
    dateLabel,
    siteUrl,
    author = "Ynchen",
    projectName = "VideoInsight Agent",
    page,
    pageIndex,
    pageCount,
    themeName = "light",
  }) {
    const palette = THEMES[themeName] || THEMES.light;
    const width = 880;
    const outerPad = 32;
    const cardPadX = 48;
    const dpr = 2;
    const fontFamily = '"PingFang SC", "Microsoft YaHei", "Noto Sans SC", system-ui, -apple-system, sans-serif';

    const probeCanvas = document.createElement("canvas");
    const probeCtx = probeCanvas.getContext("2d");
    const measure = (text, size, bold) => {
      probeCtx.font = `${bold ? 700 : 400} ${size}px ${fontFamily}`;
      return probeCtx.measureText(text).width;
    };

    const titleLines = wrapByWidth(title || "视频内容分析", width - outerPad * 2 - cardPadX * 2, (t) => measure(t, 30, true)).slice(0, 4);
    const headerHeight = 84 + titleLines.length * 42 + 28;
    const footerHeight = 104;
    const cardHeight = headerHeight + page.bodyHeight + 36 + footerHeight;
    const totalHeight = Math.min(4096, cardHeight + outerPad * 2);

    const canvas = document.createElement("canvas");
    canvas.width = width * dpr;
    canvas.height = totalHeight * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);

    // Outer background
    ctx.fillStyle = palette.bg;
    ctx.fillRect(0, 0, width, totalHeight);

    // Main card container
    const cardX = outerPad;
    const cardY = outerPad;
    const cardW = width - outerPad * 2;
    const cardH = totalHeight - outerPad * 2;
    drawRoundedRect(ctx, cardX, cardY, cardW, cardH, 20);
    ctx.fillStyle = palette.card;
    ctx.fill();
    ctx.strokeStyle = palette.border;
    ctx.lineWidth = 1.5;
    ctx.stroke();

    // Subtle diagonal tiled watermark clipped inside the card
    ctx.save();
    drawRoundedRect(ctx, cardX, cardY, cardW, cardH, 20);
    ctx.clip();
    ctx.fillStyle = palette.watermark;
    ctx.font = `600 17px ${fontFamily}`;
    ctx.translate(width / 2, totalHeight / 2);
    ctx.rotate(-Math.PI / 7);
    const wmText = `${projectName}  ·  by ${author}`;
    for (let y = -totalHeight; y <= totalHeight; y += 170) {
      for (let x = -width; x <= width; x += 340) {
        ctx.fillText(wmText, x, y);
      }
    }
    ctx.restore();

    // Top accent bar
    ctx.save();
    drawRoundedRect(ctx, cardX, cardY, cardW, 7, 4);
    ctx.fillStyle = palette.accent;
    ctx.fill();
    ctx.restore();

    // Top brand & metadata pills
    let cursorY = cardY + 42;
    const leftX = cardX + cardPadX;
    ctx.font = `700 15px ${fontFamily}`;
    ctx.fillStyle = palette.accent;
    ctx.fillText(projectName.toUpperCase(), leftX, cursorY);

    const badges = [platform, modeLabel, dateLabel, pageCount > 1 ? `第 ${pageIndex + 1} / ${pageCount} 页` : ""].filter(Boolean);
    let badgeX = cardX + cardW - cardPadX;
    ctx.font = `500 13px ${fontFamily}`;
    for (let i = badges.length - 1; i >= 0; i--) {
      const label = badges[i];
      const bw = ctx.measureText(label).width + 20;
      badgeX -= bw;
      drawRoundedRect(ctx, badgeX, cursorY - 17, bw, 25, 12);
      ctx.fillStyle = i === 0 ? palette.accentSoft : palette.goldSoft;
      ctx.fill();
      ctx.fillStyle = i === 0 ? palette.accent : palette.gold;
      ctx.fillText(label, badgeX + 10, cursorY);
      badgeX -= 8;
    }

    // Title
    cursorY += 44;
    ctx.font = `700 30px ${fontFamily}`;
    ctx.fillStyle = palette.title;
    for (const line of titleLines) {
      ctx.fillText(line, leftX, cursorY);
      cursorY += 42;
    }

    // Divider
    cursorY += 4;
    ctx.strokeStyle = palette.border;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(leftX, cursorY);
    ctx.lineTo(cardX + cardW - cardPadX, cursorY);
    ctx.stroke();
    cursorY += 22;

    // Body blocks
    for (const item of page.items) {
      cursorY += item.spaceBefore;
      if (item.kind === "heading") {
        drawRoundedRect(ctx, leftX, cursorY - 19, 4, 22, 2);
        ctx.fillStyle = palette.accent;
        ctx.fill();
        ctx.font = `700 ${item.fontSize}px ${fontFamily}`;
        ctx.fillStyle = palette.title;
        for (const line of item.lines) {
          ctx.fillText(line, leftX + 14, cursorY);
          cursorY += item.lineHeight;
        }
      } else if (item.kind === "bullet") {
        ctx.beginPath();
        ctx.arc(leftX + 8, cursorY - 6, 3.5, 0, Math.PI * 2);
        ctx.fillStyle = palette.gold;
        ctx.fill();
        ctx.font = `400 ${item.fontSize}px ${fontFamily}`;
        ctx.fillStyle = palette.text;
        for (const line of item.lines) {
          ctx.fillText(line, leftX + item.indent, cursorY);
          cursorY += item.lineHeight;
        }
      } else if (item.kind === "quote") {
        const qHeight = item.lines.length * item.lineHeight;
        drawRoundedRect(ctx, leftX, cursorY - 20, 3, qHeight - 4, 2);
        ctx.fillStyle = palette.border;
        ctx.fill();
        ctx.font = `400 ${item.fontSize}px ${fontFamily}`;
        ctx.fillStyle = palette.muted;
        for (const line of item.lines) {
          ctx.fillText(line, leftX + item.indent, cursorY);
          cursorY += item.lineHeight;
        }
      } else {
        ctx.font = `400 ${item.fontSize}px ${fontFamily}`;
        ctx.fillStyle = palette.text;
        const textX = leftX + (item.continuation ? item.indent : 0);
        for (const line of item.lines) {
          ctx.fillText(line, textX, cursorY);
          cursorY += item.lineHeight;
        }
      }
      cursorY += item.spaceAfter;
    }

    // Branded Watermark Footer
    const footerY = cardY + cardH - footerHeight;
    ctx.save();
    drawRoundedRect(ctx, cardX, cardY, cardW, cardH, 20);
    ctx.clip();
    ctx.fillStyle = palette.footerBg;
    ctx.fillRect(cardX, footerY, cardW, footerHeight);
    ctx.strokeStyle = palette.border;
    ctx.beginPath();
    ctx.moveTo(cardX, footerY);
    ctx.lineTo(cardX + cardW, footerY);
    ctx.stroke();

    ctx.font = `700 17px ${fontFamily}`;
    ctx.fillStyle = palette.accent;
    ctx.fillText(projectName, leftX, footerY + 38);

    ctx.font = `400 14px ${fontFamily}`;
    ctx.fillStyle = palette.muted;
    ctx.fillText(`AI 视频阅读与分析工作台 · ${siteUrl}`, leftX, footerY + 68);

    ctx.font = `600 15px ${fontFamily}`;
    ctx.fillStyle = palette.gold;
    const authorLabel = `Author · ${author}`;
    const aw = ctx.measureText(authorLabel).width;
    ctx.fillText(authorLabel, cardX + cardW - cardPadX - aw, footerY + 48);

    ctx.font = `400 12.5px ${fontFamily}`;
    ctx.fillStyle = palette.muted;
    const subMark = pageCount > 1 ? `Page ${pageIndex + 1}/${pageCount} · Generated by VideoInsight` : "Generated by VideoInsight";
    const sw = ctx.measureText(subMark).width;
    ctx.fillText(subMark, cardX + cardW - cardPadX - sw, footerY + 72);
    ctx.restore();

    return canvas;
  }

  function mount({ document, getTask, getPlatformName, getModeName }) {
    const dialog = document.getElementById("shareCardDialog");
    if (!dialog) return null;
    const preview = document.getElementById("shareCardPreview");
    const status = document.getElementById("shareCardStatus");
    const themeSelect = document.getElementById("shareCardTheme");
    const scopeSelect = document.getElementById("shareCardScope");
    const downloadBtn = document.getElementById("shareCardDownload");
    const copyBtn = document.getElementById("shareCardCopy");
    const closeBtn = document.getElementById("shareCardClose");
    const siteHint = document.getElementById("shareCardSiteHint");

    let currentBlobs = [];
    let objectUrls = [];
    let currentTitle = "VideoInsight-分析卡片";
    let renderEpoch = 0;

    function revokeUrls() {
      for (const url of objectUrls) URL.revokeObjectURL(url);
      objectUrls = [];
      currentBlobs = [];
    }

    async function renderPreview() {
      const epoch = ++renderEpoch;
      revokeUrls();
      preview.replaceChildren();
      downloadBtn.disabled = true;
      copyBtn.disabled = true;
      const task = getTask();
      if (!task?.result) {
        status.textContent = "当前任务还没有可分享的分析内容。";
        return;
      }
      const rawText = (task.result.output || task.result.transcript || "").trim();
      if (!rawText) {
        status.textContent = "没有可生成截图的正文内容。";
        return;
      }
      const title = sanitizeSensitive((task.result.title || task.result.media?.title || task.request?.label || "视频分析总结").trim());
      currentTitle = title.replace(/[\\/:*?"<>|]+/g, "_").slice(0, 48) || "VideoInsight";
      const compact = scopeSelect.value === "compact";
      const themeName = themeSelect.value || "light";
      const siteUrl = window.location.origin;
      if (siteHint) siteHint.textContent = `底部水印将包含：VideoInsight Agent · ${siteUrl} · Author: Ynchen`;

      const blocks = parseMarkdownBlocks(rawText, { compact });
      const probe = document.createElement("canvas").getContext("2d");
      const fontFamily = '"PingFang SC", "Microsoft YaHei", "Noto Sans SC", system-ui, -apple-system, sans-serif';
      const pages = buildCardPages(blocks, {
        width: 880,
        paddingX: 80,
        maxPageBodyHeight: 2450,
        measure: (text, size, bold) => {
          probe.font = `${bold ? 700 : 400} ${size}px ${fontFamily}`;
          return probe.measureText(text).width;
        },
      });
      const created = task.created_at ? new Date(task.created_at) : new Date();
      const dateLabel = Number.isNaN(created.valueOf()) ? "" : created.toLocaleDateString("zh-CN");
      const platform = getPlatformName ? getPlatformName(task) : "";
      const modeLabel = getModeName ? getModeName(task.request?.mode) : "AI 总结";

      status.textContent = pages.length > 1
        ? `内容较长，已自动分页生成 ${pages.length} 张高清分享图（2× Retina）${pages.truncated ? "（已截断超长部分）" : ""}。`
        : "已生成高清分享图（2× Retina），可直接下载或复制发送给朋友。";

      for (let i = 0; i < pages.length; i++) {
        if (epoch !== renderEpoch) return;
        const canvas = renderPageCanvas({
          title,
          platform,
          modeLabel,
          dateLabel,
          siteUrl,
          author: "Ynchen",
          projectName: "VideoInsight Agent",
          page: pages[i],
          pageIndex: i,
          pageCount: pages.length,
          themeName,
        });
        const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
        if (epoch !== renderEpoch) return;
        if (!blob) continue;
        currentBlobs.push(blob);
        const url = URL.createObjectURL(blob);
        objectUrls.push(url);
        const img = document.createElement("img");
        img.src = url;
        img.alt = `${title} 分享图 ${i + 1}`;
        img.className = "share-card-image";
        preview.append(img);
      }
      if (epoch !== renderEpoch) return;
      downloadBtn.disabled = !currentBlobs.length;
      copyBtn.disabled = !currentBlobs.length;
    }

    themeSelect?.addEventListener("change", () => { void renderPreview(); });
    scopeSelect?.addEventListener("change", () => { void renderPreview(); });
    closeBtn?.addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => {
      renderEpoch += 1;
      revokeUrls();
    });

    downloadBtn?.addEventListener("click", () => {
      currentBlobs.forEach((blob, idx) => {
        const link = document.createElement("a");
        const url = objectUrls[idx] || URL.createObjectURL(blob);
        link.href = url;
        const suffix = currentBlobs.length > 1 ? `-p${idx + 1}` : "";
        link.download = `VideoInsight-${currentTitle}${suffix}.png`;
        document.body.append(link);
        link.click();
        link.remove();
      });
      status.textContent = currentBlobs.length > 1 ? `已下载全部 ${currentBlobs.length} 张 PNG 分享图。` : "分享图已下载。";
    });

    copyBtn?.addEventListener("click", async () => {
      if (!currentBlobs.length) return;
      try {
        if (!navigator.clipboard?.write || typeof ClipboardItem === "undefined") {
          throw new Error("当前浏览器环境不支持图片剪贴板写入，请点击「下载 PNG」。");
        }
        await navigator.clipboard.write([new ClipboardItem({ "image/png": currentBlobs[0] })]);
        status.textContent = currentBlobs.length > 1
          ? "已复制第 1 页图片到剪贴板，多页建议点击「下载 PNG」。"
          : "图片已复制到剪贴板，可直接粘贴发给朋友。";
      } catch (error) {
        status.textContent = error?.message || "复制图片失败（部分浏览器需可信 HTTPS），请点击「下载 PNG」。";
      }
    });

    return {
      open() {
        const currentTheme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
        if (themeSelect) themeSelect.value = currentTheme;
        if (typeof dialog.showModal === "function") dialog.showModal();
        else dialog.setAttribute("open", "");
        void renderPreview().catch((err) => {
          status.textContent = "生成分享图失败：" + (err?.message || err);
        });
      },
    };
  }

  const api = { parseMarkdownBlocks, buildCardPages, stripInline, mount };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VideoShareCard = api;
})(typeof window !== "undefined" ? window : globalThis);
