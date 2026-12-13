// Display only the current job's verification tab. Forward real pointer
// samples in order and never retry input after a network interruption.
(() => {
  "use strict";
  function mount(api, refresh, root = document, signal) {
    const byId = id => root.getElementById(id);
    const panel = byId("verificationPanel");
    const image = byId("verificationImage");
    const hint = byId("verificationHint");
    const zoom = byId("verificationZoom");
    let session = null;

    function close() {
      if (session) {
        clearTimeout(session.timer);
        session.abort.abort();
        session = null;
      }
      panel.hidden = image.hidden = zoom.hidden = true;
      image.removeAttribute("src");
      image.classList.remove("enlarged");
      zoom.textContent = "放大画面";
    }

    function schedule(view, delay) {
      if (view !== session || view.busy) return;
      clearTimeout(view.timer);
      view.timer = setTimeout(() => poll(view), delay);
    }

    async function poll(view) {
      if (view !== session || view.busy) return;
      if (document.hidden && !view.events.length) return schedule(view, 800);
      view.busy = true;
      let delay = 800;
      try {
        const events = view.events.splice(0, 32);
        const data = await api("/jobs/" + view.id + "/verification/view", {
          method: "POST", signal: view.abort.signal, cache: "no-store",
          body: JSON.stringify(events.length ? {frame: view.frame, events} : {}),
        });
        if (session !== view) return;
        if (data.image && data.frame) {
          if (view.frame && view.frame !== data.frame) {
            view.events = [];
            view.pointer = null;
          }
          if (view.frame !== data.frame) view.frame = null;
          image.src = data.image;
          await image.decode();
          if (session !== view) return;
          view.frame = data.frame;
          image.hidden = zoom.hidden = false;
          hint.textContent = "请直接在画面上点击或拖动。验证通过后会自动继续，最多等待 3 分钟。";
          if (view.pointer !== null) delay = 90;
        } else {
          view.events = [];
          view.pointer = view.frame = null;
          image.hidden = true;
          image.removeAttribute("src");
          hint.textContent = data.ended ? "验证页已关闭，正在更新任务…" : "验证画面正在更新…";
          if (data.ended) void refresh();
        }
      } catch (error) {
        if (session !== view) return;
        view.events = [];
        view.pointer = view.frame = null;
        image.hidden = true;
        image.removeAttribute("src");
        hint.textContent = error.message;
        delay = 1500;
        void refresh();
      } finally {
        view.busy = false;
        schedule(view, view.events.length ? 0 : delay);
      }
    }

    function sync(job) {
      if (!job?.verification_active || job.status !== "running") return close();
      if (session?.id === job.id) return;
      close();
      session = {id: job.id, frame: null, pointer: null, events: [], abort: new AbortController()};
      panel.hidden = false;
      hint.textContent = "正在连接本次任务的验证页…";
      schedule(session, 0);
    }

    function forward(event) {
      const view = session;
      if (!event.isTrusted || !view?.frame || image.hidden || !event.isPrimary) return;
      const kind = {pointerdown:"down", pointermove:"move", pointerup:"up", pointercancel:"up"}[event.type];
      if (kind === "down") {
        if (event.button !== 0 || view.pointer !== null) return;
        image.setPointerCapture(event.pointerId);
        view.pointer = event.pointerId;
      } else if (view.pointer !== event.pointerId) return;
      event.preventDefault();
      const rect = image.getBoundingClientRect();
      const clamp = n => Math.max(0, Math.min(1, n));
      const sample = {kind, x:clamp((event.clientX-rect.left)/rect.width), y:clamp((event.clientY-rect.top)/rect.height)};
      if (kind === "up") view.pointer = null;
      if (kind === "move" && view.events.length >= 24 && view.events.at(-1).kind === "move") {
        view.events[view.events.length-1] = sample;
      } else view.events.push(sample);
      if (!view.busy && (kind !== "move" || !view.timer)) schedule(view, 0);
    }
    for (const type of ["pointerdown","pointermove","pointerup","pointercancel"]) image.addEventListener(type, forward);
    zoom.onclick = () => {
      const enlarged = image.classList.toggle("enlarged");
      zoom.textContent = enlarged ? "适应宽度" : "放大画面";
      if (enlarged) image.parentElement.scrollLeft = (image.scrollWidth - image.parentElement.clientWidth) / 2;
    };
    window.addEventListener("pagehide", close, {signal});
    signal?.addEventListener("abort", close, {once:true});
    return {sync, close};
  }
  window.CommentVerification = {mount};
})();
