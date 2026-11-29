(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.VideoImport=api})(globalThis,function(){
 'use strict';
 function create({submitLink=async()=>{},submitFile=async()=>{},storage,owner='anonymous',onChange=()=>{},onStorageError=()=>{}}={}){
  if(storage===undefined)try{storage=globalThis.sessionStorage}catch{onStorageError()}
  let busy=false;let draft={kind:'link',url:'',file:null,mode:'summary',withComments:true};
  const key=()=>`videoinsight:import:${owner}`;
  function load(){try{const value=JSON.parse(storage?.getItem(key())||'null');if(value&&typeof value==='object'){draft.url=typeof value.url==='string'?value.url:'';draft.mode=['summary','transcript','interview'].includes(value.mode)?value.mode:'summary';draft.kind=value.kind==='file'?'file':'link';draft.withComments=value.withComments!==false}}catch{onStorageError()}}
  function changed(){try{storage?.setItem(key(),JSON.stringify({...draft,file:undefined}))}catch{onStorageError()}onChange({...draft,busy})}
  load();
  return {
   getDraft:()=>({...draft,withComments:draft.kind==='link'&&draft.withComments}),
   setUrl(value){draft.url=String(value);changed()},setFile(file){draft.file=file||null;changed()},
   setKind(kind){draft.kind=kind==='file'?'file':'link';changed()},
   setMode(mode){draft.mode=['summary','transcript','interview'].includes(mode)?mode:'summary';changed()},
   setComments(value){draft.withComments=!!value;changed()},setBusy(value){busy=!!value;onChange({...draft,busy})},
   setOwner(value){if(owner===value)return;owner=value;draft={kind:'link',url:'',file:null,mode:'summary',withComments:true};load();changed()},
   reset(){draft={kind:'link',url:'',file:null,mode:'summary',withComments:true};changed()},
   async submit(){if(busy)return;busy=true;onChange({...draft,busy});try{return await(draft.kind==='file'?submitFile:submitLink)({...draft,withComments:draft.kind==='link'&&draft.withComments})}finally{busy=false;onChange({...draft,busy})}},
   dispose(){busy=false}
  };
 }
 function mount({document:doc,owner,submitLink,submitFile}){
  const section=doc.getElementById('workspace'),upload=doc.getElementById('uploadForm').closest('.card-panel'),link=doc.getElementById('linkForm').closest('.card-panel');
  section.classList.add('unified-import');
  const make=(tag,cls,text)=>{const el=doc.createElement(tag);if(cls)el.className=cls;if(text)el.textContent=text;return el};
  const typeBar=make('div','import-types'),modes=make('div','import-modes'),advanced=make('details','import-advanced');
  const summary=make('summary','','评论与高级选项');advanced.append(summary);
  const provider=doc.getElementById('asrProvider')?.closest('.card-panel');if(provider)advanced.append(provider);
  for(const id of ['uploadRealRow','linkRealRow']){const el=doc.getElementById(id);if(el)advanced.append(el)}
  for(const id of ['uploadMode','linkMode'])doc.getElementById(id)?.closest('.form-group')?.setAttribute('hidden','');
  upload.querySelector('.card-header')?.setAttribute('hidden','');link.querySelector('.card-header')?.setAttribute('hidden','');
  section.prepend(typeBar);section.append(modes,advanced);
  const commentLabel=make('label','import-comment-option'),comments=make('input');comments.type='checkbox';comments.id='analyzeComments';comments.checked=true;commentLabel.append(comments,doc.createTextNode(' 同时采集平台评论（若支持）'));advanced.append(commentLabel);
  let controller;
  const paint=draft=>{
   if(!draft.file){doc.getElementById('mediaFile').value='';doc.getElementById('fileName').textContent='点击或拖入音视频文件';}
   upload.hidden=draft.kind!=='file';link.hidden=draft.kind!=='link';commentLabel.hidden=draft.kind!=='link';comments.checked=draft.withComments;
   for(const button of typeBar.children)button.setAttribute('aria-pressed',String(button.dataset.kind===draft.kind));
   for(const button of modes.children)button.setAttribute('aria-pressed',String(button.dataset.mode===draft.mode));
   for(const id of ['uploadMode','linkMode'])doc.getElementById(id).value=draft.mode;
   const url=doc.getElementById('videoUrl');if(doc.activeElement!==url)url.value=draft.url;
  };
  controller=create({owner,submitLink,submitFile,onChange:paint,onStorageError:()=>{const notice=doc.getElementById('storageNotice');notice.hidden=false;notice.textContent='浏览器未允许保存导入草稿，本页仍可正常使用。'}});
  for(const [kind,title]of[['link','视频链接'],['file','本地文件']]){const button=make('button','mini-btn',title);button.type='button';button.dataset.kind=kind;button.addEventListener('click',()=>controller.setKind(kind));typeBar.append(button)}
  for(const [mode,title]of[['transcript','逐字稿'],['summary','视频总结'],['interview','面经提取']]){const button=make('button','mini-btn',title);button.type='button';button.dataset.mode=mode;button.addEventListener('click',()=>{controller.setMode(mode);for(const id of ['uploadMode','linkMode'])doc.getElementById(id).dispatchEvent(new Event('change',{bubbles:true}))});modes.append(button)}
  comments.addEventListener('change',()=>controller.setComments(comments.checked));
  doc.getElementById('videoUrl').addEventListener('input',event=>controller.setUrl(event.target.value));
  doc.getElementById('mediaFile').addEventListener('change',event=>controller.setFile(event.target.files?.[0]));
  paint({...controller.getDraft(),busy:false});return controller;
 }
 return {create,mount};
});
