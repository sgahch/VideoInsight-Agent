(function (root) {
  "use strict";

  function mount({ document, request, submit, options, onSubmitted, canSubmit }) {
    const $ = (id) => document.getElementById(id);
    const input = $("videoUrl");
    const panel = $("biliBatchPanel");
    const preview = $("biliBatchPreview");
    const choices = $("biliBatchChoices");
    const kinds = $("biliBatchKinds");
    const items = $("biliBatchItems");
    const all = $("biliBatchAll");
    const send = $("biliBatchSubmit");
    const previous = $("biliBatchPrevious");
    const next = $("biliBatchNext");
    const status = $("biliBatchStatus");
    const selected = new Map();
    const submitted = new Set();
    let list = null;
    let loading = null;
    let submitting = false;

    const videoKey = (url) => url.replace(/\?p=1$/, "");
    function render() {
      const busy = Boolean(loading || submitting);
      preview.disabled = busy;
      choices.hidden = !list;
      kinds.hidden = !list?.has_collection;
      send.disabled = busy || !selected.size;
      send.textContent = selected.size ? "加入所选（" + selected.size + "）" : "加入所选视频";
      if (!list) return;
      $("biliBatchTitle").textContent = list.title;
      for (const button of kinds.querySelectorAll("[data-bili-kind]")) {
        button.setAttribute("aria-pressed", String(button.dataset.biliKind === list.kind));
        button.disabled = busy;
      }
      previous.disabled = busy || list.page <= 1;
      next.disabled = busy || !list.has_more;
      $("biliBatchPage").textContent = "第 " + list.page + " 页 · 共 " + list.total + " 项";
      const boxes = Array.from(items.querySelectorAll("input[type=checkbox]"));
      const available = boxes.filter((box) => !submitted.has(box.value));
      for (const box of boxes) {
        box.checked = selected.has(box.value);
        box.disabled = busy || submitted.has(box.value);
        box.closest("label").classList.toggle("is-submitted", submitted.has(box.value));
      }
      const count = available.filter((box) => box.checked).length;
      all.disabled = busy || !available.length;
      all.checked = Boolean(available.length && count === available.length);
      all.indeterminate = count > 0 && count < available.length;
    }

    function drawItems() {
      const nodes = list.items.map((entry) => {
        const row = document.createElement("li");
        const label = document.createElement("label");
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = videoKey(entry.url);
        const name = document.createElement("span");
        name.className = "bili-batch-item-title";
        name.textContent = (entry.part ? "P" + entry.part + "  " : "") + entry.title;
        const meta = document.createElement("span");
        meta.className = "bili-batch-item-meta";
        if (Number.isFinite(entry.duration)) {
          const minutes = Math.floor(entry.duration / 60);
          meta.textContent = minutes + ":" + String(Math.floor(entry.duration % 60)).padStart(2, "0");
        }
        box.addEventListener("change", () => {
          choose(entry, box.checked);
          render();
        });
        label.append(box, name, meta);
        row.append(label);
        return row;
      });
      items.replaceChildren(...nodes);
    }

    function choose(entry, checked) {
      const key = videoKey(entry.url);
      if (submitted.has(key)) return;
      if (!checked) selected.delete(key);
      else if (!selected.has(key)) selected.set(key, { entry, submissionKey: null });
    }

    async function load(page = 1, kind = "parts") {
      if (!canSubmit() || submitting || !input.value.trim()) {
        if (!input.value.trim()) input.focus();
        return;
      }
      loading?.abort();
      const controller = new AbortController();
      loading = controller;
      panel.hidden = false;
      status.textContent = "正在读取 B 站列表…";
      render();
      try {
        const data = await request("/bilibili/batch/preview", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: input.value.trim(), page, kind }), signal: controller.signal,
        }, 30000);
        if (loading !== controller) return;
        list = data;
        drawItems();
        status.textContent = list.items.length ? "" : "当前页没有可选视频。";
      } catch (error) {
        if (loading === controller) status.textContent = error.message;
      } finally {
        if (loading === controller) {
          loading = null;
          render();
        }
      }
    }

    function submissionKey() {
      // getRandomValues also works for users accessing a local HTTP workspace.
      const bytes = root.crypto.getRandomValues(new Uint8Array(16));
      bytes[6] = (bytes[6] & 0x0f) | 0x40;
      bytes[8] = (bytes[8] & 0x3f) | 0x80;
      const hex = Array.from(bytes, (item) => item.toString(16).padStart(2, "0")).join("");
      return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
    }

    async function enqueue() {
      if (!canSubmit() || loading || submitting || !selected.size) return;
      const common = options();
      if (!common) return;
      const currentList = list;
      submitting = true;
      input.readOnly = true;
      render();
      let accepted = 0;
      let failure = "";
      try {
        for (const [key, selection] of selected) {
          const { entry } = selection;
          status.textContent = "正在提交 " + entry.title;
          selection.submissionKey ??= submissionKey();
          await submit({ ...common, url: entry.url, label: entry.title }, selection.submissionKey);
          if (list !== currentList) return;
          selected.delete(key);
          submitted.add(key);
          accepted += 1;
        }
      } catch (error) {
        failure = error.status === 429 ? "处理队列暂满，等有空位后可继续加入所选。" : error.message;
      } finally {
        submitting = false;
        input.readOnly = false;
        if (list === currentList) {
          status.textContent = [
            accepted ? "已加入 " + accepted + " 项。" : "",
            selected.size ? "还有 " + selected.size + " 项待提交。" : "",
            failure,
          ].filter(Boolean).join(" ");
          if (accepted) onSubmitted(accepted);
        }
        render();
      }
    }

    function reset() {
      loading?.abort();
      loading = null;
      list = null;
      selected.clear();
      submitted.clear();
      panel.hidden = true;
      $("biliBatchTitle").textContent = "B 站批量导入";
      status.textContent = "";
      render();
    }
    input.addEventListener("input", reset);
    preview.addEventListener("click", () => load());
    previous.addEventListener("click", () => load(list.page - 1, list.kind));
    next.addEventListener("click", () => load(list.page + 1, list.kind));
    kinds.addEventListener("click", (event) => {
      const kind = event.target.closest("[data-bili-kind]")?.dataset.biliKind;
      if (kind && kind !== list.kind) void load(1, kind);
    });
    all.addEventListener("change", () => {
      for (const entry of list.items) choose(entry, all.checked);
      render();
    });
    send.addEventListener("click", enqueue);
    return { reset };
  }

  root.BilibiliBatch = { mount };
})(window);
