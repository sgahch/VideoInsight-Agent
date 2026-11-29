(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.VideoNotes = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const MAX_TITLE = 200;
  const MAX_BODY = 8000;
  const STATE_TEXT = { available: '可用', changed: '原文已变化', unavailable: '来源任务已删除' };

  function formatTime(seconds) {
    const n = Math.floor(seconds);
    const h = Math.floor(n / 3600), m = Math.floor((n % 3600) / 60), s = String(n % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
  }

  function cleanFilename(title) {
    const cleaned = String(title || '笔记').replace(/[\\/:*?"<>|\s]+/g, '-').slice(0, 40);
    return cleaned || '笔记';
  }

  function toMarkdown(notes) {
    return (Array.isArray(notes) ? notes : []).map((note) => {
      const lines = [`# ${note.title}`, ''];
      if (note.source_kind === 'answer') {
        lines.push(`> AI 回答摘录：${String(note.answer_excerpt || '')}`);
        if (!note.source_blocks_snapshot || !note.source_blocks_snapshot.length) {
          lines.push('> 尚无可验证原文引用');
        }
        lines.push('');
      }
      if (note.source_blocks_snapshot && note.source_blocks_snapshot.length) {
        lines.push('## 原文引用', '');
        for (const block of note.source_blocks_snapshot) {
          const time = (block.start !== null && block.end !== null)
            ? `${formatTime(block.start)}–${formatTime(block.end)}` : '无时间戳';
          lines.push(`[${block.id}] ${time}`, '', String(block.text), '');
        }
      }
      lines.push('## 我的理解', '', String(note.body || ''), '');
      lines.push(`- 来源：${note.source_title || '未知'}`);
      if (note.source_url && !note.source_url.startsWith('upload://') && !note.source_url.startsWith('regenerate://')) {
        lines.push(`- 链接：${note.source_url}`);
      }
      if (STATE_TEXT[note.source_state]) lines.push(`- 来源状态：${STATE_TEXT[note.source_state]}`);
      lines.push(`- 更新于：${note.updated_at}`, '');
      return lines.join('\n');
    }).join('\n---\n\n');
  }

  function defaultDownload(text, filename) {
    const blob = new Blob([text], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function create({ document: doc = globalThis.document, fetchJson, getEpoch = () => 0,
                    onLocate = () => {}, onNavigate = () => {}, onStatus = () => {},
                    download = defaultDownload, confirm = (message) => globalThis.confirm?.(message) ?? false } = {}) {
    const state = { epoch: getEpoch(), taskFilter: null, query: '', cursor: null,
                    dirty: false, saving: false, mode: 'create', note: null,
                    currentKey: null, lastSavedContent: null, disposed: false,
                    confirmDiscard: false };

    function root() {
      let container = doc.getElementById('notesView');
      if (!container) {
        container = doc.createElement('section');
        container.id = 'notesView';
        container.className = 'notes-view';
        (doc.querySelector('.main-canvas') || doc.body).append(container);
        buildLibrary(container);
        buildEditor();
      }
      return container;
    }

    function buildEditor() {
      const dialog = doc.createElement('dialog');
      dialog.id = 'noteEditorDialog';
      dialog.className = 'note-editor-dialog';
      const titleLabel = doc.createElement('label');
      titleLabel.htmlFor = 'noteTitle';
      titleLabel.textContent = '标题';
      const title = doc.createElement('input');
      title.id = 'noteTitle';
      const titleCount = doc.createElement('span');
      titleCount.id = 'noteTitleCount';
      titleCount.className = 'note-counter';
      const bodyLabel = doc.createElement('label');
      bodyLabel.htmlFor = 'noteBody';
      bodyLabel.textContent = '我的理解';
      const body = doc.createElement('textarea');
      body.id = 'noteBody';
      const bodyCount = doc.createElement('span');
      bodyCount.id = 'noteBodyCount';
      bodyCount.className = 'note-counter';
      const quote = doc.createElement('div');
      quote.id = 'noteQuote';
      quote.className = 'note-quote';
      const status = doc.createElement('p');
      status.id = 'noteSaveStatus';
      status.className = 'note-save-status';
      status.setAttribute('aria-live', 'polite');
      const save = doc.createElement('button');
      save.type = 'button'; save.id = 'noteSaveBtn'; save.className = 'btn';
      save.textContent = '保存笔记';
      const cancel = doc.createElement('button');
      cancel.type = 'button'; cancel.id = 'noteCancelBtn'; cancel.className = 'btn btn-secondary';
      cancel.textContent = '取消';
      dialog.append(titleLabel, title, titleCount, quote, bodyLabel, body, bodyCount, status, save, cancel);
      doc.body.append(dialog);
      const markDirty = () => { state.dirty = true; state.confirmDiscard = false; syncCounters(); };
      title.addEventListener('input', markDirty);
      body.addEventListener('input', markDirty);
      save.addEventListener('click', () => void saveDraft());
      cancel.addEventListener('click', () => closeEditor());
      let escapeHandled = false;
      dialog.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
          event.preventDefault();
          escapeHandled = true;
          closeEditor();
          setTimeout(() => { escapeHandled = false; }, 0);
        }
      });
      dialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        if (escapeHandled) { escapeHandled = false; return; }
        closeEditor();
      });
    }

    function syncCounters() {
      const title = doc.getElementById('noteTitle');
      const body = doc.getElementById('noteBody');
      const titleCount = doc.getElementById('noteTitleCount');
      const bodyCount = doc.getElementById('noteBodyCount');
      if (titleCount) titleCount.textContent = `${Array.from(title?.value || '').length}/${MAX_TITLE}`;
      if (bodyCount) bodyCount.textContent = `${Array.from(body?.value || '').length}/${MAX_BODY}`;
    }

    function openEditor({ taskId = null, anchor = null, answerExcerpt = '', anchorBlocks = null, note = null }) {
      root();
      const dialog = doc.getElementById('noteEditorDialog');
      const title = doc.getElementById('noteTitle');
      const body = doc.getElementById('noteBody');
      const quote = doc.getElementById('noteQuote');
      const status = doc.getElementById('noteSaveStatus');
      state.dirty = false; state.saving = false; state.currentKey = null;
      state.lastSavedContent = null; state.confirmDiscard = false;
      quote.textContent = '';
      status.textContent = '';
      if (note) {
        state.mode = 'edit'; state.note = note;
        title.value = note.title;
        body.value = note.body;
        state.lastSavedContent = `${note.title}\u0000${note.body}`;
        for (const block of note.source_blocks_snapshot || []) appendQuote(quote, block);
        if (note.source_kind === 'answer') appendAnswerLabel(quote, note.answer_excerpt);
      } else {
        state.mode = 'create'; state.note = null;
        title.value = ''; body.value = '';
        if (anchorBlocks) for (const block of anchorBlocks) appendQuote(quote, block);
        if (answerExcerpt) appendAnswerLabel(quote, answerExcerpt);
        if (!anchorBlocks && !answerExcerpt) {
          const hint = doc.createElement('p');
          hint.className = 'note-quote-hint';
          hint.textContent = '本条笔记不引用原文。';
          quote.append(hint);
        }
      }
      state.taskId = taskId || note?.source_task_id || null;
      state.anchor = note ? null : anchor;
      state.answerExcerpt = answerExcerpt;
      // 笔记类型由来源决定：带引用的 AI 回答仍是回答类笔记，不能因带引用而变成原文类
      state.sourceKind = note ? note.source_kind : (answerExcerpt ? 'answer' : 'transcript');
      syncCounters();
      dialog.showModal();
      title.focus();
    }

    function appendQuote(quote, block) {
      const item = doc.createElement('div');
      item.className = 'note-quote-block';
      const time = (block.start !== null && block.end !== null)
        ? `${formatTime(block.start)}–${formatTime(block.end)}` : '无时间戳';
      item.textContent = `[${block.id}] ${time}  ${block.text}`;
      quote.append(item);
    }

    function appendAnswerLabel(quote, excerpt) {
      const item = doc.createElement('div');
      item.className = 'note-quote-answer';
      item.textContent = `AI 回答摘录（按客户端摘录保存，未经服务端验证）：${excerpt}`;
      quote.append(item);
    }

    function closeEditor() {
      const dialog = doc.getElementById('noteEditorDialog');
      if (state.dirty && !state.confirmDiscard) {
        state.confirmDiscard = true;
        const status = doc.getElementById('noteSaveStatus');
        if (status) status.textContent = '有未保存的修改：再次按 Escape 或点击取消将放弃草稿。';
        return;
      }
      if (dialog?.open) dialog.close();
      state.dirty = false; state.saving = false; state.currentKey = null; state.confirmDiscard = false;
    }

    async function saveDraft() {
      if (state.saving || state.disposed) return;
      const dialog = doc.getElementById('noteEditorDialog');
      const title = doc.getElementById('noteTitle').value;
      const body = doc.getElementById('noteBody').value;
      const status = doc.getElementById('noteSaveStatus');
      const content = `${title}\u0000${body}`;
      if (!title.trim() || !body.trim()) { status.textContent = '标题和正文都不能为空。'; return; }
      if (Array.from(title).length > MAX_TITLE || Array.from(body).length > MAX_BODY) {
        status.textContent = `标题不超过 ${MAX_TITLE} 字符，正文不超过 ${MAX_BODY} 字符。`;
        return;
      }
      if (state.currentKey && content !== state.lastAttemptContent) state.currentKey = null;
      if (!state.currentKey) state.currentKey = (globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`);
      state.lastAttemptContent = content;
      state.saving = true;
      const saveBtn = doc.getElementById('noteSaveBtn');
      if (saveBtn) saveBtn.disabled = true;
      status.textContent = '保存中…';
      const epoch = state.epoch;
      try {
        if (state.mode === 'edit') {
          await fetchJson(`/api/notes/${state.note.note_id}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ revision: state.note.revision, title, body }),
          });
        } else {
          await fetchJson(`/tasks/${state.taskId}/notes`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              idempotency_key: state.currentKey,
              source_kind: state.sourceKind || (state.anchor ? 'transcript' : 'answer'),
              anchor: state.anchor || null,
              answer_excerpt: state.answerExcerpt || '',
              title,
              body,
            }),
          });
        }
        if (epoch !== getEpoch() || state.disposed) return;
        status.textContent = '';
        state.dirty = false;
        state.lastSavedContent = content;
        if (dialog?.open) dialog.close();
        onStatus('笔记已保存');
        if (doc.getElementById('notesView') && !doc.getElementById('notesView').hidden) {
          state.cursor = null;
          void loadPage();
        }
      } catch (error) {
        if (epoch !== getEpoch() || state.disposed) return;
        status.textContent = error.status === 409
          ? `保存冲突（409）：笔记已在别处修改，草稿已保留，请查看最新版本后重试。`
          : `保存失败：${error.message}。草稿已保留，可再次点击保存。`;
      } finally {
        state.saving = false;
        if (saveBtn) saveBtn.disabled = false;
      }
    }

    function buildLibrary(container) {
      const header = doc.createElement('header');
      header.className = 'notes-header';
      const heading = doc.createElement('h2');
      heading.textContent = '我的笔记';
      const search = doc.createElement('input');
      search.type = 'search';
      search.id = 'notesSearch';
      search.placeholder = '搜索标题、正文或引用';
      search.setAttribute('aria-label', '搜索笔记');
      const exportAll = doc.createElement('button');
      exportAll.type = 'button';
      exportAll.className = 'mini-btn';
      exportAll.id = 'notesExportTaskBtn';
      exportAll.textContent = '导出本片';
      exportAll.hidden = true;
      header.append(heading, search, exportAll);
      const list = doc.createElement('div');
      list.id = 'notesList';
      list.className = 'notes-list';
      const more = doc.createElement('button');
      more.type = 'button';
      more.id = 'notesMoreBtn';
      more.className = 'btn btn-secondary';
      more.textContent = '加载更多';
      more.hidden = true;
      const status = doc.createElement('p');
      status.id = 'notesListStatus';
      status.className = 'notes-list-status';
      status.setAttribute('aria-live', 'polite');
      container.append(header, list, more, status);
      search.addEventListener('input', () => {
        state.query = search.value;
        state.cursor = null;
        void loadPage();
      });
      more.addEventListener('click', () => void loadPage());
      exportAll.addEventListener('click', () => { if (state.taskFilter) void exportTask(state.taskFilter); });
    }

    function showLibrary({ taskId = null, q = '' } = {}) {
      const container = root();
      container.hidden = false;
      state.taskFilter = taskId;
      state.query = q;
      state.cursor = null;
      const search = doc.getElementById('notesSearch');
      if (search && search.value !== q) search.value = q;
      const exportBtn = doc.getElementById('notesExportTaskBtn');
      if (exportBtn) exportBtn.hidden = !taskId;
      void loadPage();
    }

    async function loadPage() {
      if (state.disposed) return;
      const epoch = state.epoch;
      const list = doc.getElementById('notesList');
      const more = doc.getElementById('notesMoreBtn');
      const status = doc.getElementById('notesListStatus');
      const params = new URLSearchParams();
      params.set('limit', '20');
      if (state.taskFilter) params.set('task_id', state.taskFilter);
      if (state.query) params.set('q', state.query);
      if (state.cursor) params.set('cursor', state.cursor);
      try {
        const page = await fetchJson(`/api/notes?${params.toString()}`, {}, 10000);
        if (epoch !== getEpoch() || state.disposed) return;
        if (!state.cursor) list.textContent = '';
        for (const note of page.items) list.append(renderNoteRow(note));
        state.cursor = page.next_cursor || null;
        more.hidden = !state.cursor;
        status.textContent = list.children.length ? '' : '还没有笔记。选中原文块或 AI 回答后记笔记。';
      } catch (error) {
        if (epoch === getEpoch()) status.textContent = `笔记列表加载失败：${error.message}`;
      }
    }

    function renderNoteRow(note) {
      const row = doc.createElement('article');
      row.className = 'notes-row';
      const info = doc.createElement('div');
      info.className = 'notes-row-info';
      const title = doc.createElement('h3');
      title.textContent = note.title;
      const meta = doc.createElement('p');
      meta.className = 'notes-row-meta';
      const kind = note.source_kind === 'answer' ? 'AI 回答摘录' : '原文';
      meta.textContent = `${kind} · ${note.source_title || '未知来源'} · ${STATE_TEXT[note.source_state] || ''} · ${note.updated_at}`;
      info.append(title, meta);
      const actions = doc.createElement('div');
      actions.className = 'notes-row-actions';
      const locate = doc.createElement('button');
      locate.type = 'button'; locate.className = 'mini-btn'; locate.textContent = '定位';
      locate.hidden = !(note.source_state === 'available' && note.source_blocks_snapshot?.length);
      locate.addEventListener('click', () => onLocate({
        taskId: note.source_task_id,
        anchor: { document_version: note.document_version,
                  block_ids: note.source_blocks_snapshot.map((b) => b.id) },
      }));
      const edit = doc.createElement('button');
      edit.type = 'button'; edit.className = 'mini-btn'; edit.textContent = '编辑';
      edit.addEventListener('click', () => openEditor({ note }));
      const remove = doc.createElement('button');
      remove.type = 'button'; remove.className = 'mini-btn'; remove.textContent = '删除';
      remove.addEventListener('click', async () => {
        if (!confirm(`删除笔记「${note.title}」？删除后不提供回收站。`)) return;
        const epoch = state.epoch;
        try {
          await fetchJson(`/api/notes/${note.note_id}?revision=${note.revision}`, { method: 'DELETE' }, 10000);
          if (epoch === getEpoch()) { state.cursor = null; void loadPage(); }
        } catch (error) {
          onStatus(error.status === 409 ? '笔记已在别处修改，删除未执行。' : `删除失败：${error.message}`);
        }
      });
      const save = doc.createElement('button');
      save.type = 'button'; save.className = 'mini-btn'; save.textContent = '导出';
      save.addEventListener('click', () => exportNote(note));
      actions.append(locate, edit, save, remove);
      row.append(info, actions);
      return row;
    }

    function exportNote(note) {
      download(toMarkdown([note]), `${cleanFilename(note.title)}.md`);
    }

    async function exportTask(taskId) {
      const notes = [];
      let cursor = null;
      do {
        const params = new URLSearchParams();
        params.set('limit', '100');
        params.set('task_id', taskId);
        if (cursor) params.set('cursor', cursor);
        const page = await fetchJson(`/api/notes?${params.toString()}`, {}, 15000);
        notes.push(...page.items);
        cursor = page.next_cursor || null;
      } while (cursor);
      download(toMarkdown(notes), `${cleanFilename(notes[0]?.source_title || '本片笔记')}-笔记.md`);
    }

    return {
      openEditor, showLibrary, exportNote, exportTask,
      deactivate() {
        state.dirty = false; state.saving = false; state.currentKey = null;
        state.cursor = null;
        const dialog = doc.getElementById('noteEditorDialog');
        if (dialog?.open) dialog.close();
      },
      dispose() { this.deactivate(); state.disposed = true; },
    };
  }

  return { create, toMarkdown, cleanFilename };
});
