// Run with tests/workspace_browser_server.py. Only the identity and comment API are fixtures.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch();
  try {
    for (const width of [1366, 980, 390]) {
      const page = await browser.newPage({viewport:{width,height:860}});
      page.setDefaultTimeout(4200);
      const errors = [];
      page.on("pageerror", e => errors.push(e.message));
      await page.addInitScript(() => localStorage.setItem("videoinsight_client_id","workspace-preview"));
      await page.route("**/auth/me", r => r.fulfill({json:{enabled:true,authenticated:true,
        account_id:"preview",username:"preview",password_reset_available:true,email_binding_required:false}}));
      await page.route("**/health",async r => {
        const actual=await r.fetch();
        await r.fulfill({response:actual,json:{...await actual.json(),login_required:true}});
      });
      await page.route("**/account",r=>r.fulfill({path:"web/account.html",contentType:"text/html; charset=utf-8"}));
      const job = {id:"sample",url:"sample",total:0,roots:0,replies:0,platform:"dy",status:"blocked",created:1,pages:0,can_verify:true};
      let jobs = 0;
      await page.route("**/comment-api/**", r => {
        const url = new URL(r.request().url());
        const path = url.pathname;
        if(url.searchParams.has("comment_id")) {
          assert.equal(url.searchParams.get("task_id"),"example");
          return r.fulfill({json:{items:[{comment_id:"quote",content:"引用原文",like_count:2}]}});
        }
        if(path.endsWith("/jobs")) jobs++;
        return r.fulfill({json:path.endsWith("/jobs")?[job]:path.endsWith("/sample")?job:
          path.endsWith("/comments")?{items:[],total:0,matched_total:0}:[]});
      });
      const base="http://127.0.0.1:18762/";
      await page.goto(base);
      await page.evaluate(() => window.originalDocument = document);
      const draft=page.locator("#workspace #videoUrl");
      await draft.fill("draft");
      const comments=page.locator(".sidebar-nav-item[href='/comments']");
      const account=page.locator("#accountSecurity");
      const check=async name=>{
        await page.locator("body[data-panel="+name+"] #workspacePanel h1").waitFor();
        assert(await page.evaluate(()=>document===window.originalDocument && document.documentElement.scrollWidth<=innerWidth+1));
        assert(await page.locator(".notion-sidebar").isVisible());
        assert.equal(await (name==="account"?account:comments).getAttribute("aria-current"),"page");
        if(process.env.SCREENSHOTS) await page.screenshot({animations:"disabled",path:process.env.SCREENSHOTS+"/"+name+width+".png"});
      };
      await comments.click();
      await check("comments");
      await page.locator("#workspacePanel #videoUrl").fill("comment draft");
      await page.locator("#jobs button").first().click();
      await page.waitForURL("**/#comments?job=sample");
      await page.locator("#retry").waitFor();
      await account.click();
      await page.locator("#changeCurrentPassword").waitFor();
      await check("account");
      await page.locator("[data-toggle-password=changeCurrentPassword]").click();
      assert.equal(await page.locator("#changeCurrentPassword").getAttribute("type"),"text");
      if(width===1366) {
        const count=jobs;
        await page.waitForTimeout(4200);
        assert.equal(jobs,count);
      }
      await page.goBack();
      await check("comments");
      await page.goForward();
      await check("account");
      await page.locator("#queueHomeLink").click();
      assert.equal(await draft.inputValue(),"draft");
      await comments.click();
      await page.locator("#workspacePanel a[href='/#cookies']").first().click();
      await page.locator("body[data-panel=cookies] #cookies").waitFor();
      assert(await page.evaluate(()=>document===window.originalDocument));
      await page.evaluate(()=>{
        const link = document.createElement("a");
        link.href="/comments?job=sample&comment=quote&task_id=example";
        link.target="_blank";
        document.body.append(link);
        link.click();
      });
      await page.locator("#referencedComment").waitFor();
      assert.match(await page.locator("#referencedComment").innerText(),/引用原文/);
      assert.equal(page.context().pages().length,1);
      await page.goto(base+"comments?job=sample");
      await page.locator("#jobs button").first().waitFor();
      await page.goto(base+"account");
      await page.locator("#changeCurrentPassword").waitFor();
      assert.deepEqual(errors,[]);
      console.log(width,"OK");
      await page.close();
    }
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
