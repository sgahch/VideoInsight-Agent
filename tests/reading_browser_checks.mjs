import assert from 'node:assert/strict';
// 搜索框可能随页面滚出视口，fill 会拒绝；用页面内赋值+input 事件代替。
const searchIn = (page, text) => page.evaluate((value) => {
  const input = document.querySelector('#transcriptSearch');
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}, text);
export const checks = {
 async shell(page, fixture) {
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.reload();
  await page.waitForFunction(()=>document.querySelectorAll('.queue-task-link').length>0,undefined,{timeout:20000});
  await page.evaluate(id=>document.querySelector(`a[data-task-id="${id}"]`).scrollIntoView({block:'center'}),fixture.tasks.timed);
  await page.click(`a[data-task-id="${fixture.tasks.timed}"]`);
  await page.waitForFunction(id=>document.querySelector('#taskId').textContent===id,fixture.tasks.timed,{timeout:15000});
  assert.ok((await page.url()).endsWith('/view/'+fixture.tasks.timed));
  await page.reload();
  await page.waitForFunction(id=>document.querySelector('#taskId').textContent===id,fixture.tasks.timed,{timeout:15000});
  assert.equal(await page.evaluate(()=>document.querySelectorAll('#chatInput').length),1);
  await page.click('#openWorkspaceSettings');
  assert.equal(await page.evaluate(()=>document.querySelector('#workspaceSettings').open),true);
  await page.click('#closeWorkspaceSettings');
  assert.equal(await page.evaluate(()=>document.activeElement.id),'openWorkspaceSettings');
  for(const width of [1440,390]){
   await page.cdp('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:width<600});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`overflow at ${width}`);
  }
  await page.cdp('Emulation.clearDeviceMetricsOverride');
 },
 async import(page,fixture){
  await page.goto(fixture.base_url);
  await page.waitForFunction(()=>!document.querySelector('#linkSubmit').disabled,undefined,{timeout:15000});
  await page.fill('#videoUrl','https://example.com/reading-import');
  await page.click('.import-modes button[data-mode="interview"]');
  await page.click('.import-types button[data-kind="file"]');
  await page.click('.import-types button[data-kind="link"]');
  assert.equal(await page.evaluate(()=>document.querySelector('#videoUrl').value),'https://example.com/reading-import');
  assert.equal(await page.evaluate(()=>document.querySelector('#linkMode').value),'interview');
  await page.click('.import-modes button[data-mode="summary"]');
  await page.click('.import-advanced summary');
  await page.evaluate(()=>{document.querySelector('#linkReal').checked=false});
  await page.click('#linkSubmit');
  await page.waitForFunction(()=>document.querySelector('#queueNotice').textContent.includes('已加入'),undefined,{timeout:20000});
  assert.equal(new URL(await page.url()).pathname,'/');
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.failed_partial);
  await page.waitForFunction(()=>document.querySelector('#taskStatusBadge').textContent==='失败',undefined,{timeout:15000});
  assert.equal(await page.evaluate(()=>document.querySelector('#regenerateBtn').disabled),true);
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.failed_complete);
  await page.waitForFunction(()=>!document.querySelector('#regenerateBtn').disabled,undefined,{timeout:15000});
  await page.click('#regenerateBtn');
  await page.waitForFunction(()=>document.querySelector('#taskDetailNotice a')!==null,undefined,{timeout:15000});
  assert.ok((await page.url()).endsWith(fixture.tasks.failed_complete));
 },
 async 'document-transport'(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(id=>document.querySelector('#taskId')?.textContent===id,fixture.tasks.timed,{timeout:15000});
  await page.waitForFunction(()=>(document.querySelector('#transcriptOutput')?.textContent||'').includes('先明确'),undefined,{timeout:15000});
  const documentLoads=()=>page.evaluate(()=>performance.getEntriesByType('resource').filter(e=>e.name.includes('/tasks/')&&e.name.endsWith('/document')).length);
  assert.equal(await documentLoads(),1,'同版本文档应只加载一次');
  await page.waitForTimeout(2600);
  assert.equal(await documentLoads(),1,'等待轮询窗口后不应重复加载同版本文档');
  const sizes=await page.evaluate(async({base,id})=>{
   const headers={'X-Client-Id':'reading-browser'};
   const text=u=>fetch(u,{headers}).then(r=>r.text());
   const [full,reading]=await Promise.all([text(`${base}/tasks/${id}`),text(`${base}/tasks/${id}?view=reading`)]);
   return {full:full.length,reading:reading.length,fullHasDoc:full.includes('先明确 Agent 的任务边界'),readingHasDoc:reading.includes('先明确 Agent 的任务边界')};
  },{base:fixture.base_url,id:fixture.tasks.timed});
  assert.equal(sizes.fullHasDoc,true,'full 视图应携带完整原文');
  assert.equal(sizes.readingHasDoc,false,'reading 视图不得携带原文');
  assert.ok(sizes.reading<sizes.full,'reading 响应应小于 full 响应');
  console.log(`document-transport bytes: full=${sizes.full} reading=${sizes.reading} saved=${sizes.full-sizes.reading}`);
  assert.equal(await page.evaluate(()=>document.querySelector('#transcriptOutput .reader-time')?.textContent.startsWith('0:00–')),true);
 },
 async reader(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(id=>document.querySelector('#taskId')?.textContent===id,fixture.tasks.timed,{timeout:15000});
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  const first=await page.evaluate(()=>({
   blocks:document.querySelectorAll('#transcriptOutput .reader-block').length,
   selects:document.querySelectorAll('#transcriptOutput .reader-select').length,
  }));
  assert.ok(first.blocks>=1&&first.blocks<=100,`timed 首屏块数异常: ${first.blocks}`);
  assert.ok(first.selects>=1,'整块选择必须是真实按钮');
  assert.equal(await page.evaluate(()=>document.querySelector('#subtitleSrt')?.hidden),false,
    '带时间戳文档应显示字幕下载入口');
  // 搜索把尾块带入渲染窗口后再验证时间按钮与不自动播放
  await searchIn(page, '第40句');
  await page.waitForFunction(()=>document.querySelector('#transcriptOutput mark')!==null,undefined,{timeout:5000});
  const timed=await page.evaluate(()=>({
   blocks:document.querySelectorAll('#transcriptOutput .reader-block').length,
   times:document.querySelectorAll('#transcriptOutput .reader-time').length,
  }));
  assert.ok(timed.blocks>=2,'搜索应把尾块加入窗口');
  assert.equal(timed.times,timed.blocks,'每个带时间块应有时间按钮');
  await page.evaluate(()=>{const buttons=document.querySelectorAll('#transcriptOutput .reader-time');buttons[buttons.length-1].click();});
  const media=await page.evaluate(()=>{const a=document.querySelector('#mediaAudio');return {paused:a.paused,currentTime:a.currentTime};});
  assert.equal(media.paused,true,'时间定位不能自动播放');
  assert.ok(media.currentTime>10,'时间按钮应真实定位到块起点');
  await searchIn(page, '停止条件');
  const search=await page.evaluate(()=>({count:document.querySelector('#transcriptMatchCount').textContent,marks:document.querySelectorAll('#transcriptOutput mark').length}));
  assert.equal(search.count,'1/1','字面搜索应命中一次');
  assert.ok(search.marks>=1,'命中应高亮');
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.long);
  await page.waitForFunction(id=>document.querySelector('#taskId')?.textContent===id,fixture.tasks.long,{timeout:15000});
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  const initial=await page.evaluate(()=>document.querySelectorAll('#transcriptOutput .reader-block').length);
  assert.ok(initial>=1&&initial<=100,`长稿首屏块数异常: ${initial}`);
  await searchIn(page, '第60段');
  await page.waitForFunction(()=>document.querySelector('#transcriptOutput mark')!==null,undefined,{timeout:5000});
  const tail=await page.evaluate(()=>({
   rendered:document.querySelectorAll('#transcriptOutput .reader-block').length,
   marked:document.querySelector('#transcriptOutput mark')?.closest('.reader-block')?.dataset.blockId||null,
  }));
  assert.ok(tail.rendered<=100,'长稿渲染窗口必须保持有界');
  assert.ok(tail.marked,'搜索应把命中尾块加入渲染窗口');
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.untimed);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  const untimed=await page.evaluate(()=>({times:document.querySelectorAll('#transcriptOutput .reader-time').length,blocks:document.querySelectorAll('#transcriptOutput .reader-block').length}));
  assert.equal(untimed.times,0,'无时间戳不得显示时间按钮');
  assert.equal(untimed.blocks,1);
  await searchIn(page, '工具');
  assert.ok(await page.evaluate(()=>document.querySelectorAll('#transcriptOutput mark').length)>=1,'无时间戳任务仍可定位文本');
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.no_media);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  const noMedia=await page.evaluate(()=>({blocks:document.querySelectorAll('#transcriptOutput .reader-block').length}));
  assert.equal(noMedia.blocks,1,'缺媒体任务仍可阅读原文');
  await page.evaluate(()=>document.querySelector('#transcriptOutput .reader-time')?.click());
 },
 async 'chat-focus'(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  await page.evaluate(()=>document.querySelector('#transcriptOutput .reader-select').click());
  await page.waitForFunction(()=>document.querySelector('#chatFocusCard')&&!document.querySelector('#chatFocusCard').hidden,undefined,{timeout:5000});
  const card=await page.evaluate(()=>document.querySelector('#chatFocusCard').textContent);
  assert.ok(card.includes('S1'),'附原文卡应显示选段编号');
  assert.ok(card.includes('先明确'),'附原文卡应显示所选文本');
  await page.fill('#chatInput','这段讲了什么？');
  await page.click('#sendChatBtn');
  await page.waitForFunction(()=>document.querySelectorAll('.evidence-source').length>0,undefined,{timeout:20000});
  const source=await page.evaluate(()=>document.querySelector('.evidence-source summary').textContent);
  assert.ok(source.startsWith('[S1]'),'回答来源应包含所附块 S1');
  const citation=await page.evaluate(()=>document.querySelector('.evidence-citation')?.textContent);
  assert.equal(citation,'[S1]');
  await page.click('#chatFocusCardRemove');
  assert.ok(await page.evaluate(()=>document.querySelector('#chatFocusCard').hidden),'移除后卡片应隐藏');
  await page.fill('#chatInput','还是没附原文地问一句。');
  await page.click('#sendChatBtn');
  await page.waitForFunction(()=>document.querySelectorAll('.chat-bubble.user').length>=2,undefined,{timeout:20000});
  assert.ok(true);
 },
 async 'reading-position'(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  await searchIn(page, '第40句');
  await page.waitForFunction(()=>document.querySelector('#transcriptOutput mark')!==null,undefined,{timeout:5000});
  await page.waitForTimeout(5600);
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(id=>document.querySelector('#taskId')?.textContent===id,fixture.tasks.timed,{timeout:15000});
  await page.waitForFunction(()=>document.querySelector('#restoreReadingBanner')&&!document.querySelector('#restoreReadingBanner').hidden,undefined,{timeout:10000});
  const banner=await page.evaluate(()=>document.querySelector('#restoreReadingLabel').textContent);
  assert.ok(banner.includes('S2'),`恢复提示应指向尾块: ${banner}`);
  await page.click('#restoreReadingBtn');
  await page.waitForFunction(()=>[...document.querySelectorAll('#transcriptOutput .reader-block')].some(b=>b.dataset.blockId==='S2'),undefined,{timeout:5000});
  const paused=await page.evaluate(()=>{const a=document.querySelector('#mediaAudio');return a.paused;});
  assert.equal(paused,true,'恢复不得自动播放');
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.no_media);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  await page.waitForTimeout(1200);
  const hidden=await page.evaluate(()=>document.querySelector('#restoreReadingBanner').hidden);
  assert.ok(hidden,'未读过的任务不应出现恢复提示');
 },
 async notes(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  await page.evaluate(()=>document.querySelector('#transcriptOutput .reader-select').click());
  await page.waitForFunction(()=>!document.querySelector('#chatFocusCard').hidden,undefined,{timeout:5000});
  await page.evaluate(()=>document.querySelector('#noteFromSelectionBtn').click());
  await page.waitForFunction(()=>document.querySelector('#noteEditorDialog')?.open===true,undefined,{timeout:5000});
  const quote=await page.evaluate(()=>document.querySelector('#noteQuote').textContent);
  assert.ok(/\[S\d+\]/.test(quote),'引用区应显示所选块');
  await page.fill('#noteTitle','Ego 验收笔记');
  await page.fill('#noteBody','这是一条通过真实浏览器保存的笔记。');
  await page.evaluate(()=>document.querySelector('#noteSaveBtn').click());
  await page.waitForFunction(()=>document.querySelector('#noteEditorDialog')?.open!==true,undefined,{timeout:10000});
  await page.evaluate(()=>document.querySelector('#notesSidebarLink').click());
  await page.waitForFunction(()=>document.querySelectorAll('.notes-row').length>0,undefined,{timeout:10000});
  const rows=await page.evaluate(()=>[...document.querySelectorAll('.notes-row h3')].map(h=>h.textContent));
  assert.ok(rows.includes('Ego 验收笔记'),'我的笔记列表应包含新笔记');
  await page.goto(fixture.base_url+'/notes');
  await page.waitForFunction(()=>document.querySelectorAll('.notes-row').length>0,undefined,{timeout:10000});
  const afterReload=await page.evaluate(()=>[...document.querySelectorAll('.notes-row h3')].map(h=>h.textContent));
  assert.ok(afterReload.includes('Ego 验收笔记'),'刷新后笔记仍在');
 },
 async 'responsive-a11y'(page,fixture){
  await page.goto(fixture.base_url);
  await page.evaluate(()=>localStorage.setItem('videoinsight_client_id','reading-browser'));
  await page.goto(fixture.base_url+'/view/'+fixture.tasks.timed);
  await page.waitForFunction(()=>document.querySelectorAll('#transcriptOutput .reader-block').length>0,undefined,{timeout:15000});
  for(const width of [1440,1280,820,390]){
   await page.cdp('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:false});
   await page.waitForTimeout(500);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`overflow at ${width}`);
   const path=`C:/Users/Ynchen/Desktop/VideoInsight Agent/.worktrees/reading-workspace/output/reading-workspace-screens/t9-${width}.png`;
   try{
    const shot=await page.screenshot({path});
    console.log(`t9 screenshot ${width}: ${shot}`);
   }catch{
    console.log(`t9 screenshot ${width}: retrying after capture failure`);
    const shot=await page.screenshot({path});
    console.log(`t9 screenshot ${width}: ${shot}`);
   }
  }
  // 手机：问答显示时原文隐藏，切回阅读恢复
  await page.cdp('Emulation.setDeviceMetricsOverride',{width:390,height:900,deviceScaleFactor:1,mobile:false});
  await page.waitForTimeout(500);
  assert.equal(await page.evaluate(()=>innerWidth),390,'视口应缩到 390');
  await page.evaluate(()=>window.readingWorkspace.setPane('chat'));
  await page.waitForFunction(()=>document.body.dataset.readerPane==='chat',undefined,{timeout:5000});
  assert.ok(await page.evaluate(()=>getComputedStyle(document.querySelector('.reading-article')).display==='none'),'手机问答显示时原文应隐藏');
  await page.evaluate(()=>window.readingWorkspace.setPane('read'));
  await page.waitForFunction(()=>document.body.dataset.readerPane==='read',undefined,{timeout:5000});
  assert.ok(await page.evaluate(()=>getComputedStyle(document.querySelector('.reading-article')).display!=='none'),'切回阅读应恢复原文');
  // 设置弹层焦点往返 + Escape
  await page.cdp('Emulation.clearDeviceMetricsOverride');
  await page.click('#openWorkspaceSettings');
  await page.waitForFunction(()=>document.querySelector('#workspaceSettings').open===true,undefined,{timeout:5000});
  await page.press('#workspaceSettings','Escape');
  await page.waitForFunction(()=>document.querySelector('#workspaceSettings').open===false,undefined,{timeout:5000});
  assert.equal(await page.evaluate(()=>document.activeElement.id),'openWorkspaceSettings','关闭设置后焦点应返回触发点');
  // 笔记弹层脏草稿保护：第一次 Escape 不丢，第二次放弃
  await page.evaluate(()=>{
   window.videoNotes.openEditor({taskId:null,anchor:null,answerExcerpt:''});
   document.querySelector('#noteTitle').value='未保存标题';
   document.querySelector('#noteBody').value='未保存正文';
   document.querySelector('#noteTitle').dispatchEvent(new Event('input'));
   document.querySelector('#noteBody').dispatchEvent(new Event('input'));
  });
  await page.waitForFunction(()=>document.querySelector('#noteEditorDialog')?.open===true,undefined,{timeout:5000});
  await page.press('#noteEditorDialog','Escape');
  await page.waitForFunction(()=>document.querySelector('#noteSaveStatus').textContent.includes('放弃草稿'),undefined,{timeout:5000});
  assert.equal(await page.evaluate(()=>document.querySelector('#noteEditorDialog').open),true,'第一次 Escape 不得丢草稿');
  await page.press('#noteEditorDialog','Escape');
  await page.waitForFunction(()=>document.querySelector('#noteEditorDialog').open===false,undefined,{timeout:5000});
 }
};
