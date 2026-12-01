(function(root) {
  "use strict";
  const active = value => ["starting", "waiting", "verifying", "syncing"].includes(value);
  function createController(config) {
    const {
      api, ids, endpoints, messages, elements,
      onSaved = () => {}, document = root.document,
      schedule = root.setTimeout, unschedule = root.clearTimeout,
    } = config;
    const $ = key => elements?.[key] || document.getElementById(ids[key]);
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
        else if(value.completed)await onSaved();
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
        }
      }catch(error){if(!disposed&&version===epoch)render({status:"failed",message:error.message});}
    }
    $("button").onclick=async()=>{
      stop();busy=true;$("button").disabled=true;
      const version=epoch;
      try{
        const value=await api(endpoints.start,{method:"POST"});
        if(disposed||version!==epoch)return;
        busy=false;
        if(render(value))schedulePoll();else if(value.completed)await onSaved();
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
        try{const value=await api(endpoints.sync,{method:"POST"});if(disposed||version!==epoch)return;render(value);if(value.completed)await onSaved();}
        catch(error){if(!disposed&&version===epoch)message(error.message);}
        finally{$("sync").disabled=false;}
      };
    }
    const controller={refresh,dispose(){disposed=true;stop();},authorization(value){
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
      ids:{button:"loginDouyin",cancel:"cancelDouyinLogin",sync:"syncDouyinLogin",status:"douyinLoginStatus"},
      endpoints:{
        current:"/login/douyin",start:"/login/douyin/start",sync:"/login/douyin/sync",
        status:sid=>`/login/douyin/${sid}/status`,cancel:sid=>`/login/douyin/${sid}`,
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
  else root.CommentLogin={mount,mountBilibili};
})(typeof window!=="undefined"?window:globalThis);
