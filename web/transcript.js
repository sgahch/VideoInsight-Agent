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
        .map(s => block(s.text.trim(), hasTimestamps ? s.start : null, hasTimestamps ? s.end : null));
      if (blocks.length) return blocks;
    }
    return String(transcript || '').split(/\r?\n/).filter(line => line.trim()).map(line => {
      const match = line.match(/^\[([0-9:.]+)\s*[-–]\s*([0-9:.]+)\]\s*(.*)$/);
      return match && hasTimestamps ? block(match[3], seconds(match[1]), seconds(match[2])) : block(line.trim());
    });
  }

  const api = {transcriptBlocks};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.VideoTranscript = api;
})(typeof window !== 'undefined' ? window : globalThis);
