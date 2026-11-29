(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.VideoReadingPosition = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const THROTTLE_MS = 5000;

  function create({ fetchJson, reader, onStatus = () => {} } = {}) {
    let state = {
      taskId: null, epoch: 0, document: null,
      pending: null, timer: null, dirty: false, disposed: false,
    };
    const readerRef = typeof reader === 'function' ? reader : () => reader;

    function clearTimer() {
      if (state.timer !== null) { clearTimeout(state.timer); state.timer = null; }
    }

    function activate({ taskId, epoch, document }) {
      clearTimer();
      state.taskId = taskId;
      state.epoch = epoch;
      state.document = document && typeof document.document_version === 'string' ? document : null;
      state.pending = null;
      state.dirty = false;
    }

    function record(partial = {}) {
      if (!state.taskId || state.disposed) return;
      const changed = [];
      if (typeof partial.block_id === 'string' && partial.block_id) {
        state.pending = state.pending || { document_version: state.document?.document_version || '', block_id: '', seconds: null, tab: 'transcript' };
        state.pending.block_id = partial.block_id;
        changed.push('block');
      }
      if (typeof partial.seconds === 'number' && Number.isFinite(partial.seconds) && partial.seconds >= 0) {
        state.pending = state.pending || { document_version: state.document?.document_version || '', block_id: '', seconds: null, tab: 'transcript' };
        state.pending.seconds = partial.seconds;
        changed.push('seconds');
      }
      if (partial.tab === 'transcript' || partial.tab === 'summary' || partial.tab === 'comments') {
        state.pending = state.pending || { document_version: state.document?.document_version || '', block_id: '', seconds: null, tab: 'transcript' };
        state.pending.tab = partial.tab;
        changed.push('tab');
      }
      if (!changed.length || !state.pending?.block_id) return;
      state.dirty = true;
      if (state.timer === null) {
        const taskId = state.taskId, epoch = state.epoch;
        state.timer = setTimeout(() => flushFor(taskId, epoch), THROTTLE_MS);
      }
    }

    let inflightPayload = null;

    async function flushFor(taskId, epoch) {
      state.timer = null;
      if (state.taskId !== taskId || state.epoch !== epoch || state.disposed) return;
      if (!state.dirty || !state.pending || !state.pending.block_id) return;
      if (inflightPayload === state.pending) return; // 同一份数据已在途，隐藏时不重复补交
      const sent = state.pending;
      const payload = { ...sent };
      inflightPayload = sent;
      try {
        await fetchJson(`/tasks/${taskId}/reading-position`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          keepalive: true,
        });
        if (state.taskId === taskId && state.epoch === epoch && state.pending === sent) {
          state.dirty = false;
        }
      } catch (error) {
        if (state.taskId === taskId && state.epoch === epoch) {
          onStatus(error.status === 409
            ? '原文版本已变化，阅读位置未保存。'
            : '位置暂未同步，下次交互会再次尝试。');
        }
      } finally {
        if (inflightPayload === sent) inflightPayload = null;
      }
    }

    function flush() {
      if (state.taskId === null || state.disposed) return Promise.resolve();
      return flushFor(state.taskId, state.epoch);
    }

    function deactivate() {
      const pending = flush();
      clearTimer();
      state.taskId = null;
      state.pending = null;
      state.dirty = false;
      return pending;
    }

    async function peek() {
      if (state.taskId === null || state.disposed) return null;
      const taskId = state.taskId, epoch = state.epoch;
      try {
        const position = await fetchJson(`/tasks/${taskId}/reading-position`, {}, 10000);
        if (state.taskId !== taskId || state.epoch !== epoch) return null;
        return position || null;
      } catch (error) {
        if (error.status === 404) return null;
        throw error;
      }
    }

    async function restore() {
      if (state.taskId === null || state.disposed) return null;
      const taskId = state.taskId, epoch = state.epoch;
      let position = null;
      try {
        position = await fetchJson(`/tasks/${taskId}/reading-position`, {}, 10000);
      } catch (error) {
        if (error.status === 404) return null;
        throw error;
      }
      if (state.taskId !== taskId || state.epoch !== epoch) return null;
      if (!position) return null;
      if (position.document_version !== state.document?.document_version) {
        onStatus('原文已经更新，上次位置不可恢复。');
        return { stale: true, position };
      }
      const anchor = { document_version: position.document_version, block_ids: [position.block_id] };
      readerRef()?.locate(anchor, { seekMedia: false });
      return position;
    }

    return { activate, record, restore, peek, flush, deactivate, dispose() { deactivate(); state.disposed = true; } };
  }

  return { create };
});
