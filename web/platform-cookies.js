((root) => {
  "use strict";

  const endpoint = "/cookies/platforms";
  const helperEndpoint = "/cookies/helper";
  const statusLabels = {
    missing: "未授权",
    unverified: "待验证",
    pending_sync: "待同步",
    active: "已授权",
    expired: "已过期",
    revoked: "已清除",
  };
  const busyLabels = {
    verify: "验证中…",
    clear: "清除中…",
    sync: "同步中…",
    popup: "弹窗登录中…",
    helper: "助手登录中…",
  };

  function isWindowsDesktop(nav = root.navigator) {
    if (!nav) return false;
    const platform = nav.userAgentData?.platform || nav.platform || "";
    const ua = nav.userAgent || "";
    return /Win/i.test(platform) && !/Android|iPhone|iPad/i.test(ua);
  }

  function metadata(value, platform) {
    if (value?.platform !== platform || !Object.hasOwn(statusLabels, value.status)) return null;
    return {
      status: value.status,
      verifiedAt: Number.isFinite(value.verified_at) ? value.verified_at : null,
      expiresAt: Number.isFinite(value.expires_at) ? value.expires_at : null,
      syncPending: value.sync_pending === true || value.status === "pending_sync",
    };
  }

  function dateLabel(timestamp, label) {
    if (!timestamp) return "";
    const time = new Date(timestamp * 1000);
    if (Number.isNaN(time.getTime())) return "";
    return `${label} ${time.toLocaleString("zh-CN", {dateStyle: "short", timeStyle: "short"})}`;
  }

  function requestError(error) {
    // Server detail classifies the error. The page only displays fixed messages.
    const detail = error?.message || "";
    switch (error?.status) {
      case 400:
        return /域名|不属于/.test(detail) ? "粘贴的内容不属于此平台，请确认对应官网后重新导出。" : "格式有误，请粘贴 Cookie-Editor 导出的 Netscape 文本。";
      case 401:
        return "VideoInsight 登录已失效，请重新登录。";
      case 403:
        return "请通过本站的 HTTPS 地址打开授权页后再试。";
      case 409:
        return "授权状态已变化，请刷新状态后重试。";
      case 413:
        return "导出内容过长，请在对应平台页面重新导出。";
      case 422:
        return /过期/.test(detail) ? "这份授权已过期，请重新登录平台后导出。" : "平台未确认登录，请确认本人账号已登录后重新导出。";
      case 429:
        return /风控|限制了本次登录验证/.test(detail) ? "平台风控暂时限制验证，请稍后重试。" : "请求过于频繁，请稍后重试。";
      case 503:
        if (!/网络|超时|连接/.test(detail)) return "该平台的验证服务暂不可用，请稍后重试。";
        return "连接平台时遇到网络问题，请稍后重试。";
      default:
        return "请求失败或超时，请检查网络后重试。";
    }
  }

  function renderFeedback(element, text, isError = false) {
    if (!element) return;
    element.textContent = text;
    element.dataset.kind = isError ? "error" : "";
  }

  function mount({
    panel,
    request,
    sidebarBadge,
    onActive,
    location = root.location,
    navigator = root.navigator,
    schedule = root.setTimeout,
    unschedule = root.clearTimeout,
  }) {
    const refreshButton = panel.querySelector("[data-cookie-refresh]");
    const refreshFeedback = panel.querySelector("[data-cookie-refresh-feedback]");
    const httpsNotice = panel.querySelector("[data-cookie-https-notice]");
    const grid = panel.querySelector(".platform-cookie-grid");
    const popupBanner = panel.querySelector("[data-cookie-popup-banner]");
    const popupBannerText = panel.querySelector("[data-cookie-popup-banner-text]");
    const helperDownload = panel.querySelector("[data-cookie-helper-download]");
    const manualGuide = panel.querySelector("[data-cookie-manual-guide]");
    const secure = location?.protocol === "https:";
    const windowsDesktop = isWindowsDesktop(navigator);

    httpsNotice.hidden = secure;
    grid.hidden = !secure;
    refreshButton.hidden = !secure;

    const cards = Array.from(panel.querySelectorAll("[data-cookie-platform]"), form => ({
      form,
      platform: form.dataset.cookiePlatform,
      input: form.querySelector("textarea"),
      submit: form.querySelector("[data-cookie-submit]"),
      clear: form.querySelector("[data-cookie-clear]"),
      sync: form.querySelector("[data-cookie-sync]"),
      status: form.querySelector("[data-cookie-status]"),
      dates: form.querySelector("[data-cookie-metadata]"),
      feedback: form.querySelector("[data-cookie-feedback]"),
      popupStart: form.querySelector("[data-cookie-popup-start]"),
      popupFinish: form.querySelector("[data-cookie-popup-finish]"),
      popupReopen: form.querySelector("[data-cookie-popup-reopen]"),
      popupCancel: form.querySelector("[data-cookie-popup-cancel]"),
      manualDetails: form.querySelector("[data-cookie-manual]"),
      version: 0,
      credential: null,
      operation: null,
      controller: null,
      popupSessionId: null,
      popupStage: null,
      popupTimer: null,
      helperLaunchUrl: null,
      helperStartedAt: 0,
    }));

    let enabled = false;
    let refreshing = null;
    let loaded = false;
    let httpsUrl = null;
    let popupConfig = null;
    let popupMode = "none"; // "local" | "helper" | "none"

    function anyPopupActive() {
      return cards.some(card => card.operation === "popup" || card.operation === "helper");
    }

    function stopCardTimer(card) {
      if (card.popupTimer !== null) {
        unschedule(card.popupTimer);
        card.popupTimer = null;
      }
    }

    function computePopupMode(config) {
      if (!config) return "none";
      if (config.local_available) return "local";
      if (config.helper_available && windowsDesktop) return "helper";
      return "none";
    }

    function renderPopupBanner() {
      if (!popupBanner || !popupBannerText) return;
      if (!secure || !enabled || !popupConfig) {
        popupBanner.hidden = true;
        return;
      }
      if (popupMode === "local") {
        const browserName = popupConfig.browser_name || "Edge / Chrome";
        popupBannerText.textContent =
          `本机直连弹窗登录已就绪（${browserName}）：点击下方任意平台的「弹窗登录」，在弹出的普通浏览器窗口完成登录后关闭窗口，或点「我已登录，读取授权」，系统会自动验证并加密保存。`;
        if (helperDownload) helperDownload.hidden = true;
        popupBanner.hidden = false;
      } else if (popupMode === "helper") {
        popupBannerText.textContent =
          "云端一键弹窗登录（Windows）：首次使用请先下载并双击安装本地登录助手（无需管理员权限），之后直接点下方任意平台的「弹窗登录」即可唤起普通浏览器窗口安全回传授权。";
        if (helperDownload) {
          helperDownload.hidden = !popupConfig.helper_download_url;
          if (popupConfig.helper_download_url) helperDownload.href = popupConfig.helper_download_url;
        }
        popupBanner.hidden = false;
      } else {
        const reason = popupConfig.local_reason;
        if (reason && reason !== "remote") {
          popupBannerText.textContent = `当前环境无法直接弹窗登录（${reason}），请展开下方「手动粘贴 Netscape Cookie」完成授权。`;
          if (helperDownload) helperDownload.hidden = true;
          popupBanner.hidden = false;
        } else {
          popupBanner.hidden = true;
        }
      }
      const preferManual = popupMode === "none";
      if (manualGuide && loaded) manualGuide.open = preferManual;
      for (const card of cards) {
        if (card.manualDetails && !card.operation) {
          card.manualDetails.open = preferManual;
        }
      }
    }

    function renderCard(card) {
      const credential = card.credential;
      const status = credential?.status || "missing";
      const busy = Boolean(card.operation);
      const isPopup = card.operation === "popup";
      const isHelper = card.operation === "helper";
      const canPopup = popupMode === "local" || popupMode === "helper";

      card.status.dataset.status = busy ? "busy" : status;
      card.status.textContent = busy ? busyLabels[card.operation] : statusLabels[status];
      card.form.setAttribute("aria-busy", String(busy));
      card.input.disabled = card.submit.disabled = card.sync.disabled = !enabled || busy;
      card.input.placeholder = status === "active" ? "粘贴新文本以重新授权" : "在此粘贴 Netscape 导出文本";
      card.clear.disabled = !enabled || busy || status === "missing" || status === "revoked";
      card.sync.hidden = !credential?.syncPending;
      card.submit.textContent = card.operation === "verify" ? busyLabels.verify : "验证并保存";

      if (card.popupStart) {
        card.popupStart.hidden = !canPopup || isPopup || isHelper;
        card.popupStart.disabled = !enabled || busy || anyPopupActive();
        card.popupStart.textContent = status === "active" ? "重新弹窗登录" : "弹窗登录";
      }
      if (card.popupFinish) {
        const showFinish = isPopup && (card.popupStage === "starting" || card.popupStage === "waiting_login");
        card.popupFinish.hidden = !showFinish;
        card.popupFinish.disabled = !enabled || !showFinish;
      }
      if (card.popupReopen) {
        const showReopen = isHelper && Boolean(card.helperLaunchUrl);
        card.popupReopen.hidden = !showReopen;
        if (showReopen) card.popupReopen.href = card.helperLaunchUrl;
        else if (card.popupReopen.removeAttribute) card.popupReopen.removeAttribute("href");
      }
      if (card.popupCancel) {
        card.popupCancel.hidden = !(isPopup || isHelper);
        card.popupCancel.disabled = !enabled;
      }

      card.dates.textContent = [
        dateLabel(credential?.verifiedAt, "最近验证"),
        dateLabel(credential?.expiresAt, "到期"),
        credential?.syncPending && (status === "revoked" ? "撤销待同步" : "评论服务待同步"),
      ].filter(Boolean).join(" · ");
      card.dates.hidden = !card.dates.textContent;
    }

    function renderAllCards() {
      cards.forEach(renderCard);
    }

    function renderSidebar() {
      const active = cards.filter(card => card.credential?.status === "active").length;
      sidebarBadge.textContent = loaded ? `${active}/${cards.length} 已授权` : "待检查";
      sidebarBadge.className = `badge ${active === cards.length && active ? "badge-success" : "badge-muted"}`;
    }

    async function refresh() {
      if (!secure) {
        if (httpsUrl && location.hash === "#cookies") location.replace(httpsUrl);
        return;
      }
      if (!enabled) return;
      refreshing?.abort();
      const controller = new AbortController();
      refreshing = controller;
      const versions = cards.map(card => card.version);
      refreshButton.disabled = true;
      renderFeedback(refreshFeedback, "");
      try {
        const response = await request(endpoint, {signal: controller.signal, cache: "no-store"}, 8000);
        if (controller.signal.aborted) return;
        const rows = cards.map(card => metadata(response?.platforms?.find(row => row?.platform === card.platform), card.platform));
        if (rows.some(row => !row)) throw new Error("Invalid platform metadata");
        popupConfig = response?.popup_login || null;
        popupMode = computePopupMode(popupConfig);
        for (const [index, card] of cards.entries()) {
          if (card.operation || card.version !== versions[index]) continue;
          if (card.credential?.status !== rows[index].status || card.credential?.syncPending !== rows[index].syncPending) {
            renderFeedback(card.feedback, "");
          }
          card.credential = rows[index];
          renderCard(card);
        }
        loaded = true;
        renderPopupBanner();
        renderAllCards();
        renderSidebar();
      } catch (error) {
        if (!controller.signal.aborted) renderFeedback(refreshFeedback, "暂时无法刷新授权状态，请稍后重试。", true);
      } finally {
        if (refreshing === controller) {
          refreshing = null;
          refreshButton.disabled = !enabled;
        }
      }
    }

    function finishPopupOperation(card) {
      stopCardTimer(card);
      card.controller = null;
      card.operation = null;
      card.popupSessionId = null;
      card.popupStage = null;
      card.helperLaunchUrl = null;
      card.version++;
      renderAllCards();
      renderSidebar();
    }

    async function pollLocalPopup(card, expectedVersion, sessionId) {
      if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
      try {
        const result = await request(
          `${endpoint}/${card.platform}/popup/${encodeURIComponent(sessionId)}`,
          {cache: "no-store"},
          10000,
        );
        if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
        card.popupStage = result.status;
        if (result.completed && result.status === "confirmed") {
          const parsed = result.credential ? metadata(result.credential, card.platform) : null;
          if (parsed) {
            card.credential = parsed;
            loaded = true;
          }
          finishPopupOperation(card);
          renderFeedback(card.feedback, result.message || "弹窗登录成功，授权已验证并加密保存。");
          if (!parsed) await refresh();
          if ((parsed?.status || card.credential?.status) === "active") onActive?.(card.platform);
          return;
        }
        if (["failed", "cancelled", "expired"].includes(result.status)) {
          finishPopupOperation(card);
          renderFeedback(card.feedback, result.message || "弹窗登录未完成，请重试。", result.status !== "cancelled");
          return;
        }
        renderFeedback(card.feedback, result.message || "等待浏览器窗口完成登录…");
        renderCard(card);
        card.popupTimer = schedule(() => pollLocalPopup(card, expectedVersion, sessionId), 1200);
      } catch (error) {
        if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
        finishPopupOperation(card);
        renderFeedback(card.feedback, error?.message || "查询弹窗登录状态失败，请重试。", true);
      }
    }

    async function startLocalPopup(card) {
      card.operation = "popup";
      card.popupStage = "starting";
      card.version++;
      const expectedVersion = card.version;
      renderFeedback(card.feedback, "正在打开浏览器登录窗口…");
      renderAllCards();
      try {
        const result = await request(
          `${endpoint}/${card.platform}/popup/start`,
          {method: "POST", cache: "no-store"},
          15000,
        );
        if (!enabled || card.version !== expectedVersion) return;
        card.popupSessionId = result.session_id;
        card.popupStage = result.status || "starting";
        renderFeedback(card.feedback, result.message || "正在打开浏览器登录窗口…");
        renderCard(card);
        card.popupTimer = schedule(() => pollLocalPopup(card, expectedVersion, result.session_id), 1000);
      } catch (error) {
        if (card.version !== expectedVersion) return;
        finishPopupOperation(card);
        renderFeedback(card.feedback, error?.message || "无法启动弹窗登录，请重试。", true);
      }
    }

    function launchHelperUrl(value) {
      const parsed = new URL(value);
      const server = parsed.searchParams.get("server");
      if (parsed.protocol !== "videoinsight-login:" || parsed.hostname !== "authorize" || server !== location?.origin) {
        throw new Error("助手授权链接异常，已停止打开。");
      }
      if (typeof root.dispatchEvent === "function" && typeof root.CustomEvent === "function") {
        const event = new root.CustomEvent("videoinsight:helper-launch", {detail: {url: value}, cancelable: true});
        if (!root.dispatchEvent(event)) return;
      }
      location?.assign?.(value);
    }

    async function pollHelperPopup(card, expectedVersion, sessionId) {
      if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
      try {
        const result = await request(
          `${helperEndpoint}/${encodeURIComponent(sessionId)}/status`,
          {cache: "no-store"},
          10000,
        );
        if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
        if (result.completed && result.status === "confirmed") {
          finishPopupOperation(card);
          renderFeedback(card.feedback, "弹窗登录成功，正在刷新授权状态…");
          await refresh();
          if (card.credential?.status === "active") {
            renderFeedback(card.feedback, "验证通过，授权已加密保存。");
            onActive?.(card.platform);
          } else if (card.credential?.syncPending) {
            renderFeedback(card.feedback, "已验证并保存，可重试同步评论服务。");
          }
          return;
        }
        if (["cancelled", "expired", "failed"].includes(result.status)) {
          finishPopupOperation(card);
          const fallback = {
            cancelled: "本次助手授权已取消。",
            expired: "本次授权已过期，请重新点击「弹窗登录」。",
            failed: "助手登录未完成，请查看助手提示后重试。",
          }[result.status];
          renderFeedback(card.feedback, result.message || fallback, result.status !== "cancelled");
          return;
        }
        const elapsed = Date.now() - card.helperStartedAt;
        renderFeedback(
          card.feedback,
          result.status === "claimed"
            ? "助手已连接，请在弹出的普通浏览器窗口中完成登录后关闭窗口（或在助手点「我已登录，读取授权」）。"
            : elapsed > 18000
              ? "尚未连接到登录助手：请先点击上方按钮下载并安装 Windows 助手，并允许浏览器打开它。"
              : "正在唤起本地登录助手…",
        );
        card.popupTimer = schedule(() => pollHelperPopup(card, expectedVersion, sessionId), 2000);
      } catch (error) {
        if (!enabled || card.version !== expectedVersion || card.popupSessionId !== sessionId) return;
        if ([401, 403, 404].includes(error?.status)) {
          finishPopupOperation(card);
          renderFeedback(card.feedback, "授权会话不可用，请重新登录网站后再试。", true);
          return;
        }
        renderFeedback(card.feedback, "与服务器连接暂时中断，正在重试检查状态…");
        card.popupTimer = schedule(() => pollHelperPopup(card, expectedVersion, sessionId), 3000);
      }
    }

    async function startHelperPopup(card) {
      card.operation = "helper";
      card.popupStage = "pending";
      card.helperStartedAt = Date.now();
      card.version++;
      const expectedVersion = card.version;
      renderFeedback(card.feedback, "正在创建一次性授权凭证并唤起本地登录助手…");
      renderAllCards();
      try {
        const result = await request(
          `${helperEndpoint}/start`,
          {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({platform: card.platform}),
            cache: "no-store",
          },
          15000,
        );
        if (!enabled || card.version !== expectedVersion) return;
        card.popupSessionId = result.session_id;
        card.helperLaunchUrl = result.launch_url;
        renderCard(card);
        launchHelperUrl(result.launch_url);
        renderFeedback(card.feedback, "已尝试唤起本地登录助手，请在浏览器弹窗中允许打开。");
        card.popupTimer = schedule(() => pollHelperPopup(card, expectedVersion, result.session_id), 2000);
      } catch (error) {
        if (card.version !== expectedVersion) return;
        finishPopupOperation(card);
        renderFeedback(card.feedback, error?.message || "无法唤起本地登录助手，请重试。", true);
      }
    }

    async function startPopup(card) {
      if (!enabled || card.operation || anyPopupActive()) return;
      if (popupMode === "local") return startLocalPopup(card);
      if (popupMode === "helper") return startHelperPopup(card);
    }

    async function finishLocalPopup(card) {
      if (!enabled || card.operation !== "popup" || !card.popupSessionId) return;
      if (card.popupFinish) card.popupFinish.disabled = true;
      renderFeedback(card.feedback, "正在关闭浏览器并读取登录凭据…");
      try {
        await request(
          `${endpoint}/${card.platform}/popup/${encodeURIComponent(card.popupSessionId)}/finish`,
          {method: "POST", cache: "no-store"},
          10000,
        );
      } catch (error) {
        renderFeedback(card.feedback, error?.message || "触发读取失败，请重试。", true);
      }
    }

    async function cancelPopup(card) {
      if (!card.operation) return;
      const mode = card.operation;
      const sessionId = card.popupSessionId;
      finishPopupOperation(card);
      renderFeedback(card.feedback, "已取消本次弹窗登录。");
      if (!sessionId) return;
      try {
        const url = mode === "popup"
          ? `${endpoint}/${card.platform}/popup/${encodeURIComponent(sessionId)}`
          : `${helperEndpoint}/${encodeURIComponent(sessionId)}`;
        await request(url, {method: "DELETE", cache: "no-store"}, 10000);
      } catch (_) {}
    }

    async function change(card, operation) {
      if (!enabled || card.operation) return;
      const verify = operation === "verify";
      const clear = operation === "clear";
      if (verify && !card.input.value.trim()) {
        renderFeedback(card.feedback, "请先粘贴 Netscape 导出文本。", true);
        card.input.focus();
        return;
      }
      const controller = new AbortController();
      card.controller = controller;
      card.operation = operation;
      card.version++;
      renderFeedback(card.feedback, "");
      renderCard(card);
      const options = {method: clear ? "DELETE" : "POST", signal: controller.signal, cache: "no-store"};
      if (verify) {
        options.headers = {"Content-Type": "application/json"};
        options.body = JSON.stringify({content: card.input.value});
      }
      let becameActive = false;
      try {
        const suffix = clear ? "" : `/${operation}`;
        const value = await request(`${endpoint}/${card.platform}${suffix}`, options, 45000);
        if (controller.signal.aborted) return;
        const result = metadata(value, card.platform);
        if (!result) {
          renderFeedback(card.feedback, "服务未返回可用的授权状态，请先刷新状态。", true);
          return;
        }
        card.credential = result;
        loaded = true;
        becameActive = result.status === "active" && !clear;
        const saved = verify && (becameActive || result.status === "pending_sync");
        if (saved || (clear && result.status === "revoked")) card.input.value = "";
        if (result.syncPending) {
          renderFeedback(card.feedback, result.status === "revoked"
            ? "已清除授权，可重试同步撤销。" : "已验证并保存，可重试同步评论服务。");
        } else if (result.status === "active") {
          renderFeedback(card.feedback, verify ? "验证通过，已保存授权。" : "已同步评论服务。");
        } else if (result.status === "revoked") {
          renderFeedback(card.feedback, clear ? "已清除此平台授权。" : "评论服务已同步撤销。");
        } else {
          renderFeedback(card.feedback, "请确认当前授权状态后重试。", true);
        }
      } catch (error) {
        if (!controller.signal.aborted) renderFeedback(card.feedback, requestError(error), true);
      } finally {
        if (card.controller === controller) {
          card.controller = null;
          card.operation = null;
          card.version++;
          renderAllCards();
          renderSidebar();
        }
      }
      if (becameActive) onActive?.(card.platform);
    }

    function setEnabled(ready) {
      enabled = secure && ready;
      if (!enabled) {
        refreshing?.abort();
        refreshing = null;
        loaded = false;
        popupConfig = null;
        popupMode = "none";
        renderFeedback(refreshFeedback, "");
        for (const card of cards) {
          stopCardTimer(card);
          card.controller?.abort();
          card.controller = card.operation = card.credential = null;
          card.popupSessionId = card.popupStage = card.helperLaunchUrl = null;
          card.version++;
          card.input.value = "";
          renderFeedback(card.feedback, "");
        }
      }
      refreshButton.disabled = !enabled || Boolean(refreshing);
      renderPopupBanner();
      renderAllCards();
      renderSidebar();
    }

    function setHttpsUrl(url) {
      if (secure) return;
      httpsUrl = url;
      void refresh();
    }

    refreshButton.addEventListener("click", refresh);
    for (const card of cards) {
      card.form.addEventListener("submit", event => {
        event.preventDefault();
        return change(card, "verify");
      });
      card.clear.addEventListener("click", () => change(card, "clear"));
      card.sync.addEventListener("click", () => change(card, "sync"));
      card.popupStart?.addEventListener("click", () => void startPopup(card));
      card.popupFinish?.addEventListener("click", () => void finishLocalPopup(card));
      card.popupCancel?.addEventListener("click", () => void cancelPopup(card));
      card.popupReopen?.addEventListener("click", event => {
        event.preventDefault();
        if (!card.helperLaunchUrl) return;
        try { launchHelperUrl(card.helperLaunchUrl); }
        catch (error) { renderFeedback(card.feedback, error.message, true); }
      });
    }
    setEnabled(false);
    return {refresh, setEnabled, setHttpsUrl};
  }

  if (typeof module === "object" && module.exports) module.exports = {mount};
  else root.PlatformCookies = {mount};
})(typeof window === "undefined" ? globalThis : window);
