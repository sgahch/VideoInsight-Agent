const {test}=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');
function make(options={}){assert.ok(fs.existsSync('web/import-controller.js'),'import controller missing');return require('../web/import-controller.js').create(options)}
test('changing input type and mode keeps file and URL and excludes comments for files',()=>{
 const importer=make();const file={name:'test.mp4'};importer.setUrl('https://example.com/v');importer.setFile(file);importer.setKind('file');importer.setMode('interview');
 assert.equal(importer.getDraft().file,file);assert.equal(importer.getDraft().url,'https://example.com/v');assert.equal(importer.getDraft().withComments,false);
 importer.setKind('link');assert.equal(importer.getDraft().withComments,true);assert.equal(importer.getDraft().mode,'interview');
});
test('two concurrent submissions cause only one operation and preserve a failed draft',async()=>{
 let finish,calls=0;const pending=new Promise(resolve=>finish=resolve);const importer=make({submitLink:async()=>{calls++;await pending;throw Error('offline')}});importer.setUrl('https://example.com/v');
 const first=importer.submit();await importer.submit();assert.equal(calls,1);finish();await assert.rejects(first,/offline/);assert.equal(importer.getDraft().url,'https://example.com/v');
});
test('unavailable storage still allows an in-memory draft and invalid preferences fall back',()=>{
 const storage={getItem(){throw Error('blocked')},setItem(){throw Error('blocked')}};let warned=false;
 const importer=make({storage,onStorageError:()=>warned=true});importer.setUrl('https://example.com/a');assert.equal(importer.getDraft().url,'https://example.com/a');assert.equal(importer.getDraft().mode,'summary');assert.equal(warned,true);
});
