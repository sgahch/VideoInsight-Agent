// Run with tests/workspace_browser_server.py. Synthetic transport only, no external providers.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const base="http://127.0.0.1:18762/";
const silence=()=>{
  const wav=Buffer.alloc(44+32*8000,128);
  wav.write("RIFF"); wav.writeUInt32LE(wav.length-8,4); wav.write("WAVEfmt ",8);
  wav.writeUInt32LE(16,16); wav.writeUInt16LE(1,20); wav.writeUInt16LE(1,22);
  wav.writeUInt32LE(8000,24); wav.writeUInt32LE(8000,28);
  wav.writeUInt16LE(1,32); wav.writeUInt16LE(8,34);
  wav.write("data",36); wav.writeUInt32LE(wav.length-44,40); return wav;
};
(async()=>{
  const browser=await chromium.launch();
  try {
    const page=await browser.newPage({viewport:{width:1440,height:900},reducedMotion:"reduce"});
    page.setDefaultTimeout(6500);
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    // Explicit stream barriers allow the reader to scroll before the next delta.
    await page.addInitScript(()=>{
      localStorage.setItem("videoinsight_client_id","workspace-preview");
      const original=window.fetch;
      window.fetch=async (url,options)=>{
        if (!String(url).endsWith("/chat/stream")) return original(url,options);
        const id=String(url).split("/").at(-3);
        const stream=new ReadableStream({start(controller){
          const send=(event,data)=>controller.enqueue(new TextEncoder().encode("event: "+event+"\ndata: "+JSON.stringify(data)+"\n\n"));
          send("sources",{sources:[{task_id:id,start:10,end:20,text:"今天我们从一个用户访谈开始",id:"S1"}]});
          send("delta",{text:"## 分析\n\n"+"逐段阅读 [S1]\n\n".repeat(45)});
          window.finishStream=()=>{send("delta",{text:"结束标记 [S1]"});send("done",{});controller.close()};
        }});
        return new Response(stream,{headers:{"Content-Type":"text/event-stream"}});
      };
    });
    await page.route("**/config",async route=>{
      const response=await route.fetch();
      const data=await response.json();
      data.llm={configured:true,provider:"openai",model:"offline",source:"server"};
      await route.fulfill({response,json:data});
    });
    await page.route(/\/tasks\/[^/?]+$/,async route=>{
      const response=await route.fetch();
      const data=await response.json();
      data.result.media.audio_path="test.wav";
      await route.fulfill({response,json:data});
    });
    await page.route("**/media",route=>{
      const wav=silence(),start=Number(/bytes=(\d+)/.exec(route.request().headers().range)?.[1]||0);
      return route.fulfill({status:206,headers:{"Content-Range":"bytes "+start+"-"+(wav.length-1)+"/"+wav.length,"Accept-Ranges":"bytes"},body:wav.subarray(start),contentType:"audio/wav"});
    });
    await page.goto(base);
    await page.locator(".queue-task-row[data-status=succeeded] .queue-task-link").first().click();
    await page.waitForFunction(()=>Number.isFinite(document.querySelector("#mediaAudio").duration));
    await page.click("#tab-transcriptOutput");
    await page.locator(".transcript-text .transcript-cue").nth(1).click();
    const atTen=()=>page.waitForFunction(()=>{const audio=document.querySelector("#mediaAudio");return audio.currentTime>=9.9 && audio.currentTime<13});
    await atTen();
    await page.evaluate(()=>{const audio=document.querySelector("#mediaAudio");audio.pause();audio.currentTime=0});
    await page.fill("#chatInput","如何整理访谈记录？");
    await page.click("#sendChatBtn");
    await page.waitForSelector(".evidence-citation");
    await page.evaluate(()=>{document.querySelector("#chatMessages").scrollTop=0;window.finishStream()});
    await page.waitForFunction(()=>document.querySelector("#chatMessages").textContent.includes("结束标记"));
    assert.ok(await page.locator("#chatMessages").evaluate(el=>el.scrollTop<10));
    await page.click("#latestReply");
    await page.locator(".evidence-citation").last().click();
    await page.click("[data-evidence-seek]");
    await atTen();
    assert.deepEqual(errors,[]);
    console.log("PASS transcript, stream, scroll preservation, citation and media seek");
  } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
