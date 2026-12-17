(function (root) {
  "use strict";
  const HELP = {
    siliconflow: "固定使用免费模型 FunAudioLLM/SenseVoiceSmall，速度最快，只输出纯文本（推荐日常转写）。需要付费 Qwen 时，请选择独立的 Qwen3-ASR 服务并授权。",
    siliconflow_qwen: "Qwen3-ASR 支持直连云端快速输出纯文本（无需本地 Whisper）；若在工作台勾选「生成精确时间戳」，则会先用服务器离线 Whisper 生成时间轴。授权免费兜底后，首个 Qwen 请求失败时立即停止后续付费请求，剩余片段自动使用免费兜底。",
    cloudflare: "使用 whisper-large-v3-turbo，提供时间戳。需要 Account ID 和具有 Workers AI 调用及账号订阅读取权限的 API Token；每次转写前验证免费计划，付费或无法确认时拒绝上传。",
    groq: "使用 Whisper 时间戳模型。个人 Key 直接连接 Groq，不依赖服务器代理。Groq API 无法自动核验账号计费状态，请先在控制台确认免费计划。",
    faster_whisper: "使用服务器已部署的离线 Whisper，无需 API Key，音频留在服务器。模型路径由服务器管理员维护。",
  };
  const FALLBACK_REASON_LABELS = Object.assign(Object.create(null), {
    quota: "触发限流",
    timeout: "请求超时",
    network: "网络异常",
    upstream: "上游服务异常",
    cost_policy: "付费授权变更",
    empty: "返回空文本",
    offline_whisper_unavailable: "离线 Whisper 未部署",
  });
  function safeNonNegativeInt(value) {
    if (typeof value === "number") return Number.isSafeInteger(value) && value >= 0 ? value : null;
    if (typeof value === "string" && /^\d+$/.test(value)) {
      const parsed = Number(value);
      return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
    }
    return null;
  }
  function formatCompletionNotes(diag) {
    if (!diag || typeof diag !== "object") return [];
    const notes = [];
    if (diag.reused_transcript_from) notes.push("已复用历史逐字稿");
    else if (diag.reused_media_from) notes.push("已复用本地已下载音频");
    const paid = safeNonNegativeInt(diag.asr_paid_segments) ?? 0;
    const fallback = safeNonNegativeInt(diag.asr_fallback_segments) ?? 0;
    const rawTotal = safeNonNegativeInt(diag.asr_total_segments);
    const total = rawTotal !== null && rawTotal >= paid + fallback ? rawTotal : paid + fallback;
    const backupLabel = diag.asr_fallback_provider === "faster_whisper"
      ? "离线 Whisper"
      : diag.asr_fallback_provider === "siliconflow"
        ? "SenseVoiceSmall 免费云端"
        : "";
    if (paid > 0 && fallback > 0 && backupLabel) {
      const reasonKey = typeof diag.asr_fallback_reason === "string" ? diag.asr_fallback_reason : "";
      const reason = Object.prototype.hasOwnProperty.call(FALLBACK_REASON_LABELS, reasonKey)
        ? FALLBACK_REASON_LABELS[reasonKey]
        : "请求失败";
      notes.push(`Qwen 转写 ${paid}/${total} 段，因${reason}剩余 ${fallback} 段使用${backupLabel}兜底`);
    } else if (diag.asr_fallback_provider === "faster_whisper") {
      notes.push("云端转写受限，已自动切换免费离线 Whisper");
    } else if (diag.asr_fallback_provider === "siliconflow") {
      notes.push("已自动切换硅基流动 SenseVoiceSmall 免费兜底（纯文本）");
    }
    return notes;
  }
  function resolveAsrSubmission({ provider, blocked = false, useMock = false, requireSelected = false, tryPlatformSubtitles = false, qwenTimestampsChecked = false, qwenTimestampsDisabled = false }) {
    if (!useMock && !tryPlatformSubtitles && (blocked || (requireSelected && !provider))) {
      return null;
    }
    if (!provider) return {};
    const requireTimestamps = provider === "siliconflow"
      ? false
      : provider === "siliconflow_qwen"
        ? Boolean(!qwenTimestampsDisabled && qwenTimestampsChecked)
        : true;
    return { asr_provider: provider, asr_require_timestamps: requireTimestamps };
  }
  function create({ document, request, onChange }) {
    const ids = ["asrSettings", "asrSettingsForm", "asrSettingsProvider", "asrSettingsHelp", "asrSettingsSource", "asrAccountGroup", "asrAccountId", "asrSecretGroup", "asrSecretLabel", "asrApiKey", "asrFreeGroup", "asrFreeConfirmed", "asrPaidGroup", "asrPaidAuthorized", "asrFallbackAuthorized", "asrTimeout", "asrMakeDefault", "asrSave", "asrCheck", "asrClear", "asrSettingsStatus"];
    const el = Object.fromEntries(ids.map(id => [id, document.getElementById(id)]));
    let config = null, epoch = 0, busy = false;
    const provider = () => el.asrSettingsProvider.value;
    const providerInfo = () => config?.providers?.find(item => item.id === provider());
    function message(text, ok) {
      el.asrSettingsStatus.textContent = text;
      el.asrSettingsStatus.style.color = ok === false ? "var(--danger, #dc2626)" : "";
    }
    function lock(value) {
      busy = value;
      for (const id of ["asrSettingsProvider", "asrAccountId", "asrApiKey", "asrFreeConfirmed", "asrPaidAuthorized", "asrFallbackAuthorized", "asrTimeout", "asrMakeDefault", "asrSave", "asrCheck", "asrClear"]) el[id].disabled = value || !config;
      const item = providerInfo();
      if (item?.offline_unavailable && !item.fallback_available) el.asrMakeDefault.disabled = true;
    }
    function render() {
      const p = provider(), fields = config?.fields?.[p] || {};
      el.asrSettingsHelp.textContent = HELP[p] || "";
      el.asrAccountGroup.hidden = p !== "cloudflare";
      el.asrSecretGroup.hidden = p === "faster_whisper";
      el.asrFreeGroup.hidden = p !== "groq";
      el.asrPaidGroup.hidden = p !== "siliconflow_qwen";
      el.asrPaidAuthorized.checked = fields.paid_authorized === true;
      el.asrFallbackAuthorized.checked = fields.fallback_authorized === true;
      el.asrSecretLabel.textContent = p === "cloudflare" ? "API Token" : "API Key";
      el.asrApiKey.value = "";
      el.asrApiKey.placeholder = fields.credential_saved ? "已保存，留空保留原密钥" : "填写服务商密钥";
      el.asrAccountId.value = fields.account_id || "";
      el.asrFreeConfirmed.checked = fields.free_tier_confirmed === true;
      el.asrTimeout.value = String(config?.timeout_seconds || 180);
      const item = providerInfo();
      const source = fields.credential_saved ? "本账号已保存密钥。" : item?.configured ? "当前使用服务器配置。" : "";
      const fallback = (item?.id === "siliconflow_qwen" && !item.configured && item.plain_text_available)
        ? (item.fallback_available
          ? "当前将直连付费 Qwen 云端快速输出纯文本；首个 Qwen 请求失败后再自动切换 SenseVoiceSmall 免费兜底。"
          : "当前可直连付费 Qwen 云端快速输出纯文本。")
        : (item?.fallback_available ? "当前会自动使用 SenseVoiceSmall 免费转写，只输出纯文本。" : "");
      const shared = config?.shared_fallback && p !== "siliconflow_qwen"
        ? "所选服务失败时，站点的硅基流动可重新转写音频并返回纯文本。" : "";
      el.asrSettingsSource.textContent = [source, item?.configuration_issue, fallback, shared].filter(Boolean).join(" ");
    }
    function load(value, selected) {
      epoch++;
      config = value;
      if (value?.providers?.some(item => item.id === selected)) el.asrSettingsProvider.value = selected;
      render();
      lock(false);
      message("");
    }
    function reset() {
      epoch++;
      config = null;
      el.asrSettings.open = false;
      render();
      lock(false);
      message("");
    }
    async function action(kind) {
      if (busy || !config) return;
      const p = provider(), version = epoch;
      const options = { method: kind === "save" ? "PUT" : kind === "clear" ? "DELETE" : "POST" };
      if (kind === "check" && el.asrApiKey.value.trim()) {
        message("请先保存新密钥，再检查已保存配置。", false);
        return;
      }
      if (kind === "save") {
        const body = { timeout_seconds: Number(el.asrTimeout.value), make_default: !el.asrMakeDefault.disabled && el.asrMakeDefault.checked };
        if (p !== "faster_whisper" && el.asrApiKey.value.trim()) body[p === "cloudflare" ? "api_token" : "api_key"] = el.asrApiKey.value.trim();
        if (p === "cloudflare") body.account_id = el.asrAccountId.value.trim();
        if (p === "groq") body.free_tier_confirmed = el.asrFreeConfirmed.checked;
        if (p === "siliconflow_qwen") { body.paid_authorized = el.asrPaidAuthorized.checked; body.fallback_authorized = el.asrFallbackAuthorized.checked; }
        options.headers = { "Content-Type": "application/json" };
        options.body = JSON.stringify(body);
      }
      lock(true);
      message(kind === "check" ? "正在检查配置，不上传音频…" : "正在保存…");
      try {
        const result = await request("/asr/settings/" + p + (kind === "check" ? "/check" : ""), options);
        if (version !== epoch) return;
        if (kind === "check") message(result.message, result.ok);
        else {
          config = result;
          render();
          const item = providerInfo();
          const selected = kind === "save" && (item?.configured || item?.fallback_available) ? p : null;
          onChange(result, selected);
          if (kind === "clear") message("已清除本账号的此服务配置。", true);
          else if (!selected) message(`配置已保存。${item?.configuration_issue || "此服务暂不可用。"}`, true);
          else message(result.default === p ? "已保存并设为默认转写服务。" : "已保存，并选为本页的转写服务。", true);
        }
      } catch (error) {
        if (version === epoch) message(error.message || "操作失败，请重试。", false);
      } finally {
        if (version === epoch) lock(false);
      }
    }
    el.asrSettingsForm.addEventListener("submit", event => { event.preventDefault(); return action("save"); });
    el.asrSettingsProvider.addEventListener("change", () => { render(); lock(false); message(""); });
    el.asrCheck.addEventListener("click", () => action("check"));
    el.asrClear.addEventListener("click", () => action("clear"));
    reset();
    return { load, reset };
  }
  root.AsrSettings = { create, formatCompletionNotes, resolveAsrSubmission };
  if (typeof module !== "undefined" && module.exports) module.exports = { create, formatCompletionNotes, resolveAsrSubmission };
})(typeof window === "undefined" ? globalThis : window);
