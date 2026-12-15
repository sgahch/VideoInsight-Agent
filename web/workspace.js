(function () {
  'use strict';
  const heading = document.createElement('header');
  heading.className = 'settings-page-heading';
  const eyebrow = document.createElement('p');
  eyebrow.className = 'queue-eyebrow';
  eyebrow.textContent = '工作台 / 偏好设置';
  const title = document.createElement('h1');
  heading.append(eyebrow, title);
  document.querySelector('.main-canvas').prepend(heading);

  const searchToggle = document.getElementById('toggleTranscriptSearch');
  const transcriptSearch = document.getElementById('libraryTranscriptSearch');
  searchToggle.addEventListener('click', () => {
    transcriptSearch.hidden = !transcriptSearch.hidden;
    searchToggle.setAttribute('aria-expanded', String(!transcriptSearch.hidden));
    if (!transcriptSearch.hidden) document.getElementById('libraryTranscriptQuery').focus();
  });

  function setReaderPane(pane) {
    document.body.dataset.readerPane = pane;
    document.getElementById('readerReadingTab').setAttribute('aria-selected', String(pane === 'reading'));
    document.getElementById('readerChatTab').setAttribute('aria-selected', String(pane === 'chat'));
  }
  document.getElementById('readerReadingTab').addEventListener('click', () => setReaderPane('reading'));
  document.getElementById('readerChatTab').addEventListener('click', () => setReaderPane('chat'));

  function syncPanel() {
    const panel = location.hash.slice(1).split('?')[0];
    const inline = panel === 'comments' || panel === 'account';
    const isSettings = inline || panel === 'cookies' || panel === 'settings' || panel === 'mcp';
    if (isSettings) {
      document.body.dataset.panel = panel;
      title.textContent = panel === 'mcp' ? 'MCP 与 Agent 接入' : '模型设置';
      const projWs = document.getElementById('projectWorkspace');
      if (projWs) projWs.hidden = true;
      if (document.body.dataset.view === 'project') delete document.body.dataset.view;
      document.querySelectorAll('.project-sidebar-item.active').forEach(el => el.classList?.toggle?.('active', false));
    } else {
      delete document.body.dataset.panel;
    }
    if (panel === 'agent') setReaderPane('chat');
    const panelHref = inline ? '/' + panel : panel === 'cookies' ? '/#cookies' : '#' + panel;
    document.querySelectorAll('.sidebar-nav-item').forEach(link => {
      const selected = isSettings ? link.getAttribute('href') === panelHref :
        panel === 'agent' ? link.getAttribute('href') === '#agent' : link.id === 'queueHomeLink';
      link.classList.toggle('active', selected);
      if (selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    window.WorkspacePanels?.sync(panel);
    if (panel === 'mcp') window.VideoMcpGuideInstance?.onActivate();
    if (isSettings) window.scrollTo({top: 0});
  }
  function syncNavigation() {
    setReaderPane(location.hash === '#agent' ? 'chat' : 'reading');
    syncPanel();
  }
  window.addEventListener('workspace:navigate', syncNavigation);
  window.addEventListener('hashchange', syncPanel);
  window.addEventListener('popstate', syncNavigation);
  document.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (!link || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const href = link.getAttribute('href');
    if (href === '/#cookies' && location.pathname !== '/' && !event.defaultPrevented) {
      event.preventDefault();
      history.pushState({}, '', href);
      window.dispatchEvent(new Event('hashchange'));
      return;
    }
    if (href === '#agent' && !event.defaultPrevented) setReaderPane('chat');
    if (!event.defaultPrevented && href === '/') {
      if (location.hash) history.pushState({}, '', '/');
      delete document.body.dataset.panel;
      setReaderPane('reading');
      syncPanel();
    }
  });
  document.querySelectorAll('.tab-btn').forEach(tab => {
    tab.id = 'tab-' + tab.dataset.target;
    tab.setAttribute('aria-controls', tab.dataset.target);
    const panel = document.getElementById(tab.dataset.target);
    panel.setAttribute('aria-labelledby', tab.id);
    tab.addEventListener('click', syncTabs);
  });
  function syncTabs() {
    document.querySelectorAll('.tab-btn').forEach(tab => {
      tab.setAttribute('aria-selected', String(tab.classList.contains('active')));
    });
  }
  syncTabs();
  setReaderPane(location.hash === '#agent' ? 'chat' : 'reading');
  syncPanel();
})();
