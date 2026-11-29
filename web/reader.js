(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.VideoReader = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const MAX_RENDERED = 100;
  const OVERDRAW = 400;
  const BLOCK_ID_RE = /^S[1-9]\d{0,6}$/;

  function isWindow(thing) {
    return Boolean(thing && typeof thing.scrollY === 'number' && typeof thing.innerHeight === 'number');
  }

  function create({ document: doc = globalThis.document, root, scrollRoot = globalThis.window, media, onSelection = () => {}, onActiveBlock = () => {}, onFollowChange = () => {} } = {}) {
    if (!root) throw new Error('reader root element is required');
    const state = {
      blocks: [], version: '', text: '', offsets: [],
      heights: new Map(), estimate: 40, totalHeight: 0, prefix: [0],
      matches: [], matchIndex: -1, query: '',
      following: false, selected: new Set(), activeIndex: -1,
      rendered: new Map(), focusIndex: -1, lastReportedIndex: -1,
      scrollListener: null, mediaListener: null, autoScrollUntil: 0, disposed: false,
    };

    const currentMedia = () => {
      const value = typeof media === 'function' ? media() : media;
      if (!value || value.hidden) return null;
      return value;
    };

    const scrollTop = () => (isWindow(scrollRoot) ? scrollRoot.scrollY : scrollRoot.scrollTop);
    const viewportHeight = () => (isWindow(scrollRoot) ? scrollRoot.innerHeight : scrollRoot.clientHeight);
    const contentTop = () => {
      const rect = root.getBoundingClientRect();
      return isWindow(scrollRoot) ? rect.top + scrollTop() : rect.top - scrollRoot.getBoundingClientRect().top + scrollRoot.scrollTop;
    };

    const blockTop = (index) => state.prefix[index] ?? 0;

    function layout() {
      if (state.disposed || !state.blocks.length) return;
      const top = scrollTop();
      const height = viewportHeight();
      const ct = contentTop();
      const viewStart = top - ct - OVERDRAW;
      const viewEnd = top - ct + height + OVERDRAW;
      const count = state.blocks.length;

      // 二分找窗口起点：第一个 bottom > viewStart 的块。
      let ws = 0, we = count;
      {
        let lo = 0, hi = count;
        while (lo < hi) { const mid = (lo + hi) >> 1; if (blockTop(mid + 1) <= viewStart) lo = mid + 1; else hi = mid; }
        ws = Math.min(lo, count - 1);
      }
      {
        let lo = ws, hi = count;
        while (lo < hi) { const mid = (lo + hi) >> 1; if (blockTop(mid) < viewEnd) lo = mid + 1; else hi = mid; }
        we = Math.min(lo, count);
      }
      if (we - ws > MAX_RENDERED) we = ws + MAX_RENDERED;
      if (state.focusIndex >= 0) {
        if (state.focusIndex < ws) { we = Math.min(ws + MAX_RENDERED, count); ws = Math.max(0, state.focusIndex - Math.floor(MAX_RENDERED / 4)); }
        else if (state.focusIndex >= we) { ws = Math.max(0, state.focusIndex - Math.floor((MAX_RENDERED * 3) / 4)); we = Math.min(count, ws + MAX_RENDERED); }
      }

      const keep = new Map();
      const fragment = [];
      const topSpacer = doc.createElement('div');
      topSpacer.className = 'reader-spacer';
      topSpacer.style.height = `${blockTop(ws)}px`;
      fragment.push(topSpacer);
      for (let i = ws; i < we; i += 1) {
        let el = state.rendered.get(i);
        if (!el) { el = renderBlock(i); state.rendered.set(i, el); }
        keep.set(i, el);
        fragment.push(el);
      }
      const bottomSpacer = doc.createElement('div');
      bottomSpacer.className = 'reader-spacer';
      bottomSpacer.style.height = `${state.totalHeight - blockTop(we)}px`;
      fragment.push(bottomSpacer);
      root.textContent = '';
      for (const node of fragment) root.append(node);
      for (const [index, el] of state.rendered) {
        if (!keep.has(index)) { el.remove(); state.rendered.delete(index); }
      }
      // 可见时测量真实高度并修正缓存；隐藏时保持估算。
      if (root.getBoundingClientRect().height > 0) {
        let measured = 0;
        for (let i = ws; i < we; i += 1) {
          const el = state.rendered.get(i);
          const h = el && el.offsetHeight;
          if (h > 0) { state.heights.set(i, h); measured += h; }
        }
        if (measured > 0 && state.heights.size > 0) {
          let total = 0, n = 0;
          for (const h of state.heights.values()) { total += h; n += 1; }
          state.estimate = total / n;
        }
        state.prefix = [0];
        for (let i = 0; i < count; i += 1) {
          state.prefix.push(state.prefix[i] + (state.heights.get(i) ?? state.estimate));
        }
        state.totalHeight = state.prefix[count];
      }
      syncClasses();
    }

    function blockElement(index) { return state.rendered.get(index) || null; }

    function renderBlock(index) {
      const block = state.blocks[index];
      const el = doc.createElement('article');
      el.className = 'reader-block';
      el.dataset.blockId = block.id;
      if (typeof block.start === 'number' && typeof block.end === 'number' && Number.isFinite(block.start) && Number.isFinite(block.end) && block.start >= 0 && block.end > block.start) {
        const time = doc.createElement('button');
        time.type = 'button';
        time.className = 'reader-time';
        time.textContent = `${formatTime(block.start)}–${formatTime(block.end)}`;
        time.title = '定位到此时刻（不改变播放状态）';
        time.addEventListener('click', () => seekTo(block.start));
        el.append(time);
      }
      const body = doc.createElement('p');
      body.className = 'reader-text';
      body.textContent = block.text;
      el.append(body);
      const select = doc.createElement('button');
      select.type = 'button';
      select.className = 'reader-select';
      select.setAttribute('aria-pressed', 'false');
      select.title = '整块选段（用于就这段追问或记笔记）';
      select.addEventListener('click', () => toggleSelection(index, select));
      el.append(select);
      return el;
    }

    function syncClasses() {
      for (const [index, el] of state.rendered) {
        const block = state.blocks[index];
        el.classList.toggle('reader-active', index === state.activeIndex);
        el.classList.toggle('reader-selected', state.selected.has(block.id));
        const select = el.querySelector('.reader-select');
        if (select) {
          select.textContent = state.selected.has(block.id) ? '已选段' : '选段';
          select.setAttribute('aria-pressed', String(state.selected.has(block.id)));
        }
      }
    }

    function formatTime(seconds) {
      const n = Math.floor(seconds);
      const h = Math.floor(n / 3600), m = Math.floor((n % 3600) / 60), s = String(n % 60).padStart(2, '0');
      return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
    }

    function seekTo(seconds) {
      const m = currentMedia();
      if (!m || !Number.isFinite(seconds) || seconds < 0) return false;
      try {
        m.currentTime = Number.isFinite(m.duration) && m.duration > 0 ? Math.min(seconds, m.duration) : seconds;
        return true;
      } catch { return false; }
    }

    function scrollToBlock(index) {
      const el = blockElement(index);
      if (!el) return;
      state.autoScrollUntil = Date.now() + 200;
      // 滚到块顶：尾部块被底部钳制时顶部视口线仍落在目标块内，
      // 迟到的布局位移不会把位置/跟随改写回前面的块。
      try { el.scrollIntoView({ block: 'start' }); } catch { el.scrollIntoView(); }
    }

    function toggleSelection(index, button) {
      const block = state.blocks[index];
      const ids = [...state.selected];
      if (ids.includes(block.id)) state.selected.delete(block.id);
      else state.selected.add(block.id);
      const ordered = state.blocks.filter((b) => state.selected.has(b.id)).map((b) => b.id);
      syncClasses();
      onSelection({ document_version: state.version, block_ids: ordered });
      if (button) button.focus();
    }

    function stopFollowing(reason) {
      if (!state.following) return;
      state.following = false;
      onFollowChange(false);
    }

    function onScroll() {
      if (Date.now() < state.autoScrollUntil) return;
      stopFollowing();
      layout();
      reportVisibleBlock();
    }

    function reportVisibleBlock() {
      if (!state.blocks.length) return;
      // 搜索进行中：滚动/布局位移后仍以当前命中块为阅读位置，不被前面的块改写。
      const current = state.matches[state.matchIndex];
      if (current && state.rendered.has(current.block_index)) { reportBlock(current.block_index); return; }
      const height = viewportHeight();
      const target = scrollTop() - contentTop() + height * 0.25;
      let index = -1;
      for (let i = 0; i < state.blocks.length; i += 1) {
        const bottom = blockTop(i) + (state.heights.get(i) ?? state.estimate);
        if (bottom >= target) { index = i; break; }
      }
      if (index >= 0) reportBlock(index);
    }

    function reportBlock(index) {
      if (index < 0 || index >= state.blocks.length || index === state.lastReportedIndex) return;
      state.lastReportedIndex = index;
      const m = currentMedia();
      onActiveBlock({ block_id: state.blocks[index].id, seconds: m && Number.isFinite(m.currentTime) ? m.currentTime : null });
    }

    function onTimeUpdate() {
      const m = currentMedia();
      const seconds = m ? Number(m.currentTime) : null;
      const index = findBlockAt(seconds);
      if (index !== state.activeIndex) {
        state.activeIndex = index;
        syncClasses();
        onActiveBlock(index >= 0 ? { block_id: state.blocks[index].id, seconds } : { block_id: null, seconds });
      }
      if (state.following && index >= 0) {
        state.focusIndex = index;
        layout();
        scrollToBlock(index);
      }
    }

    function findBlockAt(seconds) {
      if (!Number.isFinite(seconds) || seconds < 0) return -1;
      let lo = 0, hi = state.blocks.length - 1, found = -1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        const b = state.blocks[mid];
        const timed = typeof b.start === 'number' && typeof b.end === 'number' && b.start >= 0 && b.end > b.start;
        if (!timed) { hi = mid - 1; continue; }
        if (seconds < b.start) hi = mid - 1;
        else { found = mid; lo = mid + 1; }
      }
      return found;
    }

    function markMatches() {
      const current = state.matches[state.matchIndex] || null;
      for (const [index, el] of state.rendered) {
        const body = el.querySelector('.reader-text');
        if (!body) continue;
        if (!state.query) { body.textContent = state.blocks[index].text; continue; }
        const currentOrdinal = current && current.block_index === index
          ? state.matches.filter((m) => m.block_index === index).indexOf(current)
          : -1;
        const parts = splitMatches(state.blocks[index].text, state.query);
        if (parts.length === 1) { body.textContent = parts[0].text; continue; }
        body.textContent = '';
        for (const part of parts) {
          if (!part.match) body.append(doc.createTextNode(part.text));
          else {
            const mark = doc.createElement('mark');
            mark.className = 'reader-search-hit';
            if (part.ordinal === currentOrdinal && index === current?.block_index) mark.classList.add('reader-search-current');
            mark.textContent = part.text;
            body.append(mark);
          }
        }
      }
    }

    function splitMatches(text, query) {
      const parts = [];
      let cursor = 0;
      let ordinal = 0;
      while (true) {
        const at = text.indexOf(query, cursor);
        if (at < 0) { parts.push({ text: text.slice(cursor), match: false }); break; }
        if (at > cursor) parts.push({ text: text.slice(cursor, at), match: false });
        parts.push({ text: query, match: true, ordinal });
        ordinal += 1;
        cursor = at + query.length;
      }
      return parts;
    }

    function rebuildIndex() {
      state.text = state.blocks.map((b) => b.text).join('\n');
      state.offsets = [0];
      for (let i = 1; i < state.blocks.length; i += 1) {
        state.offsets.push(state.offsets[i - 1] + state.blocks[i - 1].text.length + 1);
      }
    }

    function search(query) {
      query = String(query ?? '');
      state.query = query;
      state.matches = [];
      state.matchIndex = -1;
      if (!query) { state.focusIndex = -1; markMatches(); return { matches: [], index: -1 }; }
      stopFollowing();
      for (let i = 0; i < state.blocks.length; i += 1) {
        const text = state.blocks[i].text;
        let from = 0;
        while (true) {
          const at = text.indexOf(query, from);
          if (at < 0) break;
          state.matches.push({ block_id: state.blocks[i].id, block_index: i, start: at, length: query.length });
          from = at + query.length;
        }
      }
      if (state.matches.length) {
        state.matchIndex = 0;
        focusMatch(state.matches[0]);
      } else {
        markMatches();
      }
      return { matches: state.matches, index: state.matchIndex };
    }

    function focusMatch(match) {
      state.focusIndex = match.block_index;
      layout();
      const el = blockElement(match.block_index);
      if (el) scrollToBlock(match.block_index);
      markMatches();
      reportBlock(match.block_index);
    }

    function nextMatch(delta) {
      if (!state.matches.length) return false;
      const next = (state.matchIndex + (delta || 1) + state.matches.length) % state.matches.length;
      state.matchIndex = next;
      focusMatch(state.matches[next]);
      return true;
    }

    function locate(anchor, { seekMedia = false } = {}) {
      if (!anchor || anchor.document_version !== state.version) return false;
      const ids = Array.isArray(anchor.block_ids) ? anchor.block_ids : [];
      if (!ids.length || ids.length > 32 || new Set(ids).size !== ids.length) return false;
      const index = state.blocks.findIndex((b) => b.id === ids[0]);
      if (index < 0 || !ids.every((id) => state.blocks.some((b) => b.id === id))) return false;
      stopFollowing();
      state.focusIndex = index;
      layout();
      for (const [, el] of state.rendered) el.classList.remove('reader-located');
      const el = blockElement(index);
      if (el) {
        el.classList.add('reader-located');
        scrollToBlock(index);
      }
      const block = state.blocks[index];
      if (seekMedia && typeof block.start === 'number' && block.end > block.start) seekTo(block.start);
      reportBlock(index);
      return true;
    }

    function load(document) {
      state.blocks = Array.isArray(document.blocks) ? document.blocks.filter((b) => b && typeof b.id === 'string' && BLOCK_ID_RE.test(b.id) && typeof b.text === 'string') : [];
      state.version = typeof document.document_version === 'string' ? document.document_version : '';
      state.heights = new Map();
      state.estimate = 40;
      state.prefix = [0];
      state.totalHeight = state.blocks.length * state.estimate;
      state.matches = []; state.matchIndex = -1; state.query = '';
      state.selected = new Set(); state.activeIndex = -1; state.focusIndex = -1; state.lastReportedIndex = -1;
      state.rendered.forEach((el) => el.remove());
      state.rendered = new Map();
      rebuildIndex();
      if (state.following) { state.following = false; onFollowChange(false); }
      layout();
    }

    function bindScroll(next) {
      unbindScroll();
      if (!next) return;
      state.scrollListener = () => onScroll();
      next.addEventListener('scroll', state.scrollListener);
    }
    function unbindScroll() {
      if (state.scrollListener && scrollRoot) scrollRoot.removeEventListener('scroll', state.scrollListener);
      state.scrollListener = null;
    }
    function bindMedia() {
      const m = typeof media === 'function' ? media() : media;
      if (m && typeof m.addEventListener === 'function') {
        state.mediaListener = () => onTimeUpdate();
        m.addEventListener('timeupdate', state.mediaListener);
      }
    }
    function unbindMedia() {
      const m = typeof media === 'function' ? media() : media;
      if (m && typeof m.removeEventListener === 'function' && state.mediaListener) m.removeEventListener('timeupdate', state.mediaListener);
      state.mediaListener = null;
    }

    bindScroll(scrollRoot);
    bindMedia();
    let resizeObserver = null;
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => layout());
      resizeObserver.observe(root);
    }

    return {
      load,
      getText() { return state.text; },
      search,
      nextMatch,
      locate,
      setFollowing(enabled) {
        const next = Boolean(enabled);
        if (next === state.following) return;
        state.following = next;
        onFollowChange(next);
        if (next) { state.focusIndex = state.activeIndex; layout(); if (state.activeIndex >= 0) scrollToBlock(state.activeIndex); }
      },
      setScrollRoot(next) {
        scrollRoot = next || globalThis.window;
        bindScroll(scrollRoot);
      },
      clearSelection() {
        state.selected.clear();
        syncClasses();
        onSelection({ document_version: state.version, block_ids: [] });
      },
      refresh() { layout(); },
      dispose() {
        state.disposed = true;
        unbindScroll();
        unbindMedia();
        if (resizeObserver) resizeObserver.disconnect();
        state.rendered.forEach((el) => el.remove());
        state.rendered = new Map();
      },
    };
  }

  return { create };
});
