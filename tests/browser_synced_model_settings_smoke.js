// Run with playwright-cli run-code --filename against model_settings_browser_server.py.
async (page) => {
  const base='http://127.0.0.1:8009';
  const path='C:/Users/Ynchen/Desktop/VideoInsight Agent/output/playwright/';
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  const check=(condition,message)=>{if(!condition)throw new Error(message);};
  async function signIn(target,email) {
    await target.goto(base+'/login');
    await target.fill('#username',email);
    await target.fill('#password','model-fixture-password');
    await target.click('#loginSubmit');
    await target.waitForURL(base+'/');
    await target.click('a[href="#settings"].sidebar-nav-item');
    await target.waitForFunction(()=>!document.querySelector('#saveModelConfig').disabled);
  }
  await page.setViewportSize({width:1440,height:1050});
  await page.emulateMedia({reducedMotion:'reduce'});
  await signIn(page,'alice@example.test');
  await page.request.delete(base+'/llm/settings');
  await page.reload();
  await page.waitForFunction(()=>!document.querySelector('#saveModelConfig').disabled);
  await page.selectOption('#llmProvider','custom');
  await page.fill('#llmBaseUrl','https://models.example/v1');
  await page.fill('#llmApiKey','model-fixture-key');
  await page.click('#refreshModelList');
  await page.waitForFunction(()=>document.querySelector('#llmModelSelect').options.length===3);
  await page.selectOption('#llmModelSelect','real-model-b');
  check(await page.inputValue('#llmModel')==='real-model-b','list selection did not use real ID');
  await page.click('#saveModelConfig');
  await page.waitForFunction(()=>document.querySelector('#modelState').textContent.includes('real-model-b')&&document.querySelector('#llmApiKey').value==='');
  check(!await page.evaluate(()=>Object.values(localStorage).some(v=>v.includes('model-fixture-key'))),'key persisted in browser');
  await page.screenshot({path:path+'models-desktop.png',fullPage:true});
  await page.click('#testModelConfig');
  await page.waitForFunction(()=>document.querySelector('#modelMessage').textContent.includes('连接成功'));

  const browser=page.context().browser();
  const second=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
  const phone=await second.newPage();phone.on('pageerror',error=>errors.push(error.message));
  const third=await browser.newContext();
  const bob=await third.newPage();
  try {
    await signIn(phone,'alice@example.test');
    await phone.waitForFunction(()=>document.querySelector('#llmModel').value==='real-model-b');
    check(await phone.inputValue('#llmApiKey')==='','saved key returned on another device');
    check(!await phone.evaluate(()=>document.documentElement.scrollWidth>innerWidth),'mobile settings overflow');
    await phone.click('#refreshModelList');
    await phone.waitForFunction(()=>document.querySelector('#llmModelSelect').options.length===3);
    await phone.screenshot({path:path+'models-mobile.png',fullPage:true});
    await signIn(bob,'bob@example.test');
    check(!await (await bob.request.get(base+'/llm/settings')).json().then(v=>v.credential_saved),'Bob sees Alice configuration');
    await phone.fill('#llmModel','manual-model-id');
    await phone.click('#saveModelConfig');
    await phone.waitForFunction(()=>document.querySelector('#modelState').textContent.includes('manual-model-id'));
    await page.reload();
    await page.waitForFunction(()=>document.querySelector('#llmModel').value==='manual-model-id');
    await phone.fill('#llmApiKey','draft-key-that-must-be-cleared');
    await phone.fill('#llmBaseUrl','https://unsupported.example/v1');
    check(await phone.inputValue('#llmApiKey')==='','endpoint change retained draft key');
    check(await phone.locator('#llmModelSelect option').count()===1,'endpoint retained previous list');
    await phone.fill('#llmApiKey','model-fixture-key');
    await phone.click('#refreshModelList');
    await phone.waitForFunction(()=>document.querySelector('#modelListStatus').textContent.includes('拉取失败'));
    check(!await phone.locator('#llmModel').isDisabled(),'manual entry unavailable after catalog failure');
    await phone.screenshot({path:path+'models-unavailable-mobile.png',fullPage:true});
    await phone.reload();
    await phone.waitForFunction(()=>document.querySelector('#llmModel').value==='manual-model-id');
    await phone.click('#clearModelConfig');
    await phone.waitForFunction(()=>document.querySelector('#modelState').textContent.includes('未配置'));
    await page.reload();
    await page.waitForFunction(()=>document.querySelector('#modelState').textContent.includes('未配置'));
    check(errors.length===0,'page errors: '+errors.join('; '));
    return {passed:true,independentSessions:3,keyReturned:false,modelIds:true,manualFallback:true,mobileOverflow:false,pageErrors:errors.length};
  } finally {await second.close();await third.close();}
}
