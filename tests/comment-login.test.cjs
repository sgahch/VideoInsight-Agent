const {test}=require('node:test');
const assert=require('node:assert/strict');
const {mount,mountBilibili}=require('../web/comment-login.js');

function setup(api){
  const ids=['loginDouyin','cancelDouyinLogin','syncDouyinLogin','douyinLoginStatus'];
  const nodes=Object.fromEntries(ids.map(id=>[id,{hidden:false,disabled:false,textContent:''}]));
  const timers=[];
  const controller=mount({api,document:{getElementById:id=>nodes[id]},schedule:fn=>{timers.push(fn);return timers.length;},unschedule:()=>{}});
  return {nodes,timers,controller};
}
const flush=()=>new Promise(r=>setImmediate(r));
test('scan polls, confirms DB save and refreshes platform state without browser storage',async()=>{
  const calls=[];
  const {nodes,timers}=setup(async(path,options)=>{
    calls.push([path,options?.method]);
    if(path==='/login/douyin')return {available:true,credential:{status:'missing'}};
    if(path.endsWith('/start'))return {session_id:'s',status:'waiting',message:'扫码'};
    return {session_id:'s',status:'confirmed',completed:true,message:'数据库保存成功'};
  });
  await flush();await nodes.loginDouyin.onclick();
  assert.equal(nodes.cancelDouyinLogin.hidden,false);
  await timers.pop()();
  assert.equal(nodes.douyinLoginStatus.textContent,'数据库保存成功');
  assert.equal(nodes.cancelDouyinLogin.hidden,true);
  assert.equal(calls.at(-1)[0],'/login/douyin/s/status');
});
test('pending sync survives refresh and retries without scanning again',async()=>{
  const calls=[];
  const {nodes}=setup(async(path)=>{calls.push(path);return path==='/login/douyin'?{available:true,credential:{status:'pending_sync'}}:{status:'confirmed',completed:true,message:'已同步'};});
  await flush();assert.equal(nodes.syncDouyinLogin.hidden,false);
  await nodes.syncDouyinLogin.onclick();
  assert.equal(calls.at(-1),'/login/douyin/sync');
  assert.equal(nodes.syncDouyinLogin.hidden,true);
});

test('SMS verification keeps polling the same login until it is confirmed', async () => {
  let verified = false;
  const {nodes, timers} = setup(async path => {
    if (path === '/login/douyin') return {available: true};
    if (path.endsWith('/start')) return {session_id: 'sms', status: 'waiting'};
    assert.equal(path, '/login/douyin/sms/status');
    return verified ? {status: 'confirmed', completed: true, message: '授权已保存'}
      : {status: 'verifying', message: '请在抖音窗口填写验证码'};
  });
  await flush();
  await nodes.loginDouyin.onclick();
  await timers.pop()();
  assert.equal(nodes.loginDouyin.disabled, true);
  assert.equal(nodes.cancelDouyinLogin.hidden, false);
  assert.match(nodes.douyinLoginStatus.textContent, /验证码/);
  verified = true;
  await timers.pop()();
  assert.equal(nodes.douyinLoginStatus.textContent, '授权已保存');
  assert.equal(nodes.cancelDouyinLogin.hidden, true);
});

test('restricted server shows its startup remedy instead of remote-access advice',async()=>{
  const {nodes}=setup(async()=>({available:false,message:'请从普通 PowerShell 启动本机服务，无需管理员权限。',credential:{status:'missing'}}));
  await flush();
  assert.equal(nodes.loginDouyin.disabled,true);
  assert.match(nodes.douyinLoginStatus.textContent,/PowerShell/);
  assert.doesNotMatch(nodes.douyinLoginStatus.textContent,/localhost/);
});
test('expiry explicitly prompts rescanning and remote capability disables launch',async()=>{
  const {nodes,controller}=setup(async()=>({available:false,credential:{status:'expired'}}));
  await flush();assert.equal(nodes.loginDouyin.disabled,true);
  assert.match(nodes.douyinLoginStatus.textContent,/重新扫码/);
  controller.authorization({authorization_status:'expired'});
  assert.match(nodes.douyinLoginStatus.textContent,/重新扫码/);
});
test('cancel stops polling and stale poll response cannot restore confirmation',async()=>{
  let release;
  const {nodes,timers}=setup(async(path,options)=>{
    if(path==='/login/douyin')return {available:true,credential:{status:'missing'}};
    if(path.endsWith('/start'))return {session_id:'s',status:'waiting'};
    if(options?.method==='DELETE')return {status:'cancelled',message:'已取消'};
    return new Promise(resolve=>{release=resolve;});
  });
  await flush();await nodes.loginDouyin.onclick();
  const poll=timers.pop()();await nodes.cancelDouyinLogin.onclick();
  release({status:'confirmed',completed:true,message:'过时成功'});await poll;
  assert.equal(nodes.douyinLoginStatus.textContent,'已取消');
});

test('late credential metadata cannot hide expiry reported by the service',async()=>{
  let release;
  const {nodes,controller}=setup(()=>new Promise(resolve=>{release=resolve;}));
  controller.authorization({authorization_status:'expired'});
  release({available:true,credential:{status:'active'}});await flush();
  assert.match(nodes.douyinLoginStatus.textContent,/重新扫码/);
});

test('clearing authorization ignores an earlier in-flight sync response',async()=>{
  let release;
  let initial=true;
  const {nodes,controller}=setup(async(path)=>{
    if(path.endsWith('/sync'))return new Promise(resolve=>{release=resolve;});
    return {available:true,credential:{status:initial?'pending_sync':'revoked'}};
  });
  await flush();const pending=nodes.syncDouyinLogin.onclick();
  initial=false;await controller.refresh();
  release({status:'confirmed',completed:true,message:'过时成功'});await pending;
  assert.match(nodes.douyinLoginStatus.textContent,/清除/);
});
test('bilibili controller scans, polls and reports saved cookies',async()=>{
  const ids=['loginBilibili','cancelBilibiliLogin','bilibiliLoginStatus'];
  const nodes=Object.fromEntries(ids.map(id=>[id,{hidden:false,disabled:false,textContent:''}]));
  const timers=[];
  const calls=[];
  const controller=mountBilibili({api:async(path,options)=>{
    calls.push([path,options?.method]);
    if(path==='/login/bilibili')return {available:true,credential:{configured:false}};
    if(path.endsWith('/start'))return {session_id:'b',status:'waiting',message:'打开窗口'};
    return {session_id:'b',status:'confirmed',completed:true,message:'B站登录态已保存'};
  },document:{getElementById:id=>nodes[id]},schedule:fn=>{timers.push(fn);return timers.length;},unschedule:()=>{}});
  await flush();await nodes.loginBilibili.onclick();
  assert.equal(nodes.cancelBilibiliLogin.hidden,false);
  await timers.pop()();
  assert.equal(nodes.bilibiliLoginStatus.textContent,'B站登录态已保存');
  assert.equal(nodes.cancelBilibiliLogin.hidden,true);
  assert.equal(calls.at(-1)[0],'/login/bilibili/b/status');
  controller.dispose();
});
