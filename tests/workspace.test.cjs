const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
test('settings opens the original dialog and restores focus to the trigger',()=>{
 assert.ok(fs.existsSync('web/workspace.js'),'workspace controller is missing');
 const {create}=require('../web/workspace.js');
 const trigger={focus(){doc.activeElement=this}};
 const panel={hidden:false,focus(){doc.activeElement=this},scrollIntoView(){}};
 const dialog={open:false,showModal(){this.open=true},close(){this.open=false},addEventListener(){},querySelector(){return panel}};
 const doc={activeElement:trigger,body:{dataset:{}},getElementById(id){return id==='workspaceSettings'?dialog:panel}};
 const workspace=create({document:doc});
 assert.equal(workspace.openSettings('platform'),true);
 assert.equal(dialog.open,true);
 assert.equal(doc.getElementById('cookies'),panel);
 workspace.closeSettings();
 assert.equal(doc.activeElement,trigger);
 assert.equal(dialog.open,false);
});
test('pane changes preserve nodes and notify the application once',()=>{
 assert.ok(fs.existsSync('web/workspace.js'),'workspace controller is missing');
 const {create}=require('../web/workspace.js');let calls=[];
 const doc={body:{dataset:{}},getElementById(){return null}};
 const workspace=create({document:doc,onPaneChange:p=>calls.push(p)});
 workspace.setPane('chat');workspace.setPane('chat');
 assert.equal(doc.body.dataset.readerPane,'chat');
 assert.deepEqual(calls,['chat']);
 workspace.setView('detail');assert.equal(doc.body.dataset.view,'detail');
});
