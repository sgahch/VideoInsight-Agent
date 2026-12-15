// Reuse the standalone forms without importing their page chrome or sharing DOM IDs.
(() => {
  "use strict";
  const host = document.getElementById("workspacePanel");
  const account = document.getElementById("accountSecurity");
  const pages = {
    comments: {
      title: "评论中心",
      async load() {
        await import("/static/comment-verification.js?v=20261213-panels");
        await import("/static/comments.js?v=20261214-work");
        return window.mountComments;
      }
    },
    account: {
      title: "个人资料",
      async load() {
        await import("/static/auth-common.js?v=20261213-panels");
        await import("/static/account.js?v=20261213-panels");
        return window.mountAccount;
      }
    }
  };
  let active = null;

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.composedPath().find(el => el instanceof HTMLAnchorElement);
    if (!link || link.origin !== location.origin || link.hasAttribute("download")) return;
    const path = link.pathname;
    const cookies = path === "/" && link.hash === "#cookies";
    if (!cookies && path !== "/comments" && path !== "/account") return;
    event.preventDefault();
    const hash = cookies ? "#cookies" : "#" + path.slice(1) + link.search;
    if (location.hash === hash || (!link.search && active?.name === path.slice(1))) return;
    history.pushState(null, "", hash);
    window.dispatchEvent(new Event("hashchange"));
  });

  async function open(view) {
    const {signal} = view.controller;
    const page = pages[view.name];
    const loading = document.createElement("div");
    loading.className = "panel-skeleton";
    loading.setAttribute("role","status");
    loading.setAttribute("aria-label", "正在加载" + page.title);
    loading.innerHTML = '<div class="skeleton-bar is-title"></div><div class="skeleton-bar is-card"></div><div class="skeleton-bar is-card is-tall"></div>';
    host.replaceChildren(loading);
    const container = document.createElement("div");
    const root = container.attachShadow({mode:"open"});
    const [response, mount] = await Promise.all([
      fetch("/" + view.name, {signal, cache:"no-store"}), page.load()
    ]);
    if (signal.aborted) return;
    if (response.redirected && new URL(response.url).pathname === "/login") {
      location.replace("/login");
      return;
    }
    if (!response.ok || response.redirected) throw Error("页面不可用");
    const source = new DOMParser().parseFromString(await response.text(), "text/html");
    const main = source.querySelector("main");
    if (signal.aborted) return;
    if (!main) throw Error("缺少页面内容");
    // Inherit the workspace theme. Only load same-origin component styles.
    const styles = [...source.querySelectorAll('link[rel=stylesheet]')]
      .map(link => new URL(link.href))
      .filter(link => link.origin === location.origin && link.pathname !== "/static/tokens.css")
      .map(link => link.href);
    styles.push("/static/workspace-panel.css?v=20261213-panels");
    container.hidden = true;
    host.append(container);
    await Promise.all(styles.map(href => new Promise((resolve,reject) => {
      const sheet = document.createElement("link");
      sheet.rel = "stylesheet";
      sheet.onload = resolve;
      sheet.onerror = reject;
      sheet.href = href;
      root.append(sheet);
    })));
    if (signal.aborted) return;
    root.append(document.importNode(main, true));
    if (view.name === "account") root.querySelector("main").classList.add("account-page");
    const heading = root.querySelector("h1");
    heading.textContent = page.title;
    heading.tabIndex = -1;
    mount(root, {
      signal,
      search: view.hash.slice(view.name.length + 1),
      onJob(id) {
        if (signal.aborted) return;
        view.hash = "#comments?job=" + encodeURIComponent(id);
        history.replaceState(history.state, "", view.hash);
      }
    });
    loading.remove();
    container.hidden = false;
    heading.focus({preventScroll:true});
  }

  function sync(name) {
    const inline = Object.hasOwn(pages, name);
    if (active && active.hash === location.hash && inline) return;
    if (active) {
      active.controller.abort();
      if (document.title === active.title) document.title = active.previousTitle;
      active = null;
      host.replaceChildren();
    }
    host.hidden = !inline;
    if (name === "account") account.setAttribute("aria-current","page");
    else account.removeAttribute("aria-current");
    if (!inline) return;
    const view = {name, hash:location.hash, previousTitle:document.title,
      title:pages[name].title + " · VideoInsight", controller:new AbortController()};
    active = view;
    document.title = view.title;
    open(view).catch(function failed() {
      if (active !== view) return;
      view.controller.abort();
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "mini-btn";
      retry.textContent = "重新加载";
      retry.onclick = () => {
        view.controller = new AbortController();
        open(view).catch(failed);
      };
      host.replaceChildren("页面加载失败。", retry);
    });
  }
  window.WorkspacePanels = {
    sync,
    setReaderTitle(title) {
      if (active) active.previousTitle = title;
      else document.title = title;
    }
  };
})();
