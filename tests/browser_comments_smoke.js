async (page) => {
  const id="a".repeat(32), base="http://127.0.0.1:8011";
  const errors=[];
  page.on("pageerror",error=>errors.push(error.message));
  const rows=Array.from({length:125},(_,i)=>({
    comment_id:String(i),parent_comment_id:null,root_comment_id:null,
    content:`主评论 ${i} <script>不会执行</script>`,author_nickname:`观众 ${i}`,like_count:i,
    create_time:1700000000+i,reply_count:i===124?25:0,pictures:[],
  }));
  rows.push(...Array.from({length:25},(_,i)=>({
    comment_id:`reply-${i}`,parent_comment_id:i?"reply-0":"124",root_comment_id:"124",
    content:`子评论 ${i}`,author_nickname:`回复者 ${i}`,like_count:1000+i,
    create_time:1700000200000+i*1000,reply_count:0,pictures:[],
  })));
  const job={id,platform:"bili",status:"completed",url:"https://www.bilibili.com/video/BV1test",
    total:150,roots:125,replies:25,pages:10,created:1700000000,message:"本地交互测试数据"};
  const requests=[];
  let commentRetries=0;
  const qrImage="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jY1sAAAAASUVORK5CYII=";
  await page.route("**/comment-api/**",async route=>{
    const url=new URL(route.request().url()), params=url.searchParams;
    requests.push(url.pathname+url.search);
    let result;
    if(url.pathname.endsWith("/login/douyin"))result={available:true,credential:{status:"active"}};
    else if(url.pathname.endsWith("/login/douyin/start"))result={session_id:"scan",status:"waiting",qr_image_url:qrImage};
    else if(url.pathname.endsWith("/login/douyin/scan/status"))result={session_id:"scan",status:"confirmed",completed:true};
    else if(url.pathname.endsWith(`/jobs/${id}/retry`)) {
      commentRetries++;
      job.status="queued";job.message="扫码后已重新入队";result=job;
    }
    else if(url.pathname.endsWith("/platforms"))result=[{platform:"bili",name:"B站",cookies_configured:false}];
    else if(url.pathname.endsWith("/jobs"))result=[job];
    else if(url.pathname.endsWith("/comments")) {
      let items=rows.filter(row=>{
        const scope=params.get("scope");
        return (scope!=="roots"||!row.root_comment_id)&&(scope!=="replies"||!!row.root_comment_id)&&
          (!params.has("root_id")||row.root_comment_id===params.get("root_id"));
      });
      const matched=items.length, sort=params.get("sort");
      if(sort==="likes")items.sort((a,b)=>b.like_count-a.like_count);
      if(sort==="newest")items.sort((a,b)=>Number(b.create_time)-Number(a.create_time));
      if(params.has("top"))items=items.slice(0,Number(params.get("top")));
      const total=items.length, offset=Number(params.get("offset")||0), limit=Number(params.get("limit")||100);
      result={items:items.slice(offset,offset+limit),total,matched_total:matched,job_total:150};
    } else result=job;
    await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(result)});
  });
  await page.setViewportSize({width:1440,height:1100});
  await page.goto(`${base}/comments?job=${id}`,{waitUntil:"domcontentloaded"});
  await page.locator("#commentList > article").first().waitFor();
  const assert=(value,message)=>{if(!value)throw Error(message);};
  assert(await page.locator("#commentList > article").count()===100,"Default root page size");
  assert(await page.locator("#commentList > article").first().getAttribute("data-comment-id")==="124","Global likes order");
  await page.getByRole("button",{name:"展开回复 (25)",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll(".reply-thread article").length===20);
  assert(await page.locator(".reply-thread article").count()===20,"Lazy reply page");
  await page.getByRole("button",{name:"更多回复",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll(".reply-thread article").length===25);
  assert(await page.locator(".reply-thread article").count()===25,"Reply pagination");
  await page.locator("#commentSort").selectOption("top10");
  await page.waitForFunction(()=>document.querySelectorAll("#commentList > article").length===10);
  assert(await page.locator("#next").isDisabled(),"Top ten has no second page");
  assert(await page.locator("#pageSize").isDisabled(),"Top ten ignores page size");
  assert((await page.locator("#exportFiltered").getAttribute("href")).includes("top=10"),"Filtered export");
  const fullExport=new URL(await page.locator("#export").getAttribute("href"),base);
  assert(fullExport.searchParams.size===1&&fullExport.searchParams.get("format")==="xlsx","Default Excel full export ignores filters");
  await page.locator("#exportFormat").selectOption("csv");
  const csvExport=new URL(await page.locator("#exportFiltered").getAttribute("href"),base);
  assert(csvExport.searchParams.get("format")==="csv"&&csvExport.searchParams.get("top")==="10","Changing export format preserves filters");
  assert(await page.locator("#commentList > article").count()===10,"Changing format preserves displayed comments");
  await page.locator("#exportFormat").selectOption("xlsx");
  await page.locator("#commentScope").selectOption("replies");
  await page.waitForFunction(()=>document.querySelector("#commentList > article")?.dataset.commentId==="reply-24");
  await page.locator("#commentSort").selectOption("newest");
  await page.waitForFunction(()=>document.querySelectorAll("#commentList > article").length===25);
  assert(await page.locator("#commentList > article").first().getAttribute("data-comment-id")==="reply-24","Newest order");
  await page.locator("#pageSize").selectOption("20");
  await page.waitForFunction(()=>document.querySelectorAll("#commentList > article").length===20);
  await page.locator("#next").click();
  await page.waitForFunction(()=>document.querySelectorAll("#commentList > article").length===5);
  await page.locator("#commentScope").selectOption("roots");
  await page.waitForFunction(()=>document.querySelector("#pageInfo")?.textContent.startsWith("1"));
  assert(await page.locator("#previous").isDisabled(),"Filter resets offset");
  await page.locator("#commentSort").selectOption("top10");
  await page.waitForFunction(()=>document.querySelectorAll("#commentList > article").length===10);
  await page.locator("#detailTitle").scrollIntoViewIfNeeded();
  await page.screenshot({path:"output/playwright/comments-desktop.png"});
  await page.setViewportSize({width:390,height:844});
  await page.locator("#detailTitle").scrollIntoViewIfNeeded();
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Mobile horizontal overflow");
  const overlap=await page.locator(".comment-filters select").evaluateAll(nodes=>{
    const boxes=nodes.map(node=>node.getBoundingClientRect());
    return boxes.some((a,i)=>boxes.some((b,j)=>j>i&&a.left<b.right&&a.right>b.left&&a.top<b.bottom&&a.bottom>b.top));
  });
  assert(!overlap,"Mobile controls overlap");
  await page.screenshot({path:"output/playwright/comments-mobile.png"});
  const inlineComments=rows.slice(0,25).map(row=>({...row,sub_comments:[]}));
  inlineComments[0].sub_comments=[{...rows[125],sub_comments:[]}];
  const task={task_id:"inline-smoke",status:"succeeded",created_at:"2026-11-05T00:00:00Z",
    updated_at:"2026-11-05T00:00:00Z",request:{url:"https://www.douyin.com/video/123",mode:"summary"},
    title:"评论交互测试",result:{output:"测试总结",transcript:"测试转写",comments:inlineComments,
      diagnostics:{comments_source:"抖音评论接口::123"}}};
  const fullTask={...task,task_id:"full-comments-smoke",title:"完整评论交互测试",
    result:{...task.result,comments:null,diagnostics:{comment_job_id:id}}};
  const copiedTask={...task,task_id:"regenerated-comments-smoke",
    request:{url:`regenerate://${fullTask.task_id}`,mode:"summary",with_comments:false},
    result:{...task.result,comments:null,diagnostics:{source_task_id:fullTask.task_id,regeneration:true}}};
  await page.route("**/tasks**",async route=>{
    const url=new URL(route.request().url());
    const tasks=[task,fullTask,copiedTask];
    const data=url.pathname==="/tasks"?tasks:tasks.find(item=>url.pathname.endsWith(item.task_id));
    await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(data)});
  });
  await page.setViewportSize({width:1440,height:1100});
  await page.goto(`${base}/view/${task.task_id}`,{waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"观众评论",exact:true}).click();
  await page.locator("#commentsOutput .comments-filter-toolbar").waitFor();
  assert((await page.locator("#commentsOutput").textContent()).includes("旧版抖音热门样本"),"Sample scope warning");
  await page.locator("#commentsOutput").getByLabel("排序",{exact:true}).selectOption("top10");
  assert(await page.locator("#commentsOutput .comment-list > li").count()===10,"Inline top ten");
  await page.locator("#commentsOutput").getByLabel("范围",{exact:true}).selectOption("replies");
  assert(await page.locator("#commentsOutput .comment-list > li").count()===1,"Inline reply-only scope");
  await page.locator("#commentsOutput").getByLabel("范围",{exact:true}).selectOption("roots");
  await page.locator("#commentsOutput").getByLabel("排序",{exact:true}).selectOption("newest");
  assert((await page.locator("#commentsOutput .comment-list > li").first().textContent()).includes("主评论 24"),"Inline newest");
  await page.screenshot({path:"output/playwright/comments-inline-desktop.png"});
  await page.setViewportSize({width:390,height:844});
  await page.locator("#commentsOutput .comments-filter-toolbar").scrollIntoViewIfNeeded();
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Inline mobile overflow");
  await page.screenshot({path:"output/playwright/comments-inline-mobile.png"});
  await page.setViewportSize({width:1440,height:1100});
  await page.goto(`${base}/view/${fullTask.task_id}`,{waitUntil:"domcontentloaded"});
  const analysisUrl=page.url();
  await page.getByRole("tab",{name:"观众评论",exact:true}).click();
  const inline=page.locator("#commentsOutput");
  const first=inline.locator(".comment-list > li").first();
  await first.waitFor({timeout:5000});
  assert((await first.textContent()).includes("主评论 124"),"Full comments are sorted inline");
  await first.getByText("展开回复 (25)",{exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll("#commentsOutput .comment-sublist > li").length===20);
  await first.getByRole("button",{name:"更多回复",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll("#commentsOutput .comment-sublist > li").length===25);
  await inline.getByLabel("排序",{exact:true}).selectOption("top10");
  await page.waitForFunction(()=>document.querySelectorAll("#commentsOutput .comment-list > li").length===10);
  assert(await inline.getByRole("button",{name:"下一页",exact:true}).isDisabled(),"Inline top ten has no second page");
  const inlineExport=new URL(await inline.getByRole("link",{name:"导出当前筛选",exact:true}).getAttribute("href"),base);
  assert(inlineExport.searchParams.get("top")==="10"&&inlineExport.searchParams.get("format")==="xlsx","Inline export follows current filters");
  await inline.getByLabel("范围",{exact:true}).selectOption("replies");
  await page.waitForFunction(()=>document.querySelector("#commentsOutput .comment-list > li")?.textContent.includes("子评论 24"));
  await inline.getByLabel("排序",{exact:true}).selectOption("newest");
  await inline.getByRole("button",{name:"下一页",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll("#commentsOutput .comment-list > li").length===5);
  assert(page.url()===analysisUrl,"Reading and filtering comments stay on the analysis page");
  job.platform="dy";job.status="blocked";job.message="平台未开始返回评论";
  await page.goto(`${base}/view/${copiedTask.task_id}`,{waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"观众评论",exact:true}).click();
  await inline.locator(".comment-list > li").first().waitFor({timeout:5000});
  assert((await inline.getByRole("status").first().textContent()).includes("平台未开始返回评论"),"Older regeneration resolves original comment job");
  assert(await inline.locator('a[href^="/comments"]').count()===0,"Authorization stays in the analysis page");
  await inline.getByRole("button",{name:"登录抖音",exact:true}).click();
  await inline.getByRole("img",{name:"评论授权二维码",exact:true}).waitFor();
  await inline.getByText("扫码后已重新入队",{exact:false}).waitFor();
  assert(commentRetries===1,"Successful authorization retries the original job once");
  assert(page.url().endsWith(`/view/${copiedTask.task_id}`),"Scanning and resuming keep the original page");
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Full comments mobile overflow");
  assert(errors.length===0,`Page errors: ${errors.join(", ")}`);
  await page.unroute("**/comment-api/**");
  await page.unroute("**/tasks**");
  return {rows:rows.length,globalTop10:true,replies:25,inline:true,inlineFull:true,mobileWidth:390,errors,requests:requests.length};
}
