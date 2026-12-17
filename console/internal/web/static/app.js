// 个人知识库 · 单页（无构建，原生 ES2018）。
// 约定：所有写动作都带 X-CSRF-Token（值来自 kb_csrf cookie）；无编辑、无删除按钮。
'use strict';

const STATE_LABEL = {
  pending: '待确认',
  private: '已确认·私有',
  shared: '已确认·共享',
  rejected: '不入库',
};
const TYPE_LABEL = {
  principle: '原则',
  style: '风格',
  feedback: '反馈',
  fact: '资料',
  pointer: '线索',
  lesson: '教训',
};

let currentState = 'pending';
let items = [];
let selected = new Set();
let cursor = 0;
let pendingShare = null;

const $ = (id) => document.getElementById(id);

function csrfToken() {
  const match = document.cookie.match(/(?:^|;\s*)kb_csrf=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : '';
}

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (options.body) headers['Content-Type'] = 'application/json';
  if (options.method && options.method !== 'GET') headers['X-CSRF-Token'] = csrfToken();
  const response = await fetch(path, Object.assign({ credentials: 'same-origin' }, options, { headers }));
  if (response.status === 401) {
    window.location.href = '/auth/login?next=' + encodeURIComponent('/');
    throw new Error('未登录');
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error((payload.error && payload.error.message) || ('HTTP ' + response.status));
    error.code = payload.error && payload.error.code;
    throw error;
  }
  return payload;
}

function badge(value, label, extraClass) {
  const span = document.createElement('span');
  span.className = 'badge ' + (extraClass || value);
  span.textContent = label;
  return span;
}

function ksBadge(link) {
  if (!link) return '';
  if (link.state === 'ok') return '已共享';
  if (link.state === 'failed') return '投递失败';
  return '同步中';
}

function renderItems() {
  const body = document.querySelector('#items tbody');
  body.innerHTML = '';
  if (!items.length) {
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = 7;
    cell.className = 'empty';
    cell.textContent = '这一栏是空的。';
    row.appendChild(cell);
    body.appendChild(row);
    return;
  }
  for (const item of items) {
    const row = document.createElement('tr');

    const check = document.createElement('td');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = selected.has(item.id);
    box.addEventListener('click', (event) => event.stopPropagation());
    box.addEventListener('change', () => {
      if (box.checked) selected.add(item.id); else selected.delete(item.id);
      updateBatchButtons();
    });
    check.appendChild(box);
    row.appendChild(check);

    const name = document.createElement('td');
    const strong = document.createElement('strong');
    strong.textContent = item.name || '（未命名）';
    name.appendChild(strong);
    row.appendChild(name);

    const type = document.createElement('td');
    type.textContent = TYPE_LABEL[item.kind] || item.kind;
    row.appendChild(type);

    const source = document.createElement('td');
    source.className = 'text';
    const origin = item.source || {};
    const label = origin.title || origin.ref || origin.url || '—';
    if (/^https?:\/\//.test(origin.url || '')) {
      const link = document.createElement('a');
      link.href = origin.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = label;
      link.addEventListener('click', (event) => event.stopPropagation());
      source.appendChild(link);
    } else {
      const span = document.createElement('span');
      span.textContent = label;
      source.appendChild(span);
    }
    row.appendChild(source);

    const updated = document.createElement('td');
    updated.textContent = new Date(item.updated_ms).toLocaleString();
    row.appendChild(updated);

    const state = document.createElement('td');
    state.appendChild(badge(item.state, STATE_LABEL[item.state] || item.state));
    row.appendChild(state);

    const ks = document.createElement('td');
    ks.textContent = '';
    row.appendChild(ks);
    if (item.state === 'shared') {
      api('/api/items/' + encodeURIComponent(item.id)).then((detail) => {
        if (detail.ks_link) ks.textContent = ksBadge(detail.ks_link);
      }).catch(() => {});
    }

    row.addEventListener('click', () => openDetail(item.id));
    body.appendChild(row);
  }
}

async function load(state, append) {
  currentState = state;
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.classList.toggle('active', tab.dataset.state === state);
  });
  $('panel-list').hidden = state === 'help' || state === 'tasks';
  $('panel-help').hidden = state !== 'help';
  $('panel-tasks').hidden = state !== 'tasks';
  if (state === 'help') { await loadHelp(); return; }
  if (state === 'tasks') { await loadTasks(); return; }
  if (!append) { items = []; selected.clear(); cursor = 0; }
  const params = new URLSearchParams({ state: state, limit: '50' });
  if (append && cursor) params.set('cursor', String(cursor));
  const payload = await api('/api/items?' + params.toString());
  const incoming = payload.items || [];
  items = append ? items.concat(incoming) : incoming;
  cursor = payload.next_cursor || 0;
  $('more').hidden = !cursor;
  renderItems();
  updateBatchButtons();
  refreshCounts();
  renderStatus();
}

async function refreshCounts() {
  try {
    const payload = await api('/api/stats');
    const counts = payload.counts || {};
    for (const state of ['pending', 'private', 'shared', 'rejected']) {
      $('c-' + state).textContent = counts[state] ? String(counts[state]) : '';
    }
    window.__ksReport = payload.ks || null;
  } catch (error) { /* 统计失败不影响列表 */ }
}

function renderStatus() {
  const parts = [];
  const ks = window.__ksReport;
  if (ks && ks.ok) {
    parts.push('共享库：可用');
  } else if (ks) {
    parts.push('共享库：不可用（' + (ks.error || '未知原因') + '）');
  }
  parts.push('条目 ' + items.length + ' 条');
  $('status').textContent = parts.join(' · ');
}

function updateBatchButtons() {
  const disabled = selected.size === 0;
  $('batch-private').disabled = disabled;
  $('batch-shared').disabled = disabled;
  $('batch-reject').disabled = disabled;
  $('list-hint').textContent = disabled ? '' : ('已选 ' + selected.size + ' 条');
}

async function openDetail(id) {
  try {
    const detail = await api('/api/items/' + encodeURIComponent(id));
    const item = detail.item;
    $('d-name').textContent = item.name || '（未命名）';
    $('d-meta').textContent = [
      TYPE_LABEL[item.kind] || item.kind,
      STATE_LABEL[item.state] || item.state,
      '更新于 ' + new Date(item.updated_ms).toLocaleString(),
      detail.ks_link ? '共享：' + ksBadge(detail.ks_link) : '未共享',
    ].join(' · ');
    $('d-text').textContent = item.text;
    const sourceLine = $('d-source');
    sourceLine.innerHTML = '';
    const origin = item.source || {};
    if (/^https?:\/\//.test(origin.url || '')) {
      const label = document.createElement('span');
      label.textContent = '来源：';
      const link = document.createElement('a');
      link.href = origin.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = origin.title || origin.url;
      sourceLine.appendChild(label);
      sourceLine.appendChild(link);
    } else if (origin.title || origin.ref) {
      sourceLine.textContent = '来源：' + (origin.title || origin.ref);
    }

    const audit = $('d-audit');
    audit.innerHTML = '';
    for (const decision of detail.decisions || []) {
      const li = document.createElement('li');
      li.textContent = new Date(decision.at_ms).toLocaleString() + ' · '
        + (decision.action || '') + '：' + (decision.before_state || '') + ' → ' + (decision.after_state || '')
        + (decision.note ? ('（' + decision.note + '）') : '');
      audit.appendChild(li);
    }
    const actions = $('d-actions');
    actions.innerHTML = '';
    actions.appendChild(actionButton('确认入库', 'primary', () => markOne(item.id, 'confirm_private')));
    actions.appendChild(actionButton('确认并共享', '', () => askShare([item])));
    actions.appendChild(actionButton('不入库', 'ghost', () => markOne(item.id, 'reject')));
    if (item.state === 'shared') {
      actions.appendChild(actionButton('撤回共享', 'ghost', () => markOne(item.id, 'unshare')));
    }
    $('drawer').hidden = false;
  } catch (error) {
    alert('打开失败：' + error.message);
  }
}

function actionButton(label, kind, handler) {
  const button = document.createElement('button');
  button.className = 'btn ' + (kind || '');
  button.textContent = label;
  button.addEventListener('click', handler);
  return button;
}

async function markOne(id, action) {
  try {
    await api('/api/items/' + encodeURIComponent(id) + '/mark', {
      method: 'POST', body: JSON.stringify({ action: action }),
    });
    $('drawer').hidden = true;
    await load(currentState, false);
    toast('已' + (STATE_LABEL[actionTarget(action)] || '更新'));
  } catch (error) {
    alert('没成功：' + error.message);
  }
}

function actionTarget(action) {
  if (action === 'confirm_shared') return 'shared';
  if (action === 'confirm_private') return 'private';
  if (action === 'unshare') return 'private';
  return 'rejected';
}

async function markBatch(action) {
  const ids = Array.from(selected);
  if (!ids.length) return;
  try {
    const payload = await api('/api/items/batch', {
      method: 'POST', body: JSON.stringify({ ids: ids, action: action }),
    });
    const ok = (payload.results || []).filter((row) => row.ok).length;
    selected.clear();
    await load(currentState, false);
    toast('批量完成 ' + ok + ' 条');
  } catch (error) {
    alert('批量失败：' + error.message);
  }
}

function askShare(targets) {
  // 共享前必须原文展示将离机的内容；批量时最多列前 3 条正文。
  const preview = targets.slice(0, 3).map((item) => item.text).join('\n\n---\n\n');
  $('m-text').textContent = preview;
  $('m-count').textContent = targets.length > 3
    ? ('共 ' + targets.length + ' 条，这里只展示前 3 条正文')
    : ('共 ' + targets.length + ' 条');
  pendingShare = targets;
  $('modal').hidden = false;
}

async function confirmShare() {
  const targets = pendingShare || [];
  $('modal').hidden = true;
  pendingShare = null;
  try {
    if (targets.length === 1) {
      await api('/api/items/' + encodeURIComponent(targets[0].id) + '/mark', {
        method: 'POST', body: JSON.stringify({ action: 'confirm_shared' }),
      });
    } else {
      await api('/api/items/batch', {
        method: 'POST', body: JSON.stringify({ ids: targets.map((item) => item.id), action: 'confirm_shared' }),
      });
      selected.clear();
    }
    await load(currentState, false);
    toast('已确认共享（后台正在投递到共享库）');
  } catch (error) {
    alert('共享失败：' + error.message);
  }
}

const TASK_LABEL = {
  queued: '排队', waiting_machine: '等电脑上线', running: '处理中',
  done: '完成', failed: '失败', cancelled: '已取消',
};

async function loadTasks() {
  const payload = await api('/api/tasks');
  const body = document.querySelector('#tasks tbody');
  body.innerHTML = '';
  const tasks = payload.tasks || [];
  if (!tasks.length) {
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = 7; cell.className = 'empty'; cell.textContent = '还没有任务，粘一个链接试试。';
    row.appendChild(cell); body.appendChild(row);
    return;
  }
  for (const task of tasks) {
    const row = document.createElement('tr');
    const cells = [
      task.url.length > 60 ? task.url.slice(0, 60) + '…' : task.url,
      task.url_kind === 'feishu_doc' ? '飞书文档' : '网页',
      TASK_LABEL[task.state] || task.state,
      task.machine_label || '—',
      task.item_count ? String(task.item_count) : '—',
      new Date(task.submitted_ms).toLocaleString(),
    ];
    for (const text of cells) {
      const cell = document.createElement('td');
      cell.textContent = text;
      row.appendChild(cell);
    }
    const actions = document.createElement('td');
    if (task.state === 'done') {
      const again = document.createElement('button');
      again.className = 'btn ghost'; again.textContent = '重新导入';
      again.addEventListener('click', () => taskAction(task.id, 'reimport'));
      actions.appendChild(again);
    }
    if (task.state === 'queued' || task.state === 'waiting_machine') {
      const cancel = document.createElement('button');
      cancel.className = 'btn ghost'; cancel.textContent = '取消';
      cancel.addEventListener('click', () => taskAction(task.id, 'cancel'));
      actions.appendChild(cancel);
    }
    if (task.error) {
      const detail = document.createElement('div');
      detail.className = 'meta'; detail.textContent = task.error;
      actions.appendChild(detail);
    }
    row.appendChild(actions);
    body.appendChild(row);
  }
}

async function submitTask() {
  const input = $('task-url');
  const url = input.value.trim();
  if (!url) return;
  try {
    const payload = await api('/api/tasks', { method: 'POST', body: JSON.stringify({ url: url }) });
    if (payload.ok) {
      input.value = '';
      await loadTasks();
      toast('任务已排队，等你的电脑领走');
    }
  } catch (error) {
    if (error.code === 'already_imported') {
      alert('这篇链接导过了；在列表里点「重新导入」可以重来。');
      await loadTasks();
      return;
    }
    alert('提交失败：' + error.message);
  }
}

async function taskAction(id, action) {
  try {
    await api('/api/tasks/' + encodeURIComponent(id) + '/' + action, { method: 'POST' });
    await loadTasks();
    toast(action === 'reimport' ? '已重新排队' : '已取消');
  } catch (error) {
    alert('操作失败：' + error.message);
  }
}

async function loadHelp() {
  try {
    const payload = await api('/api/help');
    const panel = $('panel-help');
    panel.innerHTML = '';
    panel.className = 'panel help';
    for (const section of payload.sections || []) {
      const heading = document.createElement('h2');
      heading.textContent = section.heading;
      panel.appendChild(heading);
      for (const line of (section.body || '').split('\n')) {
        if (!line.trim()) continue;
        const paragraph = document.createElement('p');
        paragraph.textContent = line;
        panel.appendChild(paragraph);
      }
    }
  } catch (error) {
    $('panel-help').textContent = '帮助加载失败：' + error.message;
  }
}

function toast(message) {
  const element = document.createElement('div');
  element.textContent = message;
  element.style.cssText = 'position:fixed;bottom:24px;left:50%;transform:translateX(-50%);'
    + 'background:#202124;color:#fff;padding:10px 16px;border-radius:8px;z-index:40;font-size:13px';
  document.body.appendChild(element);
  setTimeout(() => element.remove(), 2600);
}

function wire() {
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => load(tab.dataset.state, false).catch((error) => alert(error.message)));
  });
  $('more').addEventListener('click', () => load(currentState, true));
  $('select-all').addEventListener('change', (event) => {
    selected.clear();
    if (event.target.checked) for (const item of items) selected.add(item.id);
    renderItems();
    updateBatchButtons();
  });
  $('batch-private').addEventListener('click', () => markBatch('confirm_private'));
  $('batch-shared').addEventListener('click', () => {
    const targets = items.filter((item) => selected.has(item.id));
    if (targets.length) askShare(targets);
  });
  $('batch-reject').addEventListener('click', () => markBatch('reject'));
  $('task-submit').addEventListener('click', submitTask);
  $('task-url').addEventListener('keydown', (event) => { if (event.key === 'Enter') submitTask(); });
  $('d-close').addEventListener('click', () => { $('drawer').hidden = true; });
  $('m-cancel').addEventListener('click', () => { $('modal').hidden = true; pendingShare = null; });
  $('m-confirm').addEventListener('click', confirmShare);
  $('logout').addEventListener('click', async () => {
    try {
      await api('/auth/logout', { method: 'POST' });
      window.location.href = '/';
    } catch (error) { alert('退出失败：' + error.message); }
  });
}

async function boot() {
  wire();
  try {
    const me = await api('/api/me');
    $('who').textContent = (me.name || me.open_id || '已登录');
  } catch (error) {
    return; // api() 已经跳转登录
  }
  await load('pending', false).catch((error) => { $('status').textContent = '加载失败：' + error.message; });
}

boot();
