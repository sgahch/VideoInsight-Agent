import assert from 'node:assert/strict';
import fs from 'node:fs/promises';

export async function checkComments(page, fixture, output) {
  const owner='comments-eight-fixes-browser';
  const results=[];
  const pass=name=>{results.push({name,passed:true});console.log('PASS',name);};
  const click=async selector=>{
    await page.evaluate(selector=>document.querySelector(selector).scrollIntoView({block:'center'}),selector);
    await page.click(selector);
  };
  const jobId=()=>page.evaluate(()=>new URLSearchParams(location.search).get('job'));
  const api=async path=>{
    const response=await page.fetch(`/comment-api${path}`,{headers:{'X-Client-Id':owner}});
    assert.equal(response.status,200,`GET ${path}`);
    return JSON.parse(response.body);
  };
  await page.goto(fixture.comments_url,{waitUntil:'domcontentloaded',timeout:20000});
  await page.evaluate(id=>localStorage.setItem('videoinsight_client_id',id),owner);
  await page.reload({waitUntil:'domcontentloaded',timeout:20000});
  await page.waitForFunction(()=>document.querySelectorAll('#platforms .platform').length===4,undefined,{timeout:15000});
  console.log(await page.snapshot());
  // Every run owns an isolated fixture; remove only its synthetic authorization.
  await page.fetch('/comment-api/platforms/bili/cookies',{method:'DELETE',headers:{'X-Client-Id':owner}});
  await page.fill('#videoUrl',fixture.video_url);
  await click('#jobForm button[type="submit"]');
  await page.waitForFunction(()=>/^[0-9a-f]{32}$/.test(new URLSearchParams(location.search).get('job')||'')
    &&document.querySelector('#jobStatus').textContent.includes('等待登录'),undefined,{timeout:20000});
  const firstJob=await jobId();
  assert.match(firstJob,/^[0-9a-f]{32}$/);
  assert.equal((await api(`/jobs/${firstJob}`)).status,'needs_login');
  pass('create-task-needs-login');

  await click('#cookieDetails summary');
  await page.selectOption('#cookiePlatform','bili');
  await page.fill('#cookieContent',fixture.cookie);
  await click('#cookieForm button[type="submit"]');
  await page.waitForFunction(()=>document.querySelector('#notice').textContent.includes('Cookies 已保存'),undefined,{timeout:10000});
  await page.evaluate(()=>document.querySelector('#cookieDetails').open=false);
  await click('#retry');
  await page.waitForFunction(()=>document.querySelector('#jobStatus').textContent.includes('已遍历完成'),undefined,{timeout:60000});
  await page.waitForFunction(async id=>{
    const job=await fetch(`/comment-api/jobs/${id}`,{headers:{'X-Client-Id':'comments-eight-fixes-browser'}}).then(r=>r.json());
    return Boolean(job.crawl_report);
  },firstJob,{timeout:10000});
  await page.waitForFunction(()=>document.querySelectorAll('#commentList > article').length===100,undefined,{timeout:10000});
  const completed=await api(`/jobs/${firstJob}`);
  assert.deepEqual([completed.roots,completed.replies,completed.total],[125,25,150]);
  assert.equal(completed.engine,'bilibili_api');
  assert.equal(completed.crawl_report.accessible_scope_verified,true);
  assert.equal(await page.evaluate(()=>document.querySelectorAll('#commentList > article').length),100);
  assert.equal(await page.evaluate(()=>document.querySelector('#commentList > article').dataset.commentId),fixture.root_id);
  pass('import-synthetic-login-retry-real-worker-completes');

  await click('#commentList > article:first-child .reply-toggle');
  await page.waitForFunction(()=>document.querySelectorAll('.reply-thread article').length===20,undefined,{timeout:10000});
  await click('.reply-thread > button');
  await page.waitForFunction(()=>document.querySelectorAll('.reply-thread article').length===25,undefined,{timeout:10000});
  pass('thread-replies-pagination-20-then-25');

  await page.selectOption('#commentSort','top10');
  await page.waitForFunction(()=>document.querySelectorAll('#commentList > article').length===10,undefined,{timeout:10000});
  assert.equal(await page.evaluate(()=>document.querySelector('#pageSize').disabled),true);
  assert.equal(await page.evaluate(()=>document.querySelector('#next').disabled),true);
  await page.selectOption('#commentScope','all');
  await page.waitForFunction(()=>document.querySelector('#commentList > article')?.dataset.commentId==='2024',undefined,{timeout:10000});
  await page.selectOption('#commentScope','replies');
  await page.selectOption('#commentSort','newest');
  await page.selectOption('#pageSize','20');
  await page.waitForFunction(()=>document.querySelectorAll('#commentList > article').length===20,undefined,{timeout:10000});
  await click('#next');
  await page.waitForFunction(()=>document.querySelectorAll('#commentList > article').length===5,undefined,{timeout:10000});
  await page.selectOption('#commentScope','roots');
  await page.selectOption('#commentSort','top10');
  await page.waitForFunction(()=>document.querySelectorAll('#commentList > article').length===10,undefined,{timeout:10000});
  assert.equal(await page.evaluate(()=>document.querySelector('#previous').disabled),true);
  pass('global-top10-sort-scope-and-pagination');

  await fs.mkdir(output,{recursive:true});
  await page.selectOption('#exportFormat','jsonl');
  const downloadFull=page.waitForEvent('download',{timeout:30000});
  await click('#export');
  const full=await downloadFull;
  await full.saveAs(output+'/all-comments.jsonl');
  const allRows=(await fs.readFile(output+'/all-comments.jsonl','utf8')).trim().split('\n').map(JSON.parse);
  assert.equal(allRows.length,150);
  const downloadFiltered=page.waitForEvent('download',{timeout:30000});
  await click('#exportFiltered');
  const filtered=await downloadFiltered;
  await filtered.saveAs(output+'/filtered-comments.jsonl');
  const filteredRows=(await fs.readFile(output+'/filtered-comments.jsonl','utf8')).trim().split('\n').map(JSON.parse);
  assert.equal(filteredRows.length,10);
  assert.equal(filteredRows[0].comment_id,fixture.root_id);
  pass('actual-browser-download-full150-filtered10');

  for(const path of [`/jobs/${firstJob}`,`/jobs/${firstJob}/comments`,`/jobs/${firstJob}/export?format=jsonl`]) {
    assert.equal((await page.fetch('/comment-api'+path,{headers:{'X-Client-Id':'comments-other-browser'}})).status,404);
  }
  pass('other-client-cannot-read-or-export');

  await page.fill('#videoUrl',fixture.cancel_video_url);
  await click('#jobForm button[type="submit"]');
  await page.waitForFunction(()=>!document.querySelector('#cancel').hidden,undefined,{timeout:10000});
  const cancelledJob=await jobId();
  assert.notEqual(cancelledJob,firstJob);
  await click('#cancel');
  await page.waitForFunction(()=>document.querySelector('#jobStatus').textContent.includes('已停止'),undefined,{timeout:15000});
  assert.equal((await api(`/jobs/${cancelledJob}`)).status,'cancelled');
  await click('#retry');
  await page.waitForFunction(()=>document.querySelector('#jobStatus').textContent.includes('已遍历完成'),undefined,{timeout:60000});
  assert.equal((await api(`/jobs/${cancelledJob}`)).total,150);
  pass('cancel-real-worker-and-resume-same-job');

  for(const width of [1440,390]) {
    await page.cdp('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:false});
    await page.evaluate(()=>document.querySelector('#detailTitle').scrollIntoView({block:'start'}));
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`overflow ${width}`);
    await page.screenshot({path:output+`/comments-${width}.png`});
  }
  await page.cdp('Emulation.clearDeviceMetricsOverride');
  pass('desktop-mobile-no-overflow');
  await fs.writeFile(output+'/browser-results.json',JSON.stringify({results,completed,fixtures:'synthetic-platform-only; real HTTP/proxy/worker/store'},null,2));
  return results;
}
