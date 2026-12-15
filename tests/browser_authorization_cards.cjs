// Synthetic HTTPS origin. Intercept all requests. Never send credentials to the API.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
(async()=>{
  const browser=await chromium.launch();
  try{
    const page=await browser.newPage({viewport:{width:1440,height:900}});
    page.setDefaultTimeout(6000);
    const platforms=["ks","dy","bili","youtube"].map(platform=>({platform,status:"missing"}));
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    let sent=0;
    await page.route("**/*",async route=>{
      const request=route.request();
      const url=new URL(request.url());
      if(url.hostname!=="workspace.invalid") return route.abort();
      if(url.pathname==="/cookies/platforms") return route.fulfill({json:{platforms}});
      if(url.pathname==="/cookies/platforms/dy/verify") {
        assert.equal(request.method(),"POST");
        assert.equal(request.postDataJSON().content,"synthetic-input");
        sent++;
        platforms[1].status="active";
        return route.fulfill({json:platforms[1]});
      }
      if(request.method()!=="GET") return route.abort();
      const response=await route.fetch({url:"http://127.0.0.1:18762"+url.pathname+url.search});
      return route.fulfill({response});
    });
    await page.goto("https://workspace.invalid/#cookies");
    await page.waitForSelector("#cookieText-dy:enabled");
    assert.equal(await page.locator(".platform-cookie-card:visible").count(),4);
    for(const width of [1920,1440,1366,1024,768,390,320]){
      await page.setViewportSize({width,height:900});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"cookie cards overflow "+width);
    }
    await page.fill("#cookieText-dy","synthetic-input");
    await page.click('[data-cookie-platform=dy] [data-cookie-submit]');
    await page.waitForSelector('[data-cookie-platform=dy] [data-status=active]');
    assert.equal(sent,1);
    assert.equal(await page.inputValue("#cookieText-dy"),"");
    assert.ok(await page.evaluate(()=>![document.body.innerText,JSON.stringify(localStorage)].join("").includes("synthetic-input")));
    assert.deepEqual(errors,[]);
    console.log("PASS four cards, isolated HTTPS fixture, submit and clear, seven viewports");
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
