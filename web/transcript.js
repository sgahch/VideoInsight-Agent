(function (root) {
  'use strict';

  function seconds(value) {
    const parts = String(value).split(':').map(Number);
    if (parts.some(part => !Number.isFinite(part) || part < 0)) return null;
    return parts.reduce((total, part) => total * 60 + part, 0);
  }

  function block(text, start = null, end = null) {
    const valid = typeof start === 'number' && typeof end === 'number' &&
      Number.isFinite(start) && Number.isFinite(end) && start >= 0 && end > start;
    return {start: valid ? start : null, end: valid ? end : null, text};
  }

  function transcriptBlocks(transcript, segments, sourceKind, hasTimestamps = true) {
    if (sourceKind === 'image_post') {
      return String(transcript || '').split(/\r?\n\r?\n(?=\[图片 \d+\]\r?\n)/)
        .filter(page => page.trim()).map(page => block(page.trim()));
    }
    if (Array.isArray(segments)) {
      const blocks = segments.filter(s => s && typeof s.text === 'string' && s.text.trim())
        .map(s => {
          const entry = block(s.text.trim(), hasTimestamps ? s.start : null, hasTimestamps ? s.end : null);
          if (s.speaker != null && String(s.speaker).trim()) entry.speaker = String(s.speaker).trim();
          if (Array.isArray(s.cue_voices) && s.cue_voices.length) entry.voices = s.cue_voices;
          return entry;
        });
      if (blocks.length) return blocks;
    }
    return String(transcript || '').split(/\r?\n/).map(line => line.trim()).filter(Boolean).map(line => {
      const match = line.match(/^\[([0-9:.]+)\s*[-–]\s*([0-9:.]+)\]\s*(.*)$/);
      return match && hasTimestamps ? block(match[3], seconds(match[1]), seconds(match[2])) : block(line.trim());
    });
  }

  function youtubeTimeLink(value, start) {
    if (!Number.isFinite(start) || start < 0) return null;
    let source;
    try { source = new URL(value); } catch (error) { return null; }
    if (!['https:', 'http:'].includes(source.protocol) || source.username || source.password || source.port) return null;
    let id;
    if (['youtu.be', 'www.youtu.be'].includes(source.hostname)) {
      id = source.pathname.match(/^\/([A-Za-z0-9_-]{11})\/?$/)?.[1];
    } else if (['youtube.com', 'www.youtube.com', 'm.youtube.com'].includes(source.hostname)) {
      id = source.pathname === '/watch' ? source.searchParams.get('v')
        : source.pathname.match(/^\/(?:shorts|embed)\/([A-Za-z0-9_-]{11})\/?$/)?.[1];
    }
    if (!id || !/^[A-Za-z0-9_-]{11}$/.test(id)) return null;
    return 'https://www.youtube.com/watch?' + new URLSearchParams({ v: id, t: Math.floor(start) });
  }

  const rolePrefix = /^(主持人|主播|旁白|嘉宾[\d一二三四五六七八九十甲乙丙丁]*|采访者|受访者|提问者|回答者|面试官|候选人|老师|学生|说话人\s*[\w一二三四五六七八九十甲乙丙丁]*|讲话人\s*[\w一二三四五六七八九十甲乙丙丁]*|Speaker[ _-]*[A-Z\d]+)\s*[：:]\s*/iu;
  const sentenceEnd = /[。！？!?….]["'”’」』）]*$/u;
  const newTopic = /^(?:首先|接下来|下面|再来看|另外|最后|其次|关于|说到|换个话题|第[一二三四五六七八九十]+[个点步、，])/u;
  const unfinished = /(?:如果你|所以说|比如说|也就是说|我想说|然后呢|因为|但是)[。…]*$/u;
  const sentenceBreaker = typeof Intl.Segmenter === 'function' ? new Intl.Segmenter('zh', {granularity: 'sentence'}) : null;
  function sentences(text) {
    if (sentenceBreaker) return sentenceBreaker.segment(text);
    return Array.from(text.matchAll(/[^。！？!?]+(?:[。！？!?]+[”’」』]*\s*|$)|[。！？!?]+/gu),
      match => ({segment: match[0], index: match.index}));
  }

  function wordGap(left, right) {
    return /[\p{Script=Latin}\d.,!?;:)]$/u.test(left) && /^[\p{Script=Latin}\d(]/u.test(right) ? ' ' : '';
  }

  function readingParagraphs(transcript, segments, kind, timed = true) {
    const blocks = transcriptBlocks(transcript, segments, kind, timed);
    if (kind === 'image_post') return blocks.map(({text}, source) => ({
      start: null, speaker: '', parts: [{source, offset: 0, text, join: '', start: null}]
    }));
    const structured = Array.isArray(segments) && segments.some(s => typeof s?.text === 'string' && s.text.trim());
    const lines = structured ? [] : String(transcript || '').trim().split(/\r?\n/);
    const hardBreaks = new Set();
    const prefixes = [];
    let blank = false;
    for (const line of lines) {
      if (!line.trim()) { blank = true; continue; }
      if (blank) hardBreaks.add(prefixes.length);
      blank = false;
      const stamp = timed && line.trim().match(/^\[[0-9:.]+\s*[-–]\s*[0-9:.]+\]\s*/);
      prefixes.push(stamp ? stamp[0].length : 0);
    }

    const rows = [];
    let current, lastEnd = null, lastSpeaker = '', lastText = '', length = 0;
    blocks.forEach((b, source) => {
      let speaker = b.speaker || '';
      // Unlabelled physical lines in a plain-text turn continue the previous speaker.
      if (!structured && b.start === null) speaker ||= lastSpeaker;
      let hard = hardBreaks.has(source);
      let first = true;
      for (const line of b.text.matchAll(/[^\r\n]+|\r?\n(?:[ \t]*\r?\n)+/g)) {
        if (!line[0].trim()) { hard = true; continue; }
        const clean = line[0].trimStart();
        const role = clean.match(rolePrefix);
        const names = b.voices || (b.speaker ? [b.speaker] : []);
        const named = names.length && clean.match(/^([^：:\n]{1,64})[：:]\s*/u);
        const label = named && names.includes(named[1].trim()) ? named : role;
        if (label) speaker = label[1].trim();
        const skip = label ? label[0].length : 0;
        const body = clean.slice(skip);
        const base = (prefixes[source] || 0) + line.index + line[0].length - clean.length + skip;
        let previousHadSpace = false;
        for (const sentence of sentences(body)) {
          const text = sentence.segment.trim();
          if (!text) continue;
          const offset = base + sentence.index + sentence.segment.indexOf(text);
          const target = /[\u3400-\u9fff]/u.test(text) ? 136 : 360;
          const pause = first && b.start !== null && lastEnd !== null && b.start - lastEnd >= 2;
          const topic = length >= target / 2 && newTopic.test(text);
          const complete = sentenceEnd.test(lastText) && !unfinished.test(lastText);
          if (!current || hard || current.speaker !== speaker ||
              (topic && pause) || (complete && (length >= target || topic || pause ||
               (first && b.start !== null && current.start !== null && b.start - current.start >= 32)))) {
            current = {speaker, start: first ? b.start : null, parts: []};
            rows.push(current);
            length = 0;
          }
          const join = !current.parts.length ? '' : previousHadSpace ? ' ' : wordGap(lastText, text);
          current.parts.push({source, offset, text, join, start: b.start});
          length += text.length + join.length;
          previousHadSpace = /\s$/u.test(sentence.segment);
          lastText = text;
          first = hard = false;
        }
      }
      lastSpeaker = speaker;
      lastEnd = b.end;
    });
    return rows;
  }

  function legacyStudyAnchor(transcript, segments, paragraph, offset) {
    if (!Number.isInteger(paragraph) || paragraph < 0 || !Number.isInteger(offset) || offset < 0) return null;
    if (!Array.isArray(segments) || segments.map(segment => segment.text).join('') !== transcript) return null;
    const lines = [...transcript.matchAll(/[^\r\n]+/g)].filter(line => line[0].trim());
    const line = lines[paragraph];
    if (!line) return null;
    const characters = Array.from(line[0].trim());
    if (offset >= characters.length) return null;
    const leading = line[0].length - line[0].trimStart().length;
    const target = line.index + leading + characters.slice(0, offset).join('').length;
    let cursor = 0;
    let source = 0;
    for (const { text } of segments) {
      const end = cursor + text.length;
      if (text.trim()) {
        if (target < end) {
          const trimmed = text.trimStart();
          const local = Math.max(0, target - cursor - (text.length - trimmed.length));
          return { paragraph: source, offset: Array.from(trimmed.slice(0, local)).length };
        }
        source++;
      }
      cursor = end;
    }
    return null;
  }

  const api = {transcriptBlocks, readingParagraphs, youtubeTimeLink, legacyStudyAnchor};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.VideoTranscript = api;
})(typeof window !== 'undefined' ? window : globalThis);
