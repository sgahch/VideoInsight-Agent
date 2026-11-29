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
 }
};
