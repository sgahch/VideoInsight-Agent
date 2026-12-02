((root) => {
  "use strict";

  const endpoint = "/cookies/platforms";
  const statusLabels = {
    missing: "未授权",
    unverified: "待验证",
    pending_sync: "待同步",
    active: "已授权",
    expired: "已过期",
    revoked: "已清除",
  };
  const busyLabels = {verify: "验证中…", clear: "清除中…", sync: "同步中…"};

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
    element.textContent = text;
    element.dataset.kind = isError ? "error" : "";
  }

  function mount({panel, request, sidebarBadge, onActive, location = root.location}) {
    const refreshButton = panel.querySelector("[data-cookie-refresh]");
    const refreshFeedback = panel.querySelector("[data-cookie-refresh-feedback]");
    const secure = location?.protocol === "https:";
    panel.querySelector("[data-cookie-https-notice]").hidden = secure;
    panel.querySelector(".platform-cookie-grid").hidden = !secure;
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
      version: 0,
      credential: null,
      operation: null,
      controller: null,
    }));
    let enabled = false;
    let refreshing = null;
    let loaded = false;
    let httpsUrl = null;

    function renderCard(card) {
      const credential = card.credential;
      const status = credential?.status || "missing";
      const busy = Boolean(card.operation);
      card.status.dataset.status = busy ? "busy" : status;
      card.status.textContent = busy ? busyLabels[card.operation] : statusLabels[status];
      card.form.setAttribute("aria-busy", String(busy));
      card.input.disabled = card.submit.disabled = card.sync.disabled = !enabled || busy;
      card.input.placeholder = status === "active" ? "粘贴新文本以重新授权" : "在此粘贴 Netscape 导出文本";
      card.clear.disabled = !enabled || busy || status === "missing" || status === "revoked";
      card.sync.hidden = !credential?.syncPending;
      card.submit.textContent = card.operation === "verify" ? busyLabels.verify : "验证并保存";
      card.dates.textContent = [
        dateLabel(credential?.verifiedAt, "最近验证"),
        dateLabel(credential?.expiresAt, "到期"),
        credential?.syncPending && (status === "revoked" ? "撤销待同步" : "评论服务待同步"),
      ].filter(Boolean).join(" · ");
      card.dates.hidden = !card.dates.textContent;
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
        for (const [index, card] of cards.entries()) {
          if (card.operation || card.version !== versions[index]) continue;
          if (card.credential?.status !== rows[index].status || card.credential?.syncPending !== rows[index].syncPending) {
            renderFeedback(card.feedback, "");
          }
          card.credential = rows[index];
          renderCard(card);
        }
        loaded = true;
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
          renderCard(card);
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
        renderFeedback(refreshFeedback, "");
        for (const card of cards) {
          card.controller?.abort();
          card.controller = card.operation = card.credential = null;
          card.input.value = "";
          renderFeedback(card.feedback, "");
        }
      }
      refreshButton.disabled = !enabled || Boolean(refreshing);
      cards.forEach(renderCard);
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
    }
    setEnabled(false);
    return {refresh, setEnabled, setHttpsUrl};
  }

  if (typeof module === "object" && module.exports) module.exports = {mount};
  else root.PlatformCookies = {mount};
})(typeof window === "undefined" ? globalThis : window);
