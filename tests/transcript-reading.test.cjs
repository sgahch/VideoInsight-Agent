const test = require('node:test');
const assert = require('node:assert/strict');
const {readingParagraphs, youtubeTimeLink} = require('../web/transcript.js');
const body = row => row.parts.map(part => part.join + part.text).join('');

test('a long legacy monologue breaks only at complete sentences and keeps original offsets', () => {
  const sentence = '今天先讲推理服务，接下来再看项目经验。';
  const text = sentence.repeat(30);
  const rows = readingParagraphs(text);
  assert.ok(rows.length >= 3 && rows.length < 10);
  assert.equal(rows.map(body).join(''), text);
  for (const row of rows) {
    assert.equal(row.start, null);
    assert.equal(row.speaker, '');
    assert.ok(body(row).endsWith('。'));
    for (const p of row.parts) assert.equal(text.slice(p.offset, p.offset + p.text.length), p.text);
  }
});

test('caption wraps and ASR cue boundaries do not break a sentence, speaker turns do', () => {
  const rows = readingParagraphs('', [
    {start: 0, end: 2, speaker: '主持人', text: '先从这段'},
    {start: 2, end: 5, speaker: '主持人', text: '实习经历聊起。'},
    {start: 5, end: 9, speaker: '嘉宾', text: '我的第一份实习在\n一家软件公司。'}
  ]);
  assert.deepEqual(rows.map(body), ['先从这段实习经历聊起。', '我的第一份实习在一家软件公司。']);
  assert.deepEqual(rows.map(r => [r.speaker, r.start]), [['主持人', 0], ['嘉宾', 5]]);
  assert.deepEqual(rows[0].parts.map(p => p.source), [0, 1]);
});

test('honors author paragraphs, role prefixes and suppressed timestamps', () => {
  assert.deepEqual(readingParagraphs('主持人：你怎么看？\n嘉宾：先说\n第一点。\n\n再说第二点。').map(body),
    ['你怎么看？','先说第一点。','再说第二点。']);
  const rows = readingParagraphs('原文', [{text:'版本 3.14 目前可用。',start:4,end:7}], 'video', false);
  assert.equal(rows[0].start, null);
  assert.equal(body(rows[0]), '版本 3.14 目前可用。');
  const long = '这是一个没有说完的长句，'.repeat(45);
  assert.equal(body(readingParagraphs(long)[0]), long);
});

test('a single timed cue has exactly one real time label, OCR remains verbatim', () => {
  const text = '先做一次完整的演示，然后说明结果。'.repeat(27);
  const rows = readingParagraphs(text, [{text, start:12, end:85}]);
  assert.ok(rows.length > 1);
  assert.deepEqual(rows.map(r => r.start).filter(t => t !== null), [12]);
  assert.deepEqual(readingParagraphs('[图片 1]\n标题\n正文', [], 'image_post').map(body), ['[图片 1]\n标题\n正文']);
});

test('two named voices within one caption use the clock once', () => {
  const rows = readingParagraphs('', [{start: 3, end: 11, cue_voices:['林澈','徐宁'], text:'林澈: 你好。\n徐宁: 你好。'}]);
  assert.deepEqual(rows.map(r => [r.speaker, r.start, body(r)]), [['林澈', 3, '你好。'], ['徐宁', null, '你好。']]);
});

test('each piece keeps its own cue time when several cues share a reading paragraph', () => {
  const rows = readingParagraphs('', [
    {start: 0, end: 2.4, text: '读到第一处后'},
    {start: 2.475, end: 5, text: '继续核对第二处。'},
    {start: 5, end: 5, text: '这句缺少有效时间。'},
  ]);
  assert.equal(rows[0].start, 0);
  assert.deepEqual(rows.flatMap(row => row.parts.map(part => [part.text, part.start])), [
    ['读到第一处后', 0], ['继续核对第二处。', 2.475], ['这句缺少有效时间。', null],
  ]);
});

test('all pieces of a split cue retain its real start, while plain or suppressed timings stay inert', () => {
  const text = '这一条很长的字幕有完整的原文。'.repeat(25);
  const segments = [{start: 12.125, end: 88, text}];
  const timed = readingParagraphs('', segments, 'video');
  assert.ok(timed.length > 1);
  assert.ok(timed.flatMap(row => row.parts).every(part => part.start === 12.125));
  assert.ok(readingParagraphs('', segments, 'video', false).flatMap(row => row.parts).every(part => part.start === null));
  assert.equal(readingParagraphs('[00:03.250-00:04.000] 旧任务的原文。')[0].parts[0].start, 3.25);
});

test('YouTube timestamp links keep the real video ID on official hosts', () => {
  const expected = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=85';
  assert.equal(youtubeTimeLink('https://youtu.be/dQw4w9WgXcQ?si=tracking', 85.45), expected);
  assert.equal(youtubeTimeLink('https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=99', 85.45), expected);
  assert.equal(youtubeTimeLink('https://www.youtube.com/shorts/dQw4w9WgXcQ', 85.45), expected);
  assert.equal(youtubeTimeLink('https://www.youtube.com.example.com/watch?v=dQw4w9WgXcQ', 85), null);
  assert.equal(youtubeTimeLink('https://www.youtube.com/watch?v=dQw4w9WgXcQ', -1), null);
});


test('saved learning anchors map to the same phrase after the original text receives sentence cues', () => {
  const { legacyStudyAnchor } = require('../web/transcript.js');
  const segments = [{ text: '   第一段😊。 ' }, { text: '再谈缓存问题。\r\n\r\n' }, { text: '另一个片段。' }];
  const original = segments.map(segment => segment.text).join('');
  assert.deepEqual(legacyStudyAnchor(original, segments, 0, 8), { paragraph: 1, offset: 2 });
  assert.deepEqual(legacyStudyAnchor(original, segments, 1, 1), { paragraph: 2, offset: 1 });
  assert.equal(legacyStudyAnchor(original, segments, 0, 200), null);
  assert.equal(legacyStudyAnchor(original + '意外变化', segments, 0, 1), null);
});
