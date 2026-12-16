const {test} = require('node:test');
const assert = require('node:assert/strict');
const {transcriptBlocks} = require('../web/transcript.js');

test('uses structured segments even when transcript is plain text', () => {
  assert.deepEqual(transcriptBlocks('第一句。第二句。', [
    {start:0,end:4.5,text:'第一句。'}, {start:4.5,end:9,text:'第二句。'}
  ]), [
    {start:0,end:4.5,text:'第一句。'}, {start:4.5,end:9,text:'第二句。'}
  ]);
});
test('preserves legacy timestamped transcripts', () => {
  assert.deepEqual(transcriptBlocks('[00:01.500-00:04] 你好\n[4-8] 世界'), [
    {start:1.5,end:4,text:'你好'}, {start:4,end:8,text:'世界'}
  ]);
});
test('plain paragraphs have no fabricated timestamps and preserve content', () => {
  assert.deepEqual(transcriptBlocks('第一段\n\n第二段 <script>alert(1)</script>'), [
    {start:null,end:null,text:'第一段'}, {start:null,end:null,text:'第二段 <script>alert(1)</script>'}
  ]);
});
test('invalid segment times retain readable text without seek targets', () => {
  assert.deepEqual(transcriptBlocks('原文', [{start:-1,end:5,text:'原文'}]), [
    {start:null,end:null,text:'原文'}
  ]);
  assert.deepEqual(transcriptBlocks('原文', [{start:3,end:2,text:'原文'}]), [
    {start:null,end:null,text:'原文'}
  ]);
});
test('empty or malformed segment arrays fall back to transcript', () => {
  assert.deepEqual(transcriptBlocks('保留内容', [null, {text:'  '}]), [{start:null,end:null,text:'保留内容'}]);
  assert.deepEqual(transcriptBlocks(''), []);
});

test('groups multiline OCR text under each image number and splits audio transcript separately', () => {
  const text = '[作品说明]\n说明\n\n[图片 1]\n第一行\n第二行\n\n[图片 2]\n未识别到可辨文字\n\n[配乐/语音逐字稿]\n那我们是不是该见面了？';
  assert.deepEqual(transcriptBlocks(text, [], 'image_post'), [
    {start:null, end:null, text:'[作品说明]\n说明'},
    {start:null, end:null, text:'[图片 1]\n第一行\n第二行'},
    {start:null, end:null, text:'[图片 2]\n未识别到可辨文字'},
    {start:null, end:null, text:'[配乐/语音逐字稿]\n那我们是不是该见面了？'},
  ]);
});
