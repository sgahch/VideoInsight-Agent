import assert from 'node:assert/strict';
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
  assert.equal(await page.evaluate(()=>document.querySelector('#transcriptOutput .transcript-time')?.textContent),'0:00–0:12');
 }
};
