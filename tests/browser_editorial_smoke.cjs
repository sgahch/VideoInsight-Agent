// With tests/workspace_browser_server.py. Uses an isolated loopback library.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
(async()=>{
  const browser=await chromium.launch();
  try{
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    page.setDefaultTimeout(4500);
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.addInitScript(()=>localStorage.setItem('videoinsight_client_id','workspace-preview'));
    await page.goto('http://127.0.0.1:18762/');
    const box=sel=>page.locator(sel).boundingBox();
    await page.waitForSelector('.queue-task-row');
    assert.ok((await box('.notion-sidebar')).width<=248);
    await page.click('#sidebarToggle');
    assert.ok((await box('.notion-sidebar')).width<=72);
    await page.reload();
    assert.ok((await box('.notion-sidebar')).width<=72);
    await page.click('#sidebarToggle');
    await page.locator('.queue-task-row[data-status=succeeded] .queue-task-link').first().click();
    await page.waitForSelector('#readerContent');
    const chat=await box('#agent'), handle=await box('#readerGrip');
    assert.ok(chat.y+chat.height<=900 && chat.x>=(await box('#readerContent')).x+(await box('#readerContent')).width);
    await page.mouse.move(handle.x+5,handle.y+50);
    await page.mouse.down(); await page.mouse.move(handle.x-150,handle.y+50);await page.mouse.up();
    assert.equal(Math.round((await box('#agent')).width),440);
    await page.press('#readerGrip','End');
    assert.equal(Math.round((await box('#agent')).width),340);
    await page.click('#hideAssistant');assert.equal(await box('#agent'),null);
    await page.click('#showAssistant');assert.ok(await box('#agent'));
    await page.press('#tab-summaryOutput','ArrowRight');
    assert.ok(await page.isVisible('#transcriptOutput'));
    assert.equal(await page.inputValue('#readingSize'),'16');
    await page.click('#readingSize');
    await page.selectOption('#readingSize','18');
    assert.equal(await page.locator('#transcriptOutput').evaluate(el=>getComputedStyle(el).fontSize),'18px');
    await page.click('#themeToggle');
    for(const width of [1920,1440,1366,1200,1024,768,600,390,320]){
      await page.setViewportSize({width,height:width===1920?1080:width===1440?900:width===768?1024:width<600?844:768});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth), 'reader overflow '+width);
      if(width<1200){
        await page.click('#readerChatTab');
        assert.ok(await page.isVisible('#chatInput'));
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth), 'chat overflow '+width);
        await page.click('#readerReadingTab');
      }
    }
    await page.setViewportSize({width:390,height:844});
    await page.emulateMedia({reducedMotion:"reduce",contrast:"more"});
    await page.click('#readingTools');
    await page.waitForSelector('#readingDialog[open]');
    assert.ok((await page.innerText('#readingActions')).includes('SRT'));
    assert.ok(await page.evaluate(()=>document.activeElement.closest('dialog')!==null));
    await page.keyboard.press("Escape");
    await page.waitForSelector('#readingDialog',{state:'hidden'});
    assert.equal(await page.evaluate(()=>document.activeElement.id),'readingTools');
    await page.click('#studyToggle');
    await page.click('[data-study-view=map]');
    await page.locator('markmap-view a[aria-label]').first().waitFor();
    await page.getByRole('button',{name:'放大',exact:true}).click();
    await page.getByRole('button',{name:'适应画布'}).click();
    await page.click('#newChatBtn');
    await page.waitForSelector('#videoUrl');
    assert.ok(await page.locator('#videoUrl').evaluate(el=>el===document.activeElement));
    for(const name of ['comments','login','account']){
      await page.goto('http://127.0.0.1:18762/static/'+name+'.html');
      assert.equal(await page.locator('html').getAttribute('data-theme'),'dark',name);
    }
    assert.deepEqual(errors,[]);
    console.log('PASS navigation, pointer & keyboard resize, collapse, type scale, tabs, dark theme, nine widths');
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});