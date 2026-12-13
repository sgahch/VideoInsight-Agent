/* Only presentation preferences live here. Task and account state stay in app.js. */
(() => {
  const byId = id => document.getElementById(id);
  const shell = document.body;
  const desktop = matchMedia('(min-width:1200px)');
  const grip = byId('readerGrip');
  const side = byId('sidebarToggle');
  const open = byId('showAssistant');
  const close = byId('hideAssistant');
  const messages = byId('chatMessages');
  const latest = byId('latestReply');
  const size = byId('readingSize');
  function preference(key, value) {
    try {
      if (value === undefined) return localStorage.getItem('vi.layout.' + key);
      localStorage.setItem('vi.layout.' + key, value);
    } catch { /* Session-only preferences when storage is unavailable. */ }
  }
  function navigation(compact) {
    shell.classList.toggle('nav-compact', compact);
    side.setAttribute('aria-expanded', String(!compact));
    side.title = compact ? '展开侧栏' : '折叠侧栏';
    side.setAttribute('aria-label', side.title);
  }
  document.querySelectorAll('.sidebar-nav-item').forEach(link => {
    const label = Array.from(link.childNodes).find(n=>n.nodeType===3 && n.textContent.trim());
    if (!label) return;
    link.title = label.textContent.trim();
    link.setAttribute('aria-label',link.title);
    const span = document.createElement('span');
    span.textContent = link.title;
    span.className = 'nav-label';
    label.replaceWith(span);
  });
  navigation(preference('nav')==='compact');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  function reveal(node) {
    if (!motion.matches && node.animate) {
      node.animate([{opacity:.55, transform:'translateX(-6px)'}, {opacity:1,transform:'none'}],
        {duration:240,easing:'ease-out'});
    }
  }
  side.onclick = () => {
    navigation(!shell.classList.contains('nav-compact'));
    reveal(side.closest('.notion-sidebar'));
    preference('nav',shell.classList.contains('nav-compact') ? 'compact' : 'full');
  };
  function showChat(show) {
    shell.classList.toggle('assistant-closed', !show);
    open.setAttribute('aria-expanded', String(show));
  }
  function toggleChat(show) {
    showChat(show);
    if(show) reveal(byId("agent"));
    preference('chat',show ? 'open' : 'closed');
    (show ? byId('chatInput') : open).focus({preventScroll:true});
  }
  open.onclick=()=>toggleChat(true);
  close.onclick=()=>toggleChat(false);
  const syncChat = () => showChat(location.hash === '#agent' || preference('chat') !== 'closed');
  for(const event of ['hashchange','workspace:navigate','popstate']) window.addEventListener(event, syncChat);
  document.querySelector('nav a[href="#agent"]').addEventListener('click',()=>showChat(true));
  syncChat();

  let width;
  function resize(value, persist=false) {
    width=Math.round(Math.min(440,Math.max(340,value)));
    shell.style.setProperty('--assistant-size',width+'px');
    grip.setAttribute('aria-valuenow',width);
    grip.setAttribute('aria-valuetext',width+' 像素');
    if (persist) preference('width', String(width));
  }
  resize(Number(preference('width')) || 376);
  let drag;
  grip.onpointerdown=e=>{
    if (!desktop.matches || e.button!==0 || !e.isPrimary) return;
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    drag = {start:e.clientX,width,id:e.pointerId};
    shell.classList.add('resizing-reader');
  };
  grip.onpointermove=e=>{
    if(drag?.id===e.pointerId) resize(drag.width + drag.start - e.clientX);
  };
  grip.onlostpointercapture=()=>{
    drag=null;
    shell.classList.remove('resizing-reader');
    resize(width,true);
  };
  grip.ondblclick=()=>resize(376,true);
  grip.onkeydown=e=>{
    const keys={ArrowRight:width-12,ArrowLeft:width+12,Home:440,End:340};
    if (!Object.hasOwn(keys,e.key)) return;
    e.preventDefault();
    resize(keys[e.key],true);
  };
  const font=preference('size');
  if (['15','16','18','20'].includes(font)) size.value=font;
  const typeScale=()=>shell.style.setProperty('--reading-size',size.value+'px');
  size.onchange=()=>{ typeScale(); preference('size',size.value); };
  typeScale();

  // Keep a position per panel in the current document. Never persist transcripts.
  const positions=new Map();
  for (const tab of document.querySelectorAll('.tab-btn')) {
    tab.addEventListener('click',()=>{
      const previous=document.querySelector('.tab-btn.active');
      const current=byId(tab.dataset.target);
      if(previous===tab) return;
      if(previous) positions.set(previous.dataset.target, byId(previous.dataset.target).scrollTop);
      requestAnimationFrame(()=>{if(current.offsetHeight) current.scrollTop=positions.get(current.id)||0;});
    },true);
  }
  new MutationObserver(()=>{
    if(shell.dataset.detailLoading) {
      positions.clear();
      latest.hidden=true;
      for(const panel of document.querySelectorAll('.output-box')) panel.scrollTop=0;
    }
  }).observe(shell,{attributes:true,attributeFilter:['data-detail-loading']});
  for (const list of document.querySelectorAll('.tab-nav, .reader-pane-tabs')) {
    const tabs=Array.from(list.querySelectorAll('[role=tab]'));
    list.addEventListener('keydown',e=>{
      const index=tabs.indexOf(e.target);
      const move={ArrowLeft:index-1, ArrowRight:index+1, Home:0, End:tabs.length-1};
      if(index<0 || !Object.hasOwn(move,e.key)) return;
      e.preventDefault();
      const next=tabs[(move[e.key]+tabs.length)%tabs.length];
      next.click(); next.focus({preventScroll:true});
      next.scrollIntoView({block:'nearest',inline:'nearest'});
    });
  }
  messages.addEventListener('click',e=>{
    const action=e.target.closest('button[data-draft]');
    if (!action) return;
    const input=byId('chatInput');
    input.value=action.dataset.draft;
    input.focus();
  });
  // Proxy actions without detaching controls used by the media and copy handlers.
  const dialog = byId('readingDialog');
  const tools = byId('readingActions');
  function dismiss() {
    if (!dialog.open || dialog.classList.contains('closing')) return;
    const finish = () => {
      dialog.classList.remove('closing');
      dialog.close();
    };
    if (motion.matches || !dialog.animate) return finish();
    dialog.classList.add('closing');
    dialog.animate([{opacity:1}, {opacity:0,transform:'translateY(8px)'}],
      {duration:220,easing:'ease-in'}).finished.then(finish,finish);
  }
  byId('readingTools').onclick = () => {
    tools.replaceChildren();
    const transcript = document.querySelector('[data-target="transcriptOutput"].active');
    const actions = [byId(transcript && !byId('transcriptToolbar').hidden ? 'copyTranscriptBtn' : 'copyPanelBtn'),
      ...document.querySelectorAll('#mediaPanel:not([hidden]) .media-actions a:not([hidden])')];
    if (transcript) {
      const hint = document.querySelector('.transcript-toolbar-hint');
      if (!byId('transcriptToolbar').hidden && hint?.textContent) {
        const description = document.createElement('p');
        description.textContent = hint.textContent;
        tools.append(description);
      }
      actions.push(byId('expandPanelBtn'));
    }
    for (const original of actions) {
      if (original.hidden || original.disabled) continue;
      const proxy = document.createElement('button');
      proxy.type='button';
      proxy.textContent=original.textContent.trim();
      proxy.onclick=()=>{
        // Clipboard and file downloads must run during the user gesture.
        original.click();
        dismiss();
      };
      tools.append(proxy);
    }
    if (!tools.childElementCount) tools.textContent='当前没有可复制或下载的内容。';
    dialog.showModal();
  };
  byId('dismissTools').onclick=()=>dismiss();
  dialog.oncancel=e=>{e.preventDefault();dismiss();};
  dialog.onclick=e=>{
    if (e.target!==dialog) return;
    const rect=dialog.getBoundingClientRect();
    if(e.clientX<rect.left || e.clientX>rect.right || e.clientY<rect.top || e.clientY>rect.bottom) dismiss();
  };
  window.addEventListener('popstate',()=>dismiss());
  new MutationObserver(() => {
    document.querySelectorAll('markmap-view').forEach(map =>
      map.setAttribute('color-scheme',document.documentElement.dataset.theme));
  }).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
  const viewport = window.visualViewport;
  function fitKeyboard() {
    if (!viewport || desktop.matches || document.activeElement !== byId('chatInput')) {
      shell.style.removeProperty('--chat-viewport');
      return;
    }
    shell.style.setProperty('--chat-viewport',Math.round(viewport.height)+'px');
    requestAnimationFrame(()=>byId('chatInput').scrollIntoView({block:'nearest'}));
  }
  viewport?.addEventListener('resize',fitKeyboard);
  byId('chatInput').addEventListener('focus',fitKeyboard);
  byId('chatInput').addEventListener('blur',fitKeyboard);
  const updateLatest = () => {
    latest.hidden=messages.scrollHeight-messages.clientHeight-messages.scrollTop<72;
  };
  messages.addEventListener('scroll', updateLatest, {passive:true});
  new ResizeObserver(updateLatest).observe(messages);
  latest.onclick=()=>{messages.scrollTop=messages.scrollHeight;};
})();
