(function (root) {
  'use strict';
  const escape = (value) => String(value).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function normalize(sources, taskId) {
    const seen = new Set();
    return (Array.isArray(sources) ? sources : []).slice(0, 32).flatMap((s) => {
      if (!s || s.task_id !== taskId || !/^S[1-9]\d{0,6}$/.test(s.id) || seen.has(s.id) || typeof s.text !== 'string') return [];
      seen.add(s.id);
      const timed = typeof s.start === 'number' && typeof s.end === 'number' && Number.isFinite(s.start) && Number.isFinite(s.end) && s.start >= 0 && s.end > s.start;
      return [{id:s.id, task_id:taskId, text:s.text.slice(0, 2000), start:timed?s.start:null, end:timed?s.end:null}];
    });
  }
  function parts(text, sources, taskId) {
    const allowed = new Map(normalize(sources,taskId).map((s)=>[s.id,s]));
    return String(text).split(/(\[S\d+\])/g).filter(Boolean).map((text)=>({text,source:allowed.get(text.slice(1,-1))}));
  }
  function timestamp(seconds) {
    const n=Math.floor(seconds), h=Math.floor(n/3600), m=Math.floor(n%3600/60), s=String(n%60).padStart(2,'0');
    return h?`${h}:${String(m).padStart(2,'0')}:${s}`:`${m}:${s}`;
  }
  function panelHTML(sources,taskId,prefix,canSeek=true) {
    prefix=String(prefix).replace(/[^a-zA-Z0-9_-]/g,'');
    return normalize(sources,taskId).map((s)=>`<details id="${prefix}-${s.id}" class="evidence-source"><summary>[${s.id}] ${s.start===null?'无时间戳':timestamp(s.start)+'–'+timestamp(s.end)}</summary><p>${escape(s.text)}</p>${s.start===null||!canSeek?'':`<button type="button" class="mini-btn" data-evidence-seek="${s.id}">定位到 ${timestamp(s.start)}</button>`}</details>`).join('');
  }
  function seek(media,source) {
    if (!media || media.hidden || !source || typeof source.start!=='number' || !Number.isFinite(source.start) || source.start<0) return false;
    try { media.currentTime=Number.isFinite(media.duration)&&media.duration>0?Math.min(source.start,media.duration):source.start; return true; } catch { return false; }
  }
  let sequence=0;
  function decorate(container,sources,{taskId,onSeek}={}) {
    const clean=normalize(sources,taskId);
    if (!container || !clean.length) return;
    const doc=container.ownerDocument, prefix=`evidence-${++sequence}`;
    const walker=doc.createTreeWalker(container,4), nodes=[];
    while(walker.nextNode()) if (!walker.currentNode.parentElement.closest('pre,code,a,button')) nodes.push(walker.currentNode);
    for(const node of nodes) {
      const tokens=parts(node.textContent,clean,taskId);
      if(!tokens.some(p=>p.source)) continue;
      const fragment=doc.createDocumentFragment();
      for(const part of tokens) {
        if(!part.source) { fragment.append(doc.createTextNode(part.text)); continue; }
        const button=doc.createElement('button');
        button.type='button'; button.className='evidence-citation'; button.textContent=part.text;
        button.addEventListener('click',()=>{const target=doc.getElementById(`${prefix}-${part.source.id}`); if(target){target.open=true;target.scrollIntoView({block:'nearest'});}});
        fragment.append(button);
      }
      node.replaceWith(fragment);
    }
    const panel=doc.createElement('section');
    panel.className='evidence-panel'; panel.setAttribute('aria-label','本轮回答的视频原文来源');
    const heading=doc.createElement('p'); heading.className='evidence-heading'; heading.textContent='视频原文来源 · 点击展开核对';
    panel.append(heading);
    const list=doc.createElement('div'); list.innerHTML=panelHTML(clean,taskId,prefix,typeof onSeek==='function'); panel.append(list);
    panel.addEventListener('click',(event)=>{const button=event.target.closest('[data-evidence-seek]');if(!button)return;const source=clean.find(s=>s.id===button.dataset.evidenceSeek);if(source&&onSeek)onSeek(source.start);});
    container.append(panel);
  }
  root.VideoEvidence={normalize,parts,panelHTML,seek,decorate};
})(typeof window!=='undefined'?window:globalThis);
