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
 }
};
