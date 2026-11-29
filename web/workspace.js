(function(root,factory){
 const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.VideoWorkspace=api;
 if(root.document?.querySelector('.app-layout'))root.readingWorkspace=api.mount(root.document);
})(typeof globalThis!=='undefined'?globalThis:this,function(){
 'use strict';
 function create({document:doc=globalThis.document,onPaneChange=()=>{}}={}){
  let pane='read',trigger=null;const dialog=doc.getElementById('workspaceSettings');
  const closeSettings=()=>{dialog?.close();trigger?.focus();trigger=null};
  dialog?.addEventListener('cancel',event=>{event.preventDefault();closeSettings()});
  const showNotes=()=>{
   doc.body.dataset.view='notes';
   if(globalThis.location?.pathname!=='/notes')globalThis.history?.pushState({},'','/notes');
   window.videoNotes?.showLibrary?.({});
  };
  return {
   setView(view){doc.body.dataset.view=view},
   showNotes,
   setPane(next){if(!['read','chat','notes'].includes(next)||next===pane)return;pane=next;doc.body.dataset.readerPane=next;onPaneChange(next)},
   openSettings(section='model'){
    if(!dialog)return false;trigger=doc.activeElement;
    const ids={model:'settingsModel',asr:'settingsAsr',platform:'settingsPlatform',account:'settingsAccount'};
    if(doc.querySelectorAll)for(const panel of doc.querySelectorAll('[data-settings-panel]'))panel.hidden=panel.id!==(ids[section]||ids.model);
    if(!dialog.open)dialog.showModal();
    const panel=doc.getElementById(ids[section]||ids.model);panel?.focus?.();return true;
   },closeSettings,dispose(){if(dialog?.open)closeSettings()}
  };
 }
 function mount(doc){
  doc.body.classList.add('reading-workspace');doc.body.dataset.readerPane='read';
  const make=(tag,className,text)=>{const el=doc.createElement(tag);if(className)el.className=className;if(text)el.textContent=text;return el};
  const main=doc.querySelector('.main-canvas'),side=doc.querySelector('.notion-sidebar');
  const dialog=make('dialog','workspace-settings');dialog.id='workspaceSettings';
  const header=make('div','settings-heading');header.append(make('h2','','设置'));
  const close=make('button','mini-btn','关闭');close.id='closeWorkspaceSettings';close.type='button';header.append(close);dialog.append(header);
  const tabs=make('nav','settings-tabs');tabs.setAttribute('aria-label','设置分类');dialog.append(tabs);
  const sections=[['model','模型服务','settings'],['asr','语音转写',null],['platform','平台登录','cookies'],['account','账号', 'auth']];
  for(const [key,label,id] of sections){
   const button=make('button','mini-btn',label);button.type='button';button.dataset.settingsSection=key;tabs.append(button);
   const panel=make('div','settings-panel');panel.id='settings'+key[0].toUpperCase()+key.slice(1);panel.dataset.settingsPanel='';panel.tabIndex=-1;
   if(id&&doc.getElementById(id))panel.append(doc.getElementById(id));
   if(key==='asr'){const details=doc.getElementById('asrSettingsForm')?.closest('details');if(details){details.open=true;panel.append(details)}}
   if(key==='account'){const a=make('a','btn btn-secondary','账号与密码设置');a.href='/account';panel.prepend(a)}
   dialog.append(panel);
  }
  doc.body.append(dialog);const workspace=create({document:doc});close.addEventListener('click',workspace.closeSettings);
  for(const button of tabs.children)button.addEventListener('click',()=>workspace.openSettings(button.dataset.settingsSection));
  const nav=side.querySelector('nav');
  for(const a of [...nav.querySelectorAll('a')])if(a.id!=='queueHomeLink')a.hidden=true;
  const home=doc.getElementById('queueHomeLink');home.textContent='资料库';
  const noteLink=make('a','sidebar-nav-item','我的笔记');noteLink.id='notesSidebarLink';noteLink.href='/notes';noteLink.addEventListener('click',event=>{event.preventDefault();workspace.showNotes()});nav.append(noteLink);
  const open=make('button','sidebar-nav-item','设置');open.id='openWorkspaceSettings';open.type='button';open.addEventListener('click',()=>workspace.openSettings('model'));nav.append(open);
  const brand=side.querySelector('.brand-title');if(brand)brand.textContent='VideoInsight';
  const theme=doc.getElementById('themeToggle');if(theme)theme.parentElement.hidden=true;
  side.querySelector('.info-card')?.setAttribute('hidden','');
  const title=doc.getElementById('queueTitle');if(title)title.textContent='最近阅读';
  const hero=make('header','import-hero');hero.id='importHero';hero.append(make('p','eyebrow','你的个人视频学习空间'),make('h1','','想先读懂哪段视频？'),make('p','','导入资料，核对原文，留下自己的理解。'));
  const input=doc.getElementById('workspace');main.prepend(hero,input);
  doc.querySelector('.platform-showcase')?.setAttribute('hidden','');
  const reader=make('section','reading-layout');reader.id='readingLayout';
  const paneTabs=make('nav','mobile-reading-tabs');paneTabs.setAttribute('aria-label','阅读区域');
  for(const [key,label] of [['read','阅读'],['chat','问答'],['notes','笔记']]){const b=make('button','mini-btn',label);b.type='button';b.dataset.readerPane=key;b.addEventListener('click',()=>key==='notes'?workspace.showNotes():workspace.setPane(key));paneTabs.append(b)}
  const article=make('article','reading-article');article.id='readingArticle';const inspector=make('aside','reading-inspector');inspector.id='readingInspector';
  const detailHeader=doc.getElementById('taskDetailHeader');article.append(detailHeader);
  const detailSections=[...doc.querySelectorAll('section[data-task-detail]')];
  const player=doc.getElementById('mediaPanel');if(player)article.append(player);
  if(detailSections[1])article.append(detailSections[1]);
  const diagnostics=make('details','task-diagnostics');diagnostics.id='taskDiagnostics';diagnostics.append(make('summary','','任务详情与诊断'));
  if(detailSections[0])diagnostics.append(detailSections[0]);
  const pool=doc.querySelector('.queue-pool');if(pool)diagnostics.append(pool);
  const raw=doc.getElementById('rawOutput');if(raw){const rawButton=make('button','mini-btn','查看完整 JSON');rawButton.id='showRawResult';rawButton.type='button';rawButton.addEventListener('click',()=>doc.querySelector('[data-target="rawOutput"]')?.click());diagnostics.append(rawButton,raw)}
  article.append(diagnostics);
  const agent=doc.getElementById('agent');inspector.append(agent);
  const agentTitle=agent.querySelector('.card-title');if(agentTitle)agentTitle.textContent='AI 问答';
  reader.append(paneTabs,article,inspector);main.append(reader);
  return workspace;
 }
 return {create,mount};
});
