const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
function api() {
  assert.ok(fs.existsSync(require.resolve('../web/index.html').replace('index.html','evidence.js')), 'evidence UI module is missing');
  require('../web/evidence.js');
  return globalThis.VideoEvidence;
}
const sources=[{id:'S1',task_id:'one',text:'<img src=x onerror=alert(1)>',start:0,end:5},
  {id:'S2',task_id:'one',text:'没有时间戳',start:null,end:null}];
test('source IDs and task ownership are a strict whitelist',()=>{
  assert.deepEqual(api().normalize([...sources,{id:'S3',task_id:'other',text:'private'},{id:'evil" onclick="x',task_id:'one',text:'x'}],'one').map(s=>s.id),['S1','S2']);
  assert.deepEqual(api().normalize(sources,'other'),[]);
});
test('only supplied citation IDs become source references',()=>{
  const parts=api().parts('事实 [S1] 和伪造 [S999]。',sources,'one');
  assert.equal(parts.filter(p=>p.source).length,1);
  assert.ok(parts.some(p=>p.text.includes('[S999]')));
});
test('source HTML escapes untrusted text and has no fabricated timestamp',()=>{
  const html=api().panelHTML(sources,'one','evidence-a');
  assert.ok(html.includes('&lt;img'));
  assert.ok(!html.includes('<img'));
  assert.ok(html.includes('无时间戳'));
  assert.ok(html.includes('0:00'));
});
test('duplicate references and invalid timestamps cannot create extra links',()=>{
  const clean=api().normalize([...sources,sources[0],{id:'S3',task_id:'one',text:'bad',start:-1,end:Infinity}],'one');
  assert.equal(clean.length,3);
  assert.equal(clean[2].start,null);
});
test('media seeking is bounded and absent media remains usable as text',()=>{
  const media={hidden:false,duration:10,currentTime:0};
  assert.equal(api().seek(media,{start:4}),true);
  assert.equal(media.currentTime,4);
  assert.equal(api().seek(media,{start:100}),true);
  assert.equal(media.currentTime,10);
  assert.equal(api().seek(media,{start:null}),false);
  assert.equal(api().seek(null,{start:0}),false);
});

test('sources without playable media keep time labels without a playback action', () => {
  const html = api().panelHTML(sources, 'one', 'subtitle', false);
  assert.ok(html.includes('0:00'));
  assert.ok(!html.includes('data-evidence-seek'));
});
