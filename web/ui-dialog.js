/* VideoInsight · theme-matched modal dialog & toast notification system. */
(function (root) {
  "use strict";

  let queue = Promise.resolve();

  function enqueue(runner) {
    const next = queue.then(runner, runner);
    queue = next.catch(() => {});
    return next;
  }

  function ensureDialog(doc) {
    let dialog = doc.getElementById("viModalDialog");
    if (dialog) return dialog;
    dialog = doc.createElement("dialog");
    dialog.id = "viModalDialog";
    dialog.className = "vi-dialog";
    dialog.innerHTML = [
      '<form class="vi-dialog-form" method="dialog" novalidate>',
      '  <div class="vi-dialog-head">',
      '    <span class="vi-dialog-icon" aria-hidden="true"></span>',
      '    <h2 class="vi-dialog-title"></h2>',
      '    <button type="button" class="vi-dialog-close" aria-label="关闭">×</button>',
      '  </div>',
      '  <div class="vi-dialog-body">',
      '    <p class="vi-dialog-desc" hidden></p>',
      '    <div class="vi-dialog-field vi-dialog-primary-field" hidden>',
      '      <label class="vi-dialog-label" for="viDialogInput"></label>',
      '      <input id="viDialogInput" class="vi-dialog-input" type="text" autocomplete="off" />',
      '    </div>',
      '    <div class="vi-dialog-field vi-dialog-secondary-field" hidden>',
      '      <label class="vi-dialog-label" for="viDialogSecondaryInput"></label>',
      '      <input id="viDialogSecondaryInput" class="vi-dialog-input" type="text" autocomplete="off" />',
      '    </div>',
      '    <p class="vi-dialog-error" role="alert" hidden></p>',
      '  </div>',
      '  <div class="vi-dialog-actions">',
      '    <button type="button" class="vi-dialog-btn vi-dialog-btn-cancel">取消</button>',
      '    <button type="submit" class="vi-dialog-btn vi-dialog-btn-confirm">确定</button>',
      '  </div>',
      '</form>',
    ].join("\n");
    doc.body.append(dialog);
    return dialog;
  }

  function openModal({
    mode = "confirm",
    title = "提示",
    message = "",
    placeholder = "",
    label = "",
    defaultValue = "",
    maxLength = 80,
    requiredMessage = "请输入内容后再确认。",
    secondaryLabel = "",
    secondaryPlaceholder = "",
    secondaryValue = "",
    secondaryMaxLength = 400,
    confirmText = "确定",
    cancelText = "取消",
    danger = false,
  } = {}) {
    const doc = root.document;
    if (!doc?.body) return Promise.resolve(mode === "prompt" ? null : false);

    return enqueue(() => new Promise((resolve) => {
      const dialog = ensureDialog(doc);
      const form = dialog.querySelector(".vi-dialog-form");
      const iconEl = dialog.querySelector(".vi-dialog-icon");
      const titleEl = dialog.querySelector(".vi-dialog-title");
      const closeBtn = dialog.querySelector(".vi-dialog-close");
      const descEl = dialog.querySelector(".vi-dialog-desc");
      const primaryWrap = dialog.querySelector(".vi-dialog-primary-field");
      const primaryLabel = primaryWrap.querySelector(".vi-dialog-label");
      const inputEl = dialog.querySelector("#viDialogInput");
      const secondaryWrap = dialog.querySelector(".vi-dialog-secondary-field");
      const secondaryLabelEl = secondaryWrap.querySelector(".vi-dialog-label");
      const secondaryInputEl = dialog.querySelector("#viDialogSecondaryInput");
      const errorEl = dialog.querySelector(".vi-dialog-error");
      const cancelBtn = dialog.querySelector(".vi-dialog-btn-cancel");
      const confirmBtn = dialog.querySelector(".vi-dialog-btn-confirm");

      dialog.classList.toggle("is-danger", Boolean(danger));
      iconEl.textContent = danger ? "!" : mode === "prompt" ? "✎" : "i";
      titleEl.textContent = title;
      descEl.textContent = message || "";
      descEl.hidden = !message;
      errorEl.textContent = "";
      errorEl.hidden = true;

      const isPrompt = mode === "prompt";
      primaryWrap.hidden = !isPrompt;
      if (isPrompt) {
        primaryLabel.textContent = label || "";
        primaryLabel.hidden = !label;
        inputEl.placeholder = placeholder || "";
        inputEl.value = defaultValue || "";
        inputEl.maxLength = maxLength;
      }

      const hasSecondary = isPrompt && Boolean(secondaryLabel || secondaryPlaceholder);
      secondaryWrap.hidden = !hasSecondary;
      if (hasSecondary) {
        secondaryLabelEl.textContent = secondaryLabel || "";
        secondaryLabelEl.hidden = !secondaryLabel;
        secondaryInputEl.placeholder = secondaryPlaceholder || "";
        secondaryInputEl.value = secondaryValue || "";
        secondaryInputEl.maxLength = secondaryMaxLength;
      }

      cancelBtn.textContent = cancelText;
      cancelBtn.hidden = mode === "alert";
      confirmBtn.textContent = confirmText;

      let settled = false;
      function finish(result) {
        if (settled) return;
        settled = true;
        form.removeEventListener("submit", onSubmit);
        cancelBtn.removeEventListener("click", onCancel);
        closeBtn.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onNativeCancel);
        dialog.removeEventListener("click", onBackdropClick);
        inputEl.removeEventListener("input", onInputClearError);
        if (dialog.open && typeof dialog.close === "function") dialog.close();
        else dialog.removeAttribute("open");
        resolve(result);
      }

      function onInputClearError() {
        if (!errorEl.hidden) {
          errorEl.textContent = "";
          errorEl.hidden = true;
        }
      }

      function onSubmit(event) {
        event.preventDefault();
        if (isPrompt) {
          const val = inputEl.value.trim();
          if (!val) {
            errorEl.textContent = requiredMessage;
            errorEl.hidden = false;
            inputEl.focus();
            return;
          }
          if (hasSecondary) {
            finish({ value: val, secondary: secondaryInputEl.value.trim() });
          } else {
            finish(val);
          }
          return;
        }
        finish(true);
      }

      function onCancel() {
        finish(isPrompt ? null : false);
      }

      function onNativeCancel(event) {
        event.preventDefault();
        finish(isPrompt ? null : false);
      }

      function onBackdropClick(event) {
        if (event.target === dialog) {
          finish(isPrompt ? null : false);
        }
      }

      form.addEventListener("submit", onSubmit);
      cancelBtn.addEventListener("click", onCancel);
      closeBtn.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onNativeCancel);
      dialog.addEventListener("click", onBackdropClick);
      inputEl.addEventListener("input", onInputClearError);

      if (typeof dialog.showModal === "function") {
        if (!dialog.open) dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }

      if (isPrompt) {
        inputEl.focus();
        if (defaultValue && typeof inputEl.select === "function") inputEl.select();
      } else if (danger) {
        cancelBtn.focus();
      } else {
        confirmBtn.focus();
      }
    }));
  }

  function toast(message, { tone = "info", duration = 3600 } = {}) {
    const doc = root.document;
    if (!doc?.body || !message) return;
    let stack = doc.getElementById("viToastStack");
    if (!stack) {
      stack = doc.createElement("div");
      stack.id = "viToastStack";
      stack.className = "vi-toast-stack";
      stack.setAttribute("aria-live", "polite");
      doc.body.append(stack);
    }
    const item = doc.createElement("div");
    item.className = "vi-toast" + (tone === "error" ? " is-error" : tone === "success" ? " is-success" : "");
    item.setAttribute("role", tone === "error" ? "alert" : "status");
    item.textContent = String(message);
    const remove = () => item.remove();
    item.addEventListener("click", remove);
    stack.append(item);
    while (stack.children.length > 4) {
      stack.firstElementChild?.remove();
    }
    if (duration > 0 && typeof root.setTimeout === "function") {
      root.setTimeout(remove, duration);
    }
  }

  function confirm(options) {
    const opts = typeof options === "string" ? { message: options } : (options || {});
    return openModal({ mode: "confirm", ...opts });
  }

  function prompt(options) {
    const opts = typeof options === "string" ? { message: options } : (options || {});
    return openModal({ mode: "prompt", ...opts });
  }

  function alert(message, options = {}) {
    toast(message, { tone: options.tone || "error", duration: options.duration || 4200 });
    return Promise.resolve();
  }

  const api = { confirm, prompt, alert, toast };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VideoDialog = api;
})(typeof window !== "undefined" ? window : globalThis);
