(function(root) {
  "use strict";
  const active = value => ["starting", "waiting", "verifying", "syncing"].includes(value);
  function mountView(container, api, pathFor) {
    if (!container) return null;
    container.innerHTML = `<button class="btn btn-secondary" type="button" hidden>打开抖音登录画面</button>
      <div class="douyin-live-view" hidden>
        <p role="status" aria-live="polite"></p>
        <img alt="抖音登录画面" hidden>
        <form hidden><label>短信验证码 <input type="password" inputmode="numeric" pattern="[0-9]{1,20}" maxlength="20" autocomplete="off" required></label>
        <button class="mini-btn" type="submit">填入抖音</button></form>
        <div class="comments-actions" hidden><button class="mini-btn" type="button" data-key="Backspace">删除</button>
        <button class="mini-btn" type="button" data-key="Tab">切换输入框</button>
        <button class="mini-btn" type="button" data-key="Enter">确认</button></div>
      </div>`;
    const toggle = container.querySelector("button");
    const panel = container.querySelector(".douyin-live-view");
    const message = panel.querySelector("p");
    const image = panel.querySelector("img");
    const form = panel.querySelector("form");
    const input = form.querySelector("input");
    const keys = panel.querySelector(".comments-actions");
    let sid, frame, timer, generation = 0, loading = false, sending = false;
    function close() {
      generation++;
      root.clearTimeout(timer);
      frame = null;
      panel.hidden = image.hidden = form.hidden = keys.hidden = true;
      image.removeAttribute("src");
      input.value = "";
      toggle.textContent = "打开抖音登录画面";
    }
    async function capture(expected) {
      if (expected !== generation || panel.hidden) return;
      const schedule = () => { if (expected === generation && !panel.hidden) timer = root.setTimeout(() => capture(expected), 1200); };
      if (loading || sending || root.document?.visibilityState === "hidden") { schedule(); return; }
      loading = true;
      try {
        const next = await api(pathFor(encodeURIComponent(sid)));
        if (expected !== generation || sending) return;
        if (!/^data:image\/jpeg;base64,/.test(next.image) || !/^[0-9a-f]{32}$/.test(next.frame)) return;
        image.src = next.image;
        frame = next.frame;
        image.hidden = form.hidden = keys.hidden = false;
        message.textContent = "先点击画面里的验证码输入框，再填写并确认。";
      } catch (error) {
        if (expected === generation) message.textContent = error.status && error.message
          ? error.message : "抖音登录画面暂时加载不到，正在重试。";
      } finally {
        loading = false;
        schedule();
      }
    }
    async function send(action) {
      if (!frame || sending || panel.hidden) return;
      const expected = generation;
      sending = true;
      try {
        await api(pathFor(encodeURIComponent(sid)), {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({...action, frame})});
      } catch (error) {
        if (generation === expected) message.textContent = error.message;
      } finally {
        sending = false;
        if (generation === expected && !panel.hidden) {
          root.clearTimeout(timer);
          void capture(expected);
        }
      }
    }
    function position(event) {
      const box = image.getBoundingClientRect();
      const normalized = (value, start, size) => Math.max(0, Math.min(1, (value - start) / size));
      return {x: normalized(event.clientX, box.left, box.width), y: normalized(event.clientY, box.top, box.height)};
    }
    image.onclick = event => send({kind: "click", ...position(event)});
    image.addEventListener("wheel", event => {
      event.preventDefault();
      void send({kind: "scroll", ...position(event), delta: Math.round(Math.max(-1000, Math.min(1000, event.deltaY)))});
    }, {passive: false});
    keys.onclick = event => { if (event.target.dataset.key) void send({kind: "key", key: event.target.dataset.key}); };
    form.onsubmit = event => {
      event.preventDefault();
      if (!frame || sending) return;
      const text = input.value;
      input.value = "";
      void send({kind: "text", text});
    };
    toggle.onclick = () => {
      if (!panel.hidden) { close(); return; }
      panel.hidden = false;
      toggle.textContent = "收起登录画面";
      message.textContent = "正在加载抖音登录画面…";
      void capture(generation);
    };
    return {update(session) {
      const next = session?.browser_view_available && active(session.status) ? session.session_id : null;
      if (next === sid) return;
      close();
      sid = next;
      toggle.hidden = !sid;
    }};
  }
  function createController(config) {
    const {
      api, ids, endpoints, messages, elements,
      onSaved = () => {}, document = root.document, commentJobId,
      schedule = root.setTimeout, unschedule = root.clearTimeout,
    } = config;
    const $ = key => elements?.[key] || document.getElementById(ids[key]);
    const view = endpoints.view && mountView($("view"), api, endpoints.view);
    let sid = null, timer = null, epoch = 0, available = false, disposed = false, busy = false, authorizationExpired = false;
    function stop(){epoch++;if(timer!==null)unschedule(timer);timer=null;}
    function message(text){$("status").textContent=text;}
    function statusOf(value){
      if (value.status) return value.status;
      return value.configured ? "active" : "missing";
    }
    function render(value={}){
      const status=statusOf(value)==="active"&&authorizationExpired?"expired":statusOf(value);
      const running=active(status);
      view?.update(value);
      if(value.session_id)sid=value.session_id;
      $("button").disabled=!available||running||busy;
      $("cancel").hidden=!running;
      if(ids.sync)$("sync").hidden=!["sync_failed","pending_sync"].includes(status);
      const qr = elements?.qr;
      const image = qr && status === "waiting" && /^data:image\/png;base64,/.test(value.qr_image_url) ? value.qr_image_url : "";
      if(qr){
        qr.hidden = !image;
        if (!image) qr.removeAttribute("src");
        else if (qr.getAttribute("src") !== image) qr.src = image;
      }
      if(image)message("请用手机 App 扫描二维码并确认授权。");
      else if(status==="expired"&&authorizationExpired)message(messages.expired);
      else if(value.message)message(value.message);
      else if(messages[status])message(messages[status]);
      if(!running){if(timer!==null)unschedule(timer);timer=null;}
      return running;
    }
    function schedulePoll(){const version=epoch;timer=schedule(()=>poll(version),1000);}
    async function poll(version){
      try{
        const value=await api(endpoints.status(encodeURIComponent(sid)));
        if(disposed||version!==epoch)return;
        if(render(value))schedulePoll();
        else if(value.completed)await onSaved(value);
      }catch(error){
        if(disposed||version!==epoch)return;
        render({status:"failed",message:`状态查询失败：${error.message} 点击“${messages.button}”可恢复当前会话。`});
      }
    }
    async function refresh(){
      stop();busy=false;const version=epoch;
      try{
        const value=await api(endpoints.current);
        if(disposed||version!==epoch)return;
        available=value.available;
        render(value.credential||{});
        if(!available)message(value.message||$("status").textContent+" 请通过本机 localhost 或 127.0.0.1 页面打开登录窗口。");
        if(value.session&&active(value.session.status)){
          render(value.session);schedulePoll();
          if(commentJobId && value.session.browser_mode === "remote") {
            const path = `${endpoints.start}?comment_job_id=${encodeURIComponent(commentJobId)}&existing_session_id=${encodeURIComponent(sid)}`;
            void api(path,{method:"POST"}).catch(() => {}); // The polling completion also handles retry.
          }
        }
      }catch(error){if(!disposed&&version===epoch)render({status:"failed",message:error.message});}
    }
    $("button").onclick=async()=>{
      stop();busy=true;$("button").disabled=true;
      const version=epoch;
      try{
        const path = commentJobId ? `${endpoints.start}?comment_job_id=${encodeURIComponent(commentJobId)}` : endpoints.start;
        const value=await api(path,{method:"POST"});
        if(disposed||version!==epoch)return;
        busy=false;
        if(render(value))schedulePoll();else if(value.completed)await onSaved(value);
      }catch(error){if(version===epoch){busy=false;render({status:"failed",message:error.message});}}
    };
    $("cancel").onclick=async()=>{
      stop();$("cancel").disabled=true;
      const version=epoch;
      try{const value=await api(endpoints.cancel(encodeURIComponent(sid)),{method:"DELETE"});if(!disposed&&version===epoch)render(value);}
      catch(error){if(!disposed&&version===epoch)message(error.message);}
      finally{$("cancel").disabled=false;}
    };
    if(ids.sync){
      $("sync").onclick=async()=>{
        $("sync").disabled=true;
        const version=epoch;
        try{const value=await api(endpoints.sync,{method:"POST"});if(disposed||version!==epoch)return;render(value);if(value.completed)await onSaved(value);}
        catch(error){if(!disposed&&version===epoch)message(error.message);}
        finally{$("sync").disabled=false;}
      };
    }
    const controller={refresh,dispose(){disposed=true;stop();view?.update(null);},authorization(value){
      if(value?.authorization_status==="expired")authorizationExpired=true;
      else if(value?.cookies_configured)authorizationExpired=false;
      if(value?.authorization_status==="expired"&&$("cancel").hidden){
        render({status:"expired",message:messages.expired});
      }
    }};
    refresh();
    return controller;
  }
  function mount(options={}){
    return createController({
      ...options,
      ids:{button:"loginDouyin",cancel:"cancelDouyinLogin",sync:"syncDouyinLogin",status:"douyinLoginStatus",view:"douyinLoginView"},
      endpoints:{
        current:"/login/douyin",start:"/login/douyin/start",sync:"/login/douyin/sync",
        status:sid=>`/login/douyin/${sid}/status`,cancel:sid=>`/login/douyin/${sid}`,
        view:sid=>`/login/douyin/${sid}/view`,
      },
      messages:{
        button:"登录抖音",
        missing:"点击登录抖音，在弹出的窗口扫码。授权将加密保存到当前账号数据库。",
        active:"授权已保存到当前账号数据库，有效性会在抓取时验证。",
        pending_sync:"授权已保存在数据库，请重试同步评论服务。",
        expired:"抖音授权已过期，请点击“登录抖音”重新扫码。",
        revoked:"抖音授权已清除，请重新扫码。",
      },
    });
  }
  function mountBilibili(options={}){
    return createController({
      ...options,
      ids:{button:"loginBilibili",cancel:"cancelBilibiliLogin",status:"bilibiliLoginStatus"},
      endpoints:{
        current:"/login/bilibili",start:"/login/bilibili/start",
        status:sid=>`/login/bilibili/${sid}/status`,cancel:sid=>`/login/bilibili/${sid}`,
      },
      messages:{
        button:"登录B站",
        missing:"点击登录B站，在弹出的窗口扫码。授权将保存到当前账号，抓取评论时自动使用。",
        active:"B站授权已保存到当前账号，有效性会在抓取时验证。",
        expired:"B站登录已失效，请点击“登录B站”重新扫码；已有评论会保留。",
        revoked:"B站授权已清除，请重新扫码。",
      },
    });
  }
  if(typeof module!=="undefined"&&module.exports)module.exports={mount,mountBilibili};
  else root.CommentLogin={mount,mountBilibili,mountView};
})(typeof window!=="undefined"?window:globalThis);
