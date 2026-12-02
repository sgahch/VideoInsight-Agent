(function () {
  'use strict';
  const heading = document.createElement('header');
  heading.className = 'settings-page-heading';
  const eyebrow = document.createElement('p');
  eyebrow.className = 'queue-eyebrow';
  eyebrow.textContent = 'WORKSPACE SETTINGS';
  const title = document.createElement('h1');
  heading.append(eyebrow, title);
  document.querySelector('.main-canvas').prepend(heading);

  function setReaderPane(pane) {
    document.body.dataset.readerPane = pane;
    document.getElementById('readerReadingTab').setAttribute('aria-selected', String(pane === 'reading'));
    document.getElementById('readerChatTab').setAttribute('aria-selected', String(pane === 'chat'));
  }
  document.getElementById('readerReadingTab').addEventListener('click', () => setReaderPane('reading'));
  document.getElementById('readerChatTab').addEventListener('click', () => setReaderPane('chat'));

  function syncPanel() {
    const panel = location.hash.slice(1);
    const isSettings = panel === 'cookies' || panel === 'settings';
    if (isSettings) {
      document.body.dataset.panel = panel;
      title.textContent = '模型设置';
    } else {
      delete document.body.dataset.panel;
    }
    if (panel === 'agent') setReaderPane('chat');
    const panelHref = panel === 'cookies' ? '/#cookies' : '#' + panel;
    document.querySelectorAll('.sidebar-nav-item').forEach(link => {
      const selected = isSettings ? link.getAttribute('href') === panelHref :
        panel === 'agent' ? link.getAttribute('href') === '#agent' : link.id === 'queueHomeLink';
      link.classList.toggle('active', selected);
      if (selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    if (isSettings) window.scrollTo({top: 0});
  }
  window.addEventListener('hashchange', syncPanel);
  window.addEventListener('popstate', syncPanel);
  // Existing queue navigation uses pushState, which does not emit hashchange.
  document.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (!link) return;
    const href = link.getAttribute('href');
    if (href === '/#cookies' && location.pathname !== '/' && !event.defaultPrevented &&
        !event.button && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      history.pushState({}, '', href);
      window.dispatchEvent(new Event('hashchange'));
      return;
    }
    if (href === '#agent') setReaderPane('chat');
    if (href === '/' || href?.startsWith('/view/')) {
      // The queue router keeps '/' when already on the home pathname.
      // Remove a settings hash as part of returning to the home view.
      if (href === '/' && location.hash) history.pushState({}, '', '/');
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
