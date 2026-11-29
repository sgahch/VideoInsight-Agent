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
test('normalize keeps verifiable anchors and drops legacy or broken ones',()=>{
  const withAnchor={id:'S1',task_id:'one',text:'x',start:0,end:5,document_version:'v9',block_ids:['S1']};
  const kept=api().normalize([withAnchor],'one')[0];
  assert.equal(kept.document_version,'v9');
  assert.deepEqual(kept.block_ids,['S1']);
  const broken=[
    {...withAnchor,block_ids:['S1','S1']},
    {...withAnchor,block_ids:['evil"']},
    {...withAnchor,block_ids:'S1'},
    {...withAnchor,block_ids:[]},
    {...withAnchor,document_version:''},
    {...withAnchor,document_version:9},
  ];
  for(const source of api().normalize(broken,'one')){
    assert.equal(source.document_version,null);
    assert.deepEqual(source.block_ids,[]);
  }
  const legacy={id:'S2',task_id:'one',text:'旧引用',start:null,end:null};
  assert.equal(api().normalize([legacy],'one')[0].block_ids.length,0);
});
test('strict full-bracket citations ignore partial and foreign ids',()=>{
  const parts=api().parts('事实 [S1] [S01] [S1x] [s1] [.*]',[{id:'S1',task_id:'one',text:'x'}],'one');
  assert.equal(parts.filter(p=>p.source).length,1);
  assert.ok(parts.some(p=>p.text.includes('[S01]')));
  assert.ok(parts.some(p=>p.text.includes('[.*]')));
});
test('decorate locates only verifiable anchors and never legacy sources',()=>{
  const {makeDocument}=require('./dom-fake.cjs');
  const doc=makeDocument();
  const container=doc.createElement('div');
  container.append(doc.createTextNode('结论 [S1] 和 [S2]。'));
  const locateCalls=[];
  const anchored={id:'S1',task_id:'one',text:'新引用',start:0,end:5,document_version:'v9',block_ids:['S1']};
  const legacy={id:'S2',task_id:'one',text:'旧引用',start:null,end:null};
  api().decorate(container,[anchored,legacy],{taskId:'one',onSeek(){},onLocate:a=>locateCalls.push(a),documentVersion:'v9'});
  const locateButtons=container.querySelectorAll('[data-evidence-locate]');
  assert.equal(locateButtons.length,1,'旧源无可验证锚点不应出现定位按钮');
  locateButtons[0].dispatchEvent('click');
  assert.deepEqual(locateCalls,[{document_version:'v9',block_ids:['S1']}]);
  const container2=doc.createElement('div');
  container2.append(doc.createTextNode('结论 [S1]。'));
  const locateCalls2=[];
  api().decorate(container2,[{...anchored}],{taskId:'one',onLocate:a=>locateCalls2.push(a),documentVersion:'v8'});
  const mismatch=container2.querySelector('[data-evidence-locate]');
  assert.ok(mismatch.disabled,'版本不一致应禁用错位跳转');
  assert.ok(container2.textContent.includes('版本已变化'),'版本不一致应提示');
  mismatch.dispatchEvent('click');
  assert.equal(locateCalls2.length,0);
  const container3=doc.createElement('div');
  container3.append(doc.createTextNode('旧引用 [S2]。'));
  const legacySourceLocateCalls=[];
  api().decorate(container3,[{...legacy,start:5,end:9}],{taskId:'one',onSeek(s){},onLocate:a=>legacySourceLocateCalls.push(a)});
  assert.equal(container3.querySelectorAll('[data-evidence-locate]').length,0);
  assert.equal(legacySourceLocateCalls.length,0);
});
