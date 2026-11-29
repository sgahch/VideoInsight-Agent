(function (root) {
  'use strict';
  const escape = (value) => String(value).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const ID_RE = /^S[1-9]\d{0,6}$/;
  function normalize(sources, taskId) {
    const seen = new Set();
    return (Array.isArray(sources) ? sources : []).slice(0, 32).flatMap((s) => {
      if (!s || s.task_id !== taskId || !ID_RE.test(s.id) || seen.has(s.id) || typeof s.text !== 'string') return [];
      seen.add(s.id);
      const timed = typeof s.start === 'number' && typeof s.end === 'number' && Number.isFinite(s.start) && Number.isFinite(s.end) && s.start >= 0 && s.end > s.start;
      const versionOk = typeof s.document_version === 'string' && s.document_version.length >= 1 && s.document_version.length <= 128;
      const idsOk = versionOk && Array.isArray(s.block_ids) && s.block_ids.length > 0 && s.block_ids.length <= 32
        && s.block_ids.every((id) => typeof id === 'string' && ID_RE.test(id))
        && new Set(s.block_ids).size === s.block_ids.length;
      return [{id:s.id, task_id:taskId, text:s.text.slice(0, 2000), start:timed?s.start:null, end:timed?s.end:null,
        document_version:versionOk&&idsOk?s.document_version:null, block_ids:versionOk&&idsOk?[...s.block_ids]:[]}];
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
  function anchorOf(source) {
    return source.document_version && source.block_ids.length
      ? {document_version:source.document_version, block_ids:source.block_ids}
      : null;
  }
  function panelHTML(sources, taskId, prefix, options = {}) {
    prefix = String(prefix).replace(/[^a-zA-Z0-9_-]/g,'');
    const documentVersion = typeof options.documentVersion === 'string' ? options.documentVersion : null;
    return normalize(sources,taskId).map((s) => {
      const anchor = anchorOf(s);
      const mismatch = Boolean(anchor && documentVersion && anchor.document_version !== documentVersion);
      const locate = anchor
        ? `<button type="button" class="mini-btn" data-evidence-locate="${s.id}"${mismatch?' disabled':''}>定位原文</button>${mismatch?'<span class="evidence-note">原文版本已变化，仅展示快照</span>':''}`
        : '<span class="evidence-note">历史引用无可验证原文，仅展示快照</span>';
      const seek = s.start === null
        ? '<span class="evidence-note">无时间戳</span>'
        : `<button type="button" class="mini-btn" data-evidence-seek="${s.id}">定位到 ${timestamp(s.start)}</button>`;
      return `<details id="${prefix}-${s.id}" class="evidence-source"><summary>[${s.id}] ${s.start===null?'无时间戳':timestamp(s.start)+'–'+timestamp(s.end)}</summary><p>${escape(s.text)}</p><span class="evidence-actions">${seek}${locate}</span></details>`;
    }).join('');
  }
  function seek(media,source) {
    if (!media || media.hidden || !source || typeof source.start!=='number' || !Number.isFinite(source.start) || source.start<0) return false;
    try { media.currentTime=Number.isFinite(media.duration)&&media.duration>0?Math.min(source.start,media.duration):source.start; return true; } catch { return false; }
  }
  let sequence=0;
  function decorate(container,sources,{taskId,onSeek,onLocate,documentVersion}={}) {
    const clean=normalize(sources,taskId);
    if (!container || !clean.length) return;
    const doc=container.ownerDocument || container.doc || (typeof document!=='undefined'?document:null);
    const prefix=`evidence-${++sequence}`;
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
    const list=doc.createElement('div');
    for(const source of clean) {
      const details=doc.createElement('details');
      details.id=`${prefix}-${source.id}`; details.className='evidence-source';
      const summary=doc.createElement('summary');
      summary.textContent=`[${source.id}] ${source.start===null?'无时间戳':timestamp(source.start)+'–'+timestamp(source.end)}`;
      details.append(summary);
      const text=doc.createElement('p'); text.textContent=source.text; details.append(text);
      const actions=doc.createElement('span'); actions.className='evidence-actions';
      if (source.start!==null) {
        const seekBtn=doc.createElement('button');
        seekBtn.type='button'; seekBtn.className='mini-btn'; seekBtn.textContent=`定位到 ${timestamp(source.start)}`;
        seekBtn.addEventListener('click',()=>{if(onSeek)onSeek(source.start)});
        actions.append(seekBtn);
      } else {
        const note=doc.createElement('span'); note.className='evidence-note'; note.textContent='无时间戳';
        actions.append(note);
      }
      const anchor=anchorOf(source);
      const mismatch=Boolean(anchor&&typeof documentVersion==='string'&&anchor.document_version!==documentVersion);
      if (anchor) {
        const locateBtn=doc.createElement('button');
        locateBtn.type='button'; locateBtn.className='mini-btn'; locateBtn.dataset.evidenceLocate=source.id; locateBtn.textContent='定位原文';
        locateBtn.disabled=Boolean(mismatch);
        locateBtn.addEventListener('click',()=>{if(!mismatch&&onLocate)onLocate(anchor)});
        actions.append(locateBtn);
        if (mismatch) {
          const note=doc.createElement('span'); note.className='evidence-note'; note.textContent='原文版本已变化，仅展示快照';
          actions.append(note);
        }
      } else {
        const note=doc.createElement('span'); note.className='evidence-note'; note.textContent='历史引用无可验证原文，仅展示快照';
        actions.append(note);
      }
      details.append(actions);
      list.append(details);
    }
    panel.append(list);
    container.append(panel);
  }
  root.VideoEvidence={normalize,parts,panelHTML,seek,decorate};
})(typeof window!=='undefined'?window:globalThis);
