/* 02-sessions.js
 * 会话管理：列表/搜索/创建/删除/切换、任务状态轮询
 *
 * 由 static/app.js 拆分而来（原第 284-702 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
async function loadSessions() {
  try {
    const data = await API.get('/api/sessions');
    state.sessions = Array.isArray(data) ? data : ((data && Array.isArray(data.sessions)) ? data.sessions : []);
    _workspaceSyncFromSession();
    renderSessions();
    updateChatTitle();
  } catch (e) {
    console.error('加载会话失败:', e);
  }
}

// ===== 单会话 / 工作区树 =====
// 单列表：简单对话（workspace_kind=single）；工作区树：项目工作区 + 子会话。
function _workspaceOfSession(sid) {
  if (!Array.isArray(state.sessions)) return '';
  const s = state.sessions.find(x => x.id === sid);
  return (s && s.workspace_id) || '';
}

function _isProjectSession(s) {
  return !!s && s.workspace_kind === 'project';
}

/** 侧栏线条图标：统一 currentColor，不依赖 emoji 字体，深浅色下都保持黑白线条。 */
function workspaceIconSvg(name, size = 15) {
  const paths = {
    folder: '<path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v7A2.5 2.5 0 0 1 18.5 19h-13A2.5 2.5 0 0 1 3 16.5z"/>',
    chevron: '<path d="m9 6 6 6-6 6"/>',
    more: '<circle cx="5" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.3" fill="currentColor" stroke="none"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    pencil: '<path d="M4 20h4L20 8l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    folderOpen: '<path d="M3 8V6.5A2.5 2.5 0 0 1 5.5 4H10l2 2h6.5A2.5 2.5 0 0 1 21 8.5V10"/><path d="M3.5 10h18l-2 8.5a2 2 0 0 1-2 1.5H6a2 2 0 0 1-2-2z"/>',
    trash: '<path d="M4 7h16M9 7V5h6v2M7 7l1 13h8l1-13"/>',
    circle: '<circle cx="12" cy="12" r="7"/>',
  };
  return `<svg class="ws-line-icon" width="${size}" height="${size}" viewBox="0 0 24 24" `
    + `fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" `
    + `stroke-linejoin="round" aria-hidden="true">${paths[name] || paths.folder}</svg>`;
}

function sidebarSectionHtml(key, title, body, count) {
  const collapsed = !!state.collapsedSidebarSections[key];
  return `<section class="side-section${collapsed ? ' collapsed' : ''}" data-side-section="${key}">
    <button type="button" class="side-section-head" data-side-section-toggle="${key}" aria-expanded="${collapsed ? 'false' : 'true'}">
      <span class="side-section-caret">${workspaceIconSvg('chevron', 12)}</span>
      <span class="side-section-title">${escapeHtml(title)}</span>
      ${count ? `<span class="side-section-count">${count}</span>` : ''}
    </button>
    <div class="side-section-body">${body}</div>
  </section>`;
}

function _workspaceById(id) {
  return (state.workspaces || []).find(w => w.id === id) || null;
}

function _workspaceSessions(id) {
  if (!Array.isArray(state.sessions)) return [];
  return _sortSessions(state.sessions.filter(s => _isProjectSession(s) && s.workspace_id === id));
}

function _workspaceSyncFromSession() {
  // 文件预览 / 当前工作区跟随 session；单会话也保留 workspace_id 以读文件。
  if (!Array.isArray(state.sessions)) state.sessions = [];
  if (!Array.isArray(state.workspaces)) state.workspaces = [];
  const s = state.sessions.find(x => x.id === state.currentSessionId);
  if (s && s.workspace_id) {
    state.currentWorkspaceId = s.workspace_id;
    if (_isProjectSession(s)) state.expandedWorkspaces[s.workspace_id] = true;
  }
}

function _workspaceFallback() {
  if (!Array.isArray(state.workspaces)) state.workspaces = [];
  if (!Array.isArray(state.sessions)) state.sessions = [];
  if (state.workspaces.length) return;
  const seen = {};
  state.sessions.filter(_isProjectSession).forEach(s => {
    const id = s.workspace_id;
    if (!id || seen[id]) return;
    seen[id] = true;
    state.workspaces.push({
      id, name: s.workspace_name || '未命名工作区', kind: 'project', session_count: 1,
    });
  });
}

async function loadWorkspaces() {
  try {
    const data = await API.get('/api/workspaces?kind=project');
    state.workspaces = (Array.isArray(data) ? data : []).filter(w => (w.kind || 'project') !== 'single');
  } catch (e) {
    state.workspaces = [];
  }
  _workspaceFallback();
  _workspaceSyncFromSession();
  renderSessions();
}

function _updateSidebarModeTitle() {
  const el = $('#sidebar-mode-title');
  if (el) el.textContent = state.sidebarMode === 'tree' ? '对话与工作区' : '单对话';
  const treeBtn = $('#btn-new-workspace');
  if (treeBtn) treeBtn.classList.toggle('is-tree', state.sidebarMode === 'tree');
}

function setSidebarMode(mode) {
  state.sidebarMode = mode === 'tree' ? 'tree' : 'single';
  try { localStorage.setItem('omni_sidebar_mode', state.sidebarMode); } catch (e) { /* ignore */ }
  _sidebarFilterClose();
  if (state.sidebarMode === 'tree') {
    if ((!state.currentWorkspaceId || !_workspaceById(state.currentWorkspaceId)) && state.workspaces.length) {
      state.currentWorkspaceId = state.workspaces[0].id;
    }
    if (state.currentWorkspaceId) state.expandedWorkspaces[state.currentWorkspaceId] = true;
  }
  renderSessions();
}

function _sidebarFilterClose() {
  const menu = $('#sidebar-filter-menu');
  const btn = $('#btn-sidebar-filter');
  if (menu) menu.classList.add('hidden');
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

function _sidebarFilterToggle() {
  const menu = $('#sidebar-filter-menu');
  const btn = $('#btn-sidebar-filter');
  if (!menu) return;
  const opening = menu.classList.contains('hidden');
  menu.classList.toggle('hidden', !opening);
  if (btn) btn.setAttribute('aria-expanded', opening ? 'true' : 'false');
  _syncFilterMenuActive();
}

function _syncFilterMenuActive() {
  document.querySelectorAll('[data-sidebar-mode]').forEach(el => {
    el.classList.toggle('active', el.dataset.sidebarMode === state.sidebarMode);
  });
  document.querySelectorAll('[data-session-sort]').forEach(el => {
    el.classList.toggle('active', el.dataset.sessionSort === state.sessionSort);
  });
  document.querySelectorAll('[data-session-filter]').forEach(el => {
    el.classList.toggle('active', el.dataset.sessionFilter === state.sessionFilterMode);
  });
}

function _sortSessions(items) {
  const pinned = (items || []).filter(s => !!s.pinned);
  const rest = (items || []).filter(s => !s.pinned);
  const cmp = (a, b) => {
    if (state.sessionSort === 'manual') {
      return Number(a.sort_order || 0) - Number(b.sort_order || 0);
    }
    return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
  };
  pinned.sort(cmp);
  rest.sort(cmp);
  return pinned.concat(rest);
}

function _filteredSessions(items) {
  let out = (items || []).slice();
  if (state.sessionFilterMode === 'active') out = out.filter(s => !s.archived);
  else if (state.sessionFilterMode === 'archived') out = out.filter(s => !!s.archived);
  const kw = (state.sessionFilter || '').trim().toLowerCase();
  if (kw) out = out.filter(s => (s.title || '').toLowerCase().includes(kw));
  return _sortSessions(out);
}

function _sessionGroupHtml(items, opts) {
  const kw = !!(state.sessionFilter || '').trim();
  if (!items.length) return '';
  if (kw) return items.map(_sessionItemHtml).join('');
  let html = '';
  const pinned = items.filter(s => !!s.pinned);
  const rest = items.filter(s => !s.pinned);
  if (pinned.length) {
    html += `<div class="side-group-title">置顶</div>${pinned.map(_sessionItemHtml).join('')}`;
  }
  const buckets = { '今天': [], '昨天': [], '更早': [] };
  rest.forEach(s => buckets[_sessionGroupOf(s.updated_at)].push(s));
  html += ['今天', '昨天', '更早']
    .filter(g => buckets[g].length)
    .map(g => `<div class="side-group-title">${g}</div>${buckets[g].map(_sessionItemHtml).join('')}`)
    .join('');
  return html;
}

let _workspaceEditId = null;
let _workspaceRowMenuEl = null;

function closeWorkspaceRowMenu() {
  if (_workspaceRowMenuEl && _workspaceRowMenuEl.parentNode) {
    _workspaceRowMenuEl.parentNode.removeChild(_workspaceRowMenuEl);
  }
  _workspaceRowMenuEl = null;
}

function openWorkspaceRowMenu(anchor, workspaceId) {
  closeWorkspaceRowMenu();
  if (!anchor || !workspaceId) return;
  const menu = document.createElement('div');
  menu.className = 'workspace-row-menu';
  menu.setAttribute('role', 'menu');
  menu.innerHTML = `
    <button type="button" class="workspace-row-item" data-ws-row-action="rename">
      <span class="workspace-row-icon">${workspaceIconSvg('pencil', 15)}</span>重命名
    </button>
    <button type="button" class="workspace-row-item" data-ws-row-action="reveal">
      <span class="workspace-row-icon">${workspaceIconSvg('folderOpen', 15)}</span>在 Finder 中显示
    </button>
    <div class="workspace-row-divider"></div>
    <button type="button" class="workspace-row-item danger" data-ws-row-action="delete">
      <span class="workspace-row-icon">${workspaceIconSvg('trash', 15)}</span>删除工作区
    </button>`;
  document.body.appendChild(menu);
  const r = anchor.getBoundingClientRect();
  const width = 190;
  menu.style.left = Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8)) + 'px';
  menu.style.top = Math.min(r.bottom + 4, window.innerHeight - menu.offsetHeight - 8) + 'px';
  _workspaceRowMenuEl = menu;
  menu.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-ws-row-action]');
    if (!btn) return;
    const action = btn.dataset.wsRowAction;
    closeWorkspaceRowMenu();
    if (action === 'rename') openWorkspaceCreateModal(workspaceId);
    else if (action === 'reveal') revealWorkspace(workspaceId);
    else if (action === 'delete') deleteWorkspace(workspaceId);
  });
}

async function revealWorkspace(workspaceId) {
  try {
    await API.post(`/api/workspaces/${encodeURIComponent(workspaceId)}/reveal`, {});
    if (typeof showToast === 'function') showToast('已在 Finder 中打开工作区', 'success');
  } catch (e) {
    if (typeof showToast === 'function') showToast('打开工作区失败：' + (e.message || e), 'error');
  }
}

function _workspaceGroupHtml(w, sessions) {
  // 显式 false 必须优先于「当前工作区」：否则点收起时 currentWorkspaceId 还是它，
  // 每帧都被强制展开，表现为工作区永远合不上。
  const hasState = Object.prototype.hasOwnProperty.call(state.expandedWorkspaces, w.id);
  const expanded = hasState ? !!state.expandedWorkspaces[w.id] : w.id === state.currentWorkspaceId;
  const count = sessions.length;
  const isDraft = expanded && state.draftWorkspaceId === w.id && !state.currentSessionId;
  const draftHtml = isDraft
    ? `<div class="ws-draft-row"><span class="ws-draft-mark">${workspaceIconSvg('circle', 12)}</span><span class="title">新会话</span></div>`
    : '';
  const body = draftHtml + (count
    ? _sessionGroupHtml(_filteredSessions(sessions), { inWorkspace: true })
    : (isDraft ? '' : '<div class="ws-empty">还没有对话，点右侧 + 新建</div>'));
  return `<div class="ws-group" data-workspace-group="${escapeAttr(w.id)}">
    <div class="ws-group-head${w.id === state.currentWorkspaceId ? ' active' : ''}${expanded ? '' : ' collapsed'}"
         data-workspace-toggle="${escapeAttr(w.id)}" tabindex="0" role="button" aria-expanded="${expanded ? 'true' : 'false'}">
      <span class="ws-caret" aria-hidden="true">${workspaceIconSvg('chevron', 12)}</span>
      <span class="ws-folder" aria-hidden="true">${workspaceIconSvg('folder', 15)}</span>
      <span class="ws-name" title="${escapeAttr(w.name || '未命名工作区')}">${escapeHtml(w.name || '未命名工作区')}</span>
      <span class="ws-count">${count}</span>
      <button class="ws-head-btn ws-more" type="button" data-workspace-menu="${escapeAttr(w.id)}" title="工作区操作" aria-label="工作区操作">${workspaceIconSvg('more', 16)}</button>
      <button class="ws-head-btn ws-add" type="button" data-new-workspace-session="${escapeAttr(w.id)}" title="在此工作区新建会话" aria-label="在此工作区新建会话">${workspaceIconSvg('plus', 15)}</button>
    </div>
    ${expanded ? `<div class="ws-sessions">${body}</div>` : ''}
  </div>`;
}

function _bindSidebarItems(list) {
  if (!list) return;
  list.querySelectorAll('.session-item').forEach(el => {
    el.addEventListener('click', (e) => {
      const actionEl = e.target.closest ? e.target.closest('[data-action]') : null;
      if (actionEl && actionEl.dataset.action === 'pin-session') {
        e.stopPropagation();
        toggleSessionPin(actionEl.dataset.id);
        return;
      }
      if (actionEl && actionEl.dataset.action === 'delete-session') {
        e.stopPropagation();
        deleteSession(actionEl.dataset.id);
        return;
      }
      if (actionEl && actionEl.dataset.action === 'archive-session') {
        e.stopPropagation();
        toggleSessionArchive(actionEl.dataset.id);
        return;
      }
      switchSession(el.dataset.id);
    });
  });
  list.querySelectorAll('[data-workspace-toggle]').forEach(el => {
    const toggle = () => {
      const id = el.dataset.workspaceToggle;
      const hasState = Object.prototype.hasOwnProperty.call(state.expandedWorkspaces, id);
      const isOpen = hasState ? !!state.expandedWorkspaces[id] : id === state.currentWorkspaceId;
      state.currentWorkspaceId = id;
      state.expandedWorkspaces[id] = !isOpen;
      renderSessions();
    };
    el.addEventListener('click', (e) => {
      if (e.target.closest('[data-workspace-menu]') || e.target.closest('[data-new-workspace-session]')) return;
      toggle();
    });
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); }
    });
  });
  list.querySelectorAll('[data-new-workspace-session]').forEach(el => {
    el.addEventListener('click', (e) => {
      e.stopPropagation();
      createSession(el.dataset.newWorkspaceSession);
    });
  });
  list.querySelectorAll('[data-workspace-menu]').forEach(el => {
    el.addEventListener('click', (e) => {
      e.stopPropagation();
      openWorkspaceRowMenu(el, el.dataset.workspaceMenu);
    });
  });
  list.querySelectorAll('[data-side-singles-more]').forEach(el => {
    el.addEventListener('click', () => {
      state.singlesExpanded = !state.singlesExpanded;
      renderSessions();
    });
  });
  list.querySelectorAll('[data-side-section-toggle]').forEach(el => {
    el.addEventListener('click', () => {
      const key = el.dataset.sideSectionToggle;
      state.collapsedSidebarSections[key] = !state.collapsedSidebarSections[key];
      try {
        localStorage.setItem('omni_sidebar_sections', JSON.stringify(state.collapsedSidebarSections));
      } catch (e) { /* ignore */ }
      renderSessions();
    });
  });
  if (state.sessionSort === 'manual') {
    let dragId = '';
    list.querySelectorAll('.session-item').forEach(el => {
      el.addEventListener('dragstart', (e) => {
        dragId = el.dataset.id || '';
        if (e.dataTransfer) {
          e.dataTransfer.effectAllowed = 'move';
          e.dataTransfer.setData('text/plain', dragId);
        }
      });
      el.addEventListener('dragover', (e) => {
        if (dragId) e.preventDefault();
      });
      el.addEventListener('drop', (e) => {
        if (!dragId) return;
        const target = e.target.closest('.session-item');
        if (!target || target.dataset.id === dragId) return;
        const scope = target.closest('.ws-sessions') || el.closest('.ws-sessions') || list;
        const dragEl = scope.querySelector(`.session-item[data-id="${CSS.escape(dragId)}"]`);
        if (!dragEl || dragEl === target) return;
        e.preventDefault();
        scope.insertBefore(dragEl, target);
        _saveManualOrder(scope);
      });
    });
  }
}

async function _saveManualOrder(scope) {
  const ids = [...scope.querySelectorAll('.session-item')].map(el => el.dataset.id).filter(Boolean);
  if (!ids.length) return;
  ids.forEach((id, idx) => {
    const s = (state.sessions || []).find(x => x.id === id);
    if (s) s.sort_order = idx;
  });
  try {
    await API.put('/api/sessions/order', { ids });
  } catch (e) {
    if (typeof showToast === 'function') showToast('排序保存失败：' + (e.message || e), 'error');
  }
}

// 顶部标题栏：根据当前 session 显示其标题（取自 session 列表，与侧边栏标题同源）
function updateChatTitle() {
  const el = $('#chat-title');
  if (!el) return;
  const s = (state.sessions || []).find(x => x.id === state.currentSessionId);
  el.textContent = (s && s.title) ? s.title : '新对话';
}

// 首轮问答的标题由后端异步归纳：done 事件之后才起线程调模型，1~3 秒。
// 紧接 done 的那次 loadSessions 基本必然拿到旧的「首句截断」标题 —— 不补这一下，
// 用户要刷新页面才看得见归纳后的主题。轮询到标题变化即停，最多 4 次（约 5 秒）。
function _scheduleTitleRefresh(sessionId, attempt = 0) {
  setTimeout(async () => {
    if (!sessionId) return;
    const before = (state.sessions.find(s => s.id === sessionId) || {}).title;
    await loadSessions();
    const after = (state.sessions.find(s => s.id === sessionId) || {}).title;
    if (before !== after || attempt >= 3) return;
    _scheduleTitleRefresh(sessionId, attempt + 1);
  }, 1200);
}

// ===== 会话条目 =====
function _sessionGroupOf(updatedAt) {
  if (!updatedAt) return '更早';
  const d = new Date(String(updatedAt).replace(' ', 'T'));
  if (isNaN(d.getTime())) return '更早';
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const startOfYesterday = new Date(startOfToday.getTime() - 86400000);
  if (d >= startOfToday) return '今天';
  if (d >= startOfYesterday) return '昨天';
  return '更早';
}

function _sessionPinButton(s) {
  const pinned = !!s.pinned;
  const label = pinned ? '取消置顶' : '置顶';
  return `<button class="btn-pin${pinned ? ' pinned' : ''}" data-action="pin-session"
      data-id="${s.id}" title="${label}" aria-label="${label}">
      <svg width="13" height="13" viewBox="0 0 24 24"
           fill="${pinned ? 'currentColor' : 'none'}" stroke="currentColor"
           stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M9 4h6l1 6 3 3H5l3-3V4z"/><path d="M12 13v7"/>
      </svg>
    </button>`;
}

function _sessionItemHtml(s) {
  const isCurrent = s.id === state.currentSessionId;
  const taskInfo = state.taskStatuses[s.id];
  const isRunning = !isCurrent && taskInfo && taskInfo.status === 'running';
  const isWaiting = !isCurrent && taskInfo && taskInfo.status === 'waiting_human';
  const isCompleted = !isCurrent && taskInfo && taskInfo.status === 'completed'
    && !state.acknowledgedTasks.has(s.id);
  const showBadge = !isCurrent && (state.completedBgSessions.has(s.id) || isCompleted);
  let badgeHtml = '';
  if (isRunning) badgeHtml += '<span class="badge-running" title="任务执行中"><span class="spinner-dot"></span></span>';
  else if (isWaiting) badgeHtml += '<span class="badge-waiting" title="等待人工操作">👤</span>';
  else if (showBadge) badgeHtml += '<span class="badge-done" title="任务已完成">✓</span>';
  return `
    <div class="session-item${isCurrent ? ' active' : ''}${s.pinned ? ' pinned' : ''}${s.archived ? ' archived' : ''}"
         data-id="${s.id}" draggable="${state.sessionSort === 'manual' ? 'true' : 'false'}">
      <span class="title">${escapeHtml(s.title || '新对话')}</span>
      ${_sessionPinButton(s)}
      ${badgeHtml}
      <button class="btn-archive${s.archived ? ' archived' : ''}" data-action="archive-session" data-id="${s.id}"
              title="${s.archived ? '取消归档' : '归档'}" aria-label="${s.archived ? '取消归档' : '归档'}">▣</button>
      <button class="btn-delete" data-action="delete-session" data-id="${s.id}">&times;</button>
    </div>
    `;
}

function _singleSessions() {
  if (!Array.isArray(state.sessions)) return [];
  return _filteredSessions(state.sessions.filter(s => !_isProjectSession(s)));
}

function renderSessions() {
  const list = $('#session-list');
  if (!list) return;
  _updateSidebarModeTitle();
  _syncFilterMenuActive();
  if (state.sidebarMode === 'tree') {
    const singles = _singleSessions();
    const projects = (state.workspaces || []).filter(w => (w.kind || 'project') !== 'single');
    const searching = !!(state.sessionFilter || '').trim();
    const singleLimit = 5;
    const shownSingles = (searching || state.singlesExpanded) ? singles : singles.slice(0, singleLimit);
    const moreHtml = !searching && singles.length > singleLimit
      ? `<button type="button" class="side-section-more" data-side-singles-more="1">${
          state.singlesExpanded ? '收起单对话' : `查看全部 ${singles.length} 个单对话`}</button>`
      : '';
    const singleBody = singles.length
      ? _sessionGroupHtml(shownSingles) + moreHtml
      : '<div class="session-empty">还没有单对话</div>';
    const workspaceBody = projects.length
      ? projects.map(w => _workspaceGroupHtml(w, _workspaceSessions(w.id))).join('')
      : '<div class="session-empty">还没有工作区，点右上角新建</div>';
    // 单对话在上、工作区在下；两段共用 #session-list 这一个滚动容器。
    list.innerHTML = sidebarSectionHtml('singles', '单对话', singleBody, singles.length)
      + sidebarSectionHtml('workspaces', '工作区', workspaceBody, projects.length);
    _bindSidebarItems(list);
    return;
  }
  const items = _singleSessions();
  if (!items.length) {
    list.innerHTML = `<div class="session-empty">${state.sessionFilter ? '没有匹配的对话' : '还没有单会话，点「新建对话」开始'}</div>`;
    return;
  }
  list.innerHTML = _sessionGroupHtml(items);
  _bindSidebarItems(list);
}

// ===== 搜索跳转 =====
function jumpToWorkspace(id) {
  if (!id) return;
  setSidebarMode('tree');
  state.currentWorkspaceId = id;
  state.expandedWorkspaces[id] = true;
  renderSessions();
  _sidebarFilterClose();
}

async function jumpToSession(id) {
  if (!id) return;
  const s = (state.sessions || []).find(x => x.id === id);
  if (s && _isProjectSession(s)) {
    state.sidebarMode = 'tree';
    state.currentWorkspaceId = s.workspace_id;
    state.expandedWorkspaces[s.workspace_id] = true;
    try { localStorage.setItem('omni_sidebar_mode', 'tree'); } catch (e) { /* ignore */ }
  }
  // 单对话在「对话与工作区」里属于上半段，不要因为点它就把工作区整段切走。
  await switchSession(id);
}

// ===== 新建工作区（自定义弹窗，不用浏览器 prompt） =====
function openWorkspaceCreateModal(workspaceId = null) {
  const modal = $('#modal-workspace-create');
  const input = $('#workspace-name-input');
  const err = $('#workspace-create-error');
  if (!modal || !input) return;
  _workspaceEditId = (typeof workspaceId === 'string' && workspaceId) ? workspaceId : null;
  const w = _workspaceEditId ? _workspaceById(_workspaceEditId) : null;
  const title = modal.querySelector('.modal-header h3');
  const submit = $('#btn-workspace-create-submit');
  if (title) title.textContent = _workspaceEditId ? '重命名工作区' : '新建工作区';
  if (submit) submit.textContent = _workspaceEditId ? '保存' : '创建';
  modal.classList.remove('hidden');
  if (err) { err.textContent = ''; err.classList.add('hidden'); }
  input.value = (_workspaceEditId && w) ? (w.name || '') : '';
  setTimeout(() => { input.focus(); input.select(); }, 60);
}

function closeWorkspaceCreateModal() {
  const modal = $('#modal-workspace-create');
  if (modal) modal.classList.add('hidden');
  _workspaceEditId = null;
}

async function submitWorkspaceCreate() {
  const input = $('#workspace-name-input');
  const err = $('#workspace-create-error');
  const btn = $('#btn-workspace-create-submit');
  const name = (input && input.value ? input.value : '').trim();
  if (!name) {
    if (err) { err.textContent = '请输入工作区名称'; err.classList.remove('hidden'); }
    return;
  }
  const editingId = _workspaceEditId;
  if (btn) btn.disabled = true;
  try {
    if (editingId) {
      const w = await API.patch(`/api/workspaces/${encodeURIComponent(editingId)}`, { name });
      const cur = _workspaceById(editingId);
      if (cur) Object.assign(cur, w); else state.workspaces.push(w);
      closeWorkspaceCreateModal();
      renderSessions();
      if (typeof showToast === 'function') showToast('工作区已重命名', 'success');
      return;
    }
    const w = await API.post('/api/workspaces', { name });
    state.workspaces = (state.workspaces || []).concat([w]);
    state.sidebarMode = 'tree';
    state.currentWorkspaceId = w.id;
    state.expandedWorkspaces[w.id] = true;
    try { localStorage.setItem('omni_sidebar_mode', 'tree'); } catch (e) { /* ignore */ }
    closeWorkspaceCreateModal();
    renderSessions();
    if (typeof showToast === 'function') showToast('工作区已创建', 'success');
  } catch (e) {
    if (err) { err.textContent = '保存失败：' + (e.message || e); err.classList.remove('hidden'); }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function deleteWorkspace(id) {
  const w = _workspaceById(id);
  if (!w) return;
  const n = typeof w.session_count === 'number' ? w.session_count : _workspaceSessions(id).length;
  const force = n > 0 && window.confirm(
    `工作区「${w.name || '未命名工作区'}」下还有 ${n} 个对话。
` +
    '继续会同时删除这些对话及其消息。工作区文件也会被清理，确定吗？');
  if (n > 0 && !force) return;
  if (n === 0 && !window.confirm(`删除工作区「${w.name || '未命名工作区'}」及其文件？`)) return;
  try {
    const res = await fetch(`/api/workspaces/${encodeURIComponent(id)}?force=${n > 0 ? 'true' : 'false'}`,
                            { method: 'DELETE' });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try { detail = (await res.json()).detail || detail; } catch (e) { /* ignore */ }
      throw new Error(detail);
    }
    state.workspaces = (state.workspaces || []).filter(x => x.id !== id);
    delete state.expandedWorkspaces[id];
    if (state.currentWorkspaceId === id) {
      const next = state.workspaces[0];
      state.currentWorkspaceId = next ? next.id : null;
      if (next) state.expandedWorkspaces[next.id] = true;
      const first = next ? _workspaceSessions(next.id)[0] : null;
      if (first) await switchSession(first.id);
      else createSession(next ? next.id : null);
    }
    await loadSessions();
    await loadWorkspaces();
    if (typeof showToast === 'function') showToast('工作区已删除', 'success');
  } catch (e) {
    if (typeof showToast === 'function') showToast('删除工作区失败：' + (e.message || e), 'error');
  }
}

async function toggleSessionArchive(sessionId) {
  const s = state.sessions.find(x => x.id === sessionId);
  if (!s) return;
  const next = !s.archived;
  s.archived = next;
  renderSessions();
  try {
    await API.put(`/api/sessions/${sessionId}/archive`, { archived: next });
    showToast(next ? '已归档' : '已取消归档', 'success');
  } catch (e) {
    s.archived = !next;
    renderSessions();
    showToast('归档失败: ' + e.message, 'error');
  }
}

async function toggleSessionPin(sessionId) {
  const s = state.sessions.find(x => x.id === sessionId);
  if (!s) return;
  const next = !s.pinned;
  // 先乐观更新，点击立刻生效；失败再回滚。
  s.pinned = next;
  renderSessions();
  try {
    await API.put(`/api/sessions/${sessionId}/pin`, { pinned: next });
    showToast(next ? '已置顶' : '已取消置顶', 'success');
  } catch (e) {
    s.pinned = !next;
    renderSessions();
    showToast('置顶失败: ' + e.message, 'error');
  }
}

// ===== 任务状态轮询 =====
let _taskPollingTimer = null;
let _taskPollTick = 5000;
let _memPollTick = 0;   // 记忆状态跟着任务轮询走，每 3 次（约 15 秒）查一次

async function pollTaskStatus() {
  try {
    const statuses = await API.get('/api/sessions/task-status/all');
    const oldStatuses = state.taskStatuses;
    state.taskStatuses = statuses || {};
    state.taskStatusesLoaded = true;

    let needsRender = false;
    let hasRunning = false;
    for (const [sid, info] of Object.entries(state.taskStatuses)) {
      const oldInfo = oldStatuses[sid];
      if (info.status === 'running' || info.status === 'waiting_approval') {
        hasRunning = true;
        // 重新运行后允许再次通知完成（清除旧的已读标记与气泡）
        if (state.acknowledgedTasks.has(sid)) { state.acknowledgedTasks.delete(sid); _saveAcknowledged(); }
        state.completedBgSessions.delete(sid);
        // 运行中的任务：状态从无到有时需要刷新（让其他 session 出现转圈）
        if (!oldInfo) needsRender = true;
        // 刷新页面后 taskStatuses 可能比 switchSession 晚到：如果当前会话
        // 正在跑、本地没有 SSE、也没有历史流容器，就补一次订阅，别停在
        // 只有用户消息的状态。切会话进行中不抢，switchSession 自己会处理。
        if (sid === state.currentSessionId && !state.isStreaming
            && !state.subscribingSessionId && !_switchLock) {
          console.log('[TASK_RESUME] 当前会话有运行中/待审批任务，重新订阅', sid);
          subscribeToTask(sid);
        }
        continue;
      }
      if (info.status === 'waiting_human') {
        if (!oldInfo || oldInfo.status !== 'waiting_human') needsRender = true;
        continue;
      }
      // 任务完成
      if (info.status === 'completed') {
        if (state.acknowledgedTasks.has(sid)) {
          // 已读过的（含刷新前已查看过的），不再弹气泡
          state.completedBgSessions.delete(sid);
        } else if (sid === state.currentSessionId) {
          // 正在查看该 session，用户已经看到结果，直接标记为已读，不留气泡
          state.acknowledgedTasks.add(sid);
          _saveAcknowledged();
          state.completedBgSessions.delete(sid);
        } else {
          // 其他 session 完成：弹出完成气泡（直到用户点进去查看）
          state.completedBgSessions.add(sid);
        }
        // 仅在状态发生变化时刷新（首次出现 completed 也算变化）
        if (!oldInfo || oldInfo.status !== 'completed') needsRender = true;
        // 服务端已经结束，但本地 SSE 还在跑：给它 1.5s 收尾；没收到 done 就重同步
        if (state.isStreaming && state.streamingSessionId === sid) {
          scheduleCompletedResync(sid);
        } else if (sid === state.currentSessionId && !state.subscribingSessionId
                   && !_switchLock) {
          // 刷新后没有本地 SSE：服务端已完成但页面可能还停在最后一条用户消息。
          // 只有最后一条还是用户时才补拉，避免正常完成后的无意义重绘。
          const _sc = state.sessionContainers[sid];
          const _last = _sc && _sc.element.lastElementChild;
          if (_last && _last.classList.contains('message') && _last.classList.contains('user')) {
            scheduleCompletedResync(sid, true);
          }
        }
      } else if (info.status === 'failed') {
        // 失败同样可能是 SSE 丢了 error/done；从历史同步，至少能看到中断说明
        if (state.isStreaming && state.streamingSessionId === sid) {
          scheduleCompletedResync(sid);
        } else if (sid === state.currentSessionId && !state.subscribingSessionId
                   && !_switchLock) {
          scheduleCompletedResync(sid, true);
        }
      }
    }
    // 清理已不存在的任务
    for (const sid of Object.keys(oldStatuses)) {
      if (!(sid in state.taskStatuses)) {
        needsRender = true;
      }
      if (state.isStreaming && state.streamingSessionId === sid) {
        scheduleCompletedResync(sid);
      }
    }

    // SSE 已 EOF 但任务在后台完成：没有本地流状态也要强制拉一次历史
    for (const sid of Array.from(state.pendingFinalSync || [])) {
      const info = state.taskStatuses[sid];
      if (info && info.status !== 'running') {
        scheduleCompletedResync(sid, true);
      }
    }
    if (needsRender) {
      renderSessions();
    }
    // 任务状态可能刚变（running → completed）：浮标的转圈要跟着停。
    // 只在 needsRender 里刷新不够 —— 完成那一刻 needsRender 恰好可能为 false，
    // 圈会一直转到下次状态变化为止。
    refreshScrollFab();
    // 有任务运行时提高轮询频率，让完成气泡更及时
    _taskPollTick = hasRunning ? 2000 : 5000;

    // 记忆的「有没有新候选 / 上次自动记忆结果」跟着这个轮询走：
    // 另起一个 setInterval 会多一份定时器，这里每 3 次查一次就够。
    _memPollTick += 1;
    if (_memPollTick % 3 === 1 && typeof memPollStatus === 'function') memPollStatus();
  } catch (e) {
    // 忽略轮询错误
  }
  _taskPollingTimer = setTimeout(pollTaskStatus, _taskPollTick);
}

// ===== 完成兜底：SSE 断开/丢 done 时，从服务端重新拉一次最终会话 =====
// 轮询已经知道任务 completed，但前端可能因为连接断了、队列/页面卡顿没收到 done，
// 于是一直停在「正在处理…」。这里以服务端历史为准重绘当前容器并结束本地流状态。
const _resyncTimers = {};

function scheduleCompletedResync(sessionId, force) {
  if (_resyncTimers[sessionId]) return;
  _resyncTimers[sessionId] = setTimeout(() => {
    delete _resyncTimers[sessionId];
    resyncCompletedSession(sessionId, !!force);
  }, 1500);
}

async function resyncCompletedSession(sessionId, force) {
  // 新任务已经开始、或本地流已经正常结束，就不要插手；
  // force 用于「SSE 已经 EOF 但任务在后台完成」的兜底（此时 isStreaming 已 false）
  if (!force && (!state.isStreaming || state.streamingSessionId !== sessionId)) return;
  if (state.taskStatuses[sessionId] && state.taskStatuses[sessionId].status === 'running') return;
  const sc = state.sessionContainers[sessionId];
  if (!sc) return;

  try {
    const [s, filesData] = await Promise.all([
      API.get(`/api/sessions/${sessionId}`),
      API.get(`/api/files/uploads?session_id=${sessionId}`),
    ]);
    if (!force && (!state.isStreaming || state.streamingSessionId !== sessionId)) return;

    // 先停掉可能半死的 SSE，避免它稍后又把旧 token 写进已重绘的 DOM
    if (abortController) {
      try { abortController.abort(); } catch (e) {}
      abortController = null;
    }

    state.uploadFiles = {};
    (filesData.files || []).forEach(f => {
      if (f && f.filename && f.path) {
        state.uploadFiles[f.filename] = { path: f.path, type: f.type || '' };
      }
    });

    const el = sc.element;
    el.innerHTML = '';
    _sessionFiles = new Map();
    (s.messages || []).forEach(m => renderHistoryMessage(m, el));
    sc.stream = null;

    state.isStreaming = false;
    state.streamingSessionId = null;
    if (typeof previewDockSetStreaming === 'function') previewDockSetStreaming(false);
    $('#btn-send').classList.remove('streaming');
    $('#btn-send').title = '发送';
    botAvatarFloatSettle('done');
    if (state.currentSessionId === sessionId) {
      ctxUsageRefresh();
      tokenUsageSync();
      scrollToBottom();
    }
    if (state.pendingFinalSync) state.pendingFinalSync.delete(sessionId);
    await loadSessions();
    console.info('[RESYNC] 已按服务端历史同步完成任务', sessionId);
  } catch (e) {
    console.error('[RESYNC] 同步完成任务失败:', e);
  }
}

function startTaskPolling() {
  if (_taskPollingTimer) clearTimeout(_taskPollingTimer);
  pollTaskStatus();
}

let _searchTimer = null;

async function searchSessions(query) {
  if (!query.trim()) {
    await loadSessions();
    return;
  }
  try {
    state.sessions = await API.get(`/api/sessions/search?q=${encodeURIComponent(query.trim())}`);
    renderSessions();
  } catch (e) {
    console.error('搜索会话失败:', e);
  }
}

// 新建对话 = 进入空白草稿态，**这里不建会话**。
// 之前每点一次就 POST 一个「新对话」：连点三次侧栏就多三行空壳，它们从来没被说过
// 一句话，只是把真正的历史往下挤；用户点错了还得自己删。现在只有真的发出第一句
// 话时才落库（见 sendMessage），标题在那时由这句话顶着、随后被后端归纳成短标题。
function createSession(workspaceId = null) {
  // 当前会话可能正在跑：同 switchSession，标成后台运行 —— 否则前端会以为它已结束
  if (state.isStreaming && state.currentSessionId === state.streamingSessionId) {
    state.backgroundStreamSessionId = state.currentSessionId;
  }
  // 默认新建单会话；只有工作区行的「＋」才带 workspaceId（项目会话）。
  state.draftWorkspaceId = workspaceId || null;
  if (workspaceId) {
    state.sidebarMode = 'tree';
    state.currentWorkspaceId = workspaceId;
    state.expandedWorkspaces[workspaceId] = true;
    try { localStorage.setItem('omni_sidebar_mode', 'tree'); } catch (e) { /* ignore */ }
  } else {
    state.currentWorkspaceId = null;
  }
  _sidebarFilterClose();
  state.currentSessionId = null;
  refreshChatModelBadge();
  // 草稿态没有任何统计：两个入口立刻收起，不能留着上个会话的数字
  ctxUsageRefresh();
  tokenUsageSync();
  _saveCurrentSessionId();   // 存空串：刷新后回到草稿态，不会假装打开某个会话
  renderSessions();          // 侧栏此刻没有任何一项是「当前」（草稿不属于任何会话）
  updateChatTitle();
  clearAttachedFiles();
  refreshTrustState();
  // 草稿的家就是 '__default__' 容器：先清回欢迎页，再把它显示出来。
  // clearMessages 取的是 getActiveContainer()，上面 currentSessionId 已置空，
  // 所以清的是草稿容器 —— 上一个会话的消息原样留着，切回去还在。
  clearMessages();
  showSessionContainer(null);
}

// 草稿容器的第一句话发出去时，把容器改挂到真实会话 id 上，而不是再新建一个。
// 不这么做的话草稿容器会被隐藏、里面那颗欢迎页头像照样挂着 —— 每个头像实例占一个
// WebGL 上下文，「新建对话 + 发一句」重复几次就会把毛绒材质挤成平面。
function _adoptDraftContainer(sessionId) {
  if (!sessionId || state.sessionContainers[sessionId]) return;
  const draft = state.sessionContainers['__default__'];
  if (!draft) return;
  // 只在草稿还没被用过时接管（正常此时只有欢迎页）
  if (draft.element.querySelector('.message')) return;
  draft.element.dataset.sessionId = sessionId;
  state.sessionContainers[sessionId] = draft;
  delete state.sessionContainers['__default__'];
}

// 侧栏标题的临时值：只取第一行并压掉多余空白。
// 直接把整段问题塞进去，多行输入会让列表项自己撑成两行高。
function _titleFromMessage(message) {
  const first = String(message || '').trim().split('\n')[0].replace(/\s+/g, ' ').trim();
  const t = first || '新对话';
  return t.length > 30 ? t.slice(0, 30) : t;
}

let _deleteLock = false;

async function deleteSession(id) {
  // 删除锁：防止并发删除导致状态混乱
  if (_deleteLock) {
    console.log('[deleteSession] 删除操作进行中，忽略重复请求');
    return;
  }
  _deleteLock = true;

  try {
    // 防御：会话 id 为空/缺失时，无法构造有效删除请求（DELETE /api/sessions/ 会命中根路由返回 405）。
    // 此时直接本地清理即可（此类脏会话在后端已不存在）。
    if (!id) {
      console.warn('[deleteSession] 会话 id 为空，跳过服务端请求，仅本地移除');
      if (state.currentSessionId === id) {
        state.currentSessionId = null;
        refreshChatModelBadge();
        _saveCurrentSessionId();
        clearMessages();
        updateChatTitle();
        botAvatarFloatSync();
      }
      try { removeSessionContainer(id); } catch (e) { /* ignore */ }
      await loadSessions();
      showToast('会话已删除', 'success');
      return;
    }

    const confirmed = await showConfirmDialog('删除对话', '确定要删除这个对话吗？此操作不可撤销。', '删除');
    if (!confirmed) return;

    // 带超时的删除请求
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const res = await fetch(`/api/sessions/${id}`, { method: 'DELETE', signal: controller.signal });
      clearTimeout(timer);
      if (!res.ok) {
        const err = await res.json();
        throw new Error(err.detail || res.statusText);
      }
    } catch (e) {
      clearTimeout(timer);
      if (e.name === 'AbortError') {
        showToast('删除超时，请稍后重试', 'error');
        return;
      }
      throw e;
    }

    if (state.currentSessionId === id) {
      state.currentSessionId = null;
      refreshChatModelBadge();
      _saveCurrentSessionId();
      clearMessages();
      updateChatTitle();
      // 删掉的正是当前会话：回到了欢迎页，头像不能还挂在「待命」上
      botAvatarFloatSync();
    }
    // 清理该 session 的任务状态，避免残留徽标
    delete state.taskStatuses[id];
    state.completedBgSessions.delete(id);
    state.acknowledgedTasks.delete(id);
    _saveAcknowledged();
    // 安全移除容器（忽略不存在的容器）
    try {
      removeSessionContainer(id);
    } catch (e) {
      console.warn('移除 session 容器失败:', e);
    }
    await loadSessions();
    showToast('会话已删除', 'success');
  } catch (e) {
    console.error('删除会话失败:', e);
    showToast('删除失败: ' + e.message, 'error');
  } finally {
    _deleteLock = false;
  }
}

async function switchSession(id) {
  // 切会话就停朗读：speechSynthesis 是全局单例，不听见串到别的会话
  ttsStop();
  // 取消上一次未完成的切换请求（必须在锁检查之前，确保旧请求被中止）
  if (_switchAbortController) {
    _switchAbortController.abort();
    _switchAbortController = null;
    // 旧请求已取消，强制释放锁，防止死锁（旧请求 finally 中因序列号不匹配不会释放锁）
    _switchLock = false;
  }

  // 切换锁：防止并发切换导致 DOM 状态混乱。
  // 不能直接 return：首屏恢复会话的 rAF 与用户/测试的首次点击可能撞在一起，
  // 直接丢弃后一次会让目标会话停在欢迎页、文件清单也建不起来。
  // 等前一次收尾后再继续（正常 <100ms）。
  if (_switchLock) {
    for (let i = 0; i < 100 && _switchLock; i++) {
      await new Promise(r => setTimeout(r, 20));
    }
    if (_switchLock) {
      console.log('[switchSession] 切换仍在锁定中，放弃本次');
      return;
    }
  }
  _switchLock = true;

  // 分配序列号，用于丢弃过期结果
  const mySeqId = ++_switchSeqId;
  _switchAbortController = new AbortController();
  const switchSignal = _switchAbortController.signal;

  try {
    console.log(`[switchSession] #${mySeqId} 切换到 session: ${id}`);

    // 如果当前正在流式输出的 session 被切走，标记为后台运行
    if (state.isStreaming && state.currentSessionId === state.streamingSessionId) {
      console.log(`[switchSession] #${mySeqId} session ${state.currentSessionId} 转入后台运行`);
      state.backgroundStreamSessionId = state.currentSessionId;
    }
    // 清除目标 session 的完成气泡和已查看标记
    if (state.completedBgSessions.has(id)) {
      state.completedBgSessions.delete(id);
    }
    // 标记该 session 的任务为已查看（无论是否已完成）
    const _taskInfoPre = state.taskStatuses[id];
    if (_taskInfoPre && _taskInfoPre.status !== 'running') {
      state.acknowledgedTasks.add(id);
      _saveAcknowledged();
    }
    state.currentSessionId = id;
    state.draftWorkspaceId = null;
    state.currentWorkspaceId = _workspaceOfSession(id) || state.currentWorkspaceId;
    const _swSession = state.sessions.find(x => x.id === id);
    if (_swSession && _isProjectSession(_swSession)) {
      state.expandedWorkspaces[_swSession.workspace_id] = true;
    }
    refreshChatModelBadge();
    // 状态栏用量跟着会话走（切到新会话要立刻换成它的数字）
    ctxUsageRefresh();
    tokenUsageSync();
    _saveCurrentSessionId();
    renderSessions();
    updateChatTitle();
  if (typeof updatePresetChip === 'function') updatePresetChip();
    clearAttachedFiles();
    refreshTrustState();
    if (typeof previewDockOnSessionChanged === 'function') previewDockOnSessionChanged();
    // 每个会话可能用了不同模型，切过去要跟着换标识
    refreshChatModelBadge();

    // 刷新后 taskStatuses 还没加载时，switchSession 会误以为没有运行中任务，
    // 只渲染历史里的用户消息。先补一次状态，保证「运行中」能走到重连分支。
    if (!state.taskStatusesLoaded) {
      try {
        state.taskStatuses = await API.get('/api/sessions/task-status/all') || {};
        state.taskStatusesLoaded = true;
      } catch (e) {
        console.warn('[switchSession] 任务状态加载失败，继续按历史渲染', e);
      }
    }

    // 显示目标 session 的容器（保留已有内容，不销毁 DOM）
    showSessionContainer(id);

    // 如果目标 session 正在运行流式任务，容器中已有实时内容，直接返回
    if (id === state.streamingSessionId && state.isStreaming) {
      console.log(`[switchSession] #${mySeqId} session ${id} 正在流式运行，保留容器内容`);
      return;
    }

    // 如果容器已有内容（非欢迎页），说明已加载过，不重复加载
    const sc = state.sessionContainers[id];
    const hasContent = sc && sc.element.querySelector('.message');
    console.log(`[switchSession] #${mySeqId} hasContent=${hasContent}, containerExists=${!!sc}`);
    if (hasContent) {
      return;
    }

    // 该 session 有运行中后台任务时，不能直接 return：历史里可能有前几轮消息，
    // 刷新后必须先把历史渲染出来，再订阅。订阅会跳过已经存在的当前用户消息。
    const taskInfo = state.taskStatuses[id];
    const resumeRunningTask = !!(taskInfo && taskInfo.status === 'running');

    // 从服务器加载历史消息（使用 switchSignal 确保切换时取消请求）
    const fetchWithTimeout = async (url, timeout = 8000) => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeout);
      // 监听 switchSignal，当用户切换时取消请求
      const onSwitchAbort = () => controller.abort();
      switchSignal.addEventListener('abort', onSwitchAbort, { once: true });
      try {
        const res = await fetch(url, { signal: controller.signal });
        clearTimeout(timer);
        if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
        return res.json();
      } catch (e) {
        clearTimeout(timer);
        throw e;
      } finally {
        switchSignal.removeEventListener('abort', onSwitchAbort);
      }
    };

    try {
      // 检查是否已被新切换取消
      if (switchSignal.aborted) {
        console.log(`[switchSession] #${mySeqId} 已被取消（切换前）`);
        return;
      }

      console.log(`[switchSession] #${mySeqId} 从服务器加载 session ${id} 的消息`);
      const [s, filesData] = await Promise.all([
        fetchWithTimeout(`/api/sessions/${id}`),
        fetchWithTimeout(`/api/files/uploads?session_id=${id}`),
      ]);

      // 检查是否已被新切换取消，或序列号已过期
      if (switchSignal.aborted || mySeqId !== _switchSeqId) {
        console.log(`[switchSession] #${mySeqId} 结果已过期，丢弃 (current=#${_switchSeqId})`);
        return;
      }

      // 历史消息里的图片只存了文件名，这里用刚拿到的文件清单补出路径，
      // 必须在 renderHistoryMessage 之前 —— 晚一步图片就已经渲染成空白了。
      // 复用同一个 filesData，不额外发请求。
      state.uploadFiles = {};
      (filesData.files || []).forEach(f => {
        if (f && f.filename && f.path) {
          state.uploadFiles[f.filename] = { path: f.path, type: f.type || '' };
        }
      });

      if (s.messages && s.messages.length > 0) {
        const containerEl = sc.element;
        // 清除欢迎页
        const welcome = containerEl.querySelector('.welcome-message');
        if (welcome) welcome.remove();
        // 切换会话时重置会话文件映射，避免残留其他 session 的产出文件路径
        _sessionFiles = new Map();
        s.messages.forEach(m => renderHistoryMessage(m, containerEl));
        console.log(`[switchSession] #${mySeqId} 已渲染 ${s.messages.length} 条历史消息`);
      }
      // 注意：不要把 filesData.files 里的「会话全部上传文件」补挂到最后一条用户消息。
      // 上传目录跨轮累积、从不清空；挂到最后一条会让下一句无关追问也带着第一次传的文档
      // （用户 2026-11-29 实测：传过 md 后问「你是被什么拦截了吗」，气泡上还挂着那个 md）。
      // 每条消息的附件已在 renderHistoryMessage → appendMessage 里按各自的 uploaded_files
      // 正确渲染，这里再补一次既重复又会错挂。filesData 只用来填 state.uploadFiles 补图片路径。

      // 历史渲染完再订阅：页面刷新后既保留前几轮上下文，又能继续看正在生成的回答。
      if (resumeRunningTask && state.currentSessionId === id
          && !state.isStreaming && !state.subscribingSessionId) {
        console.log(`[switchSession] #${mySeqId} session ${id} has running task, subscribing after history`);
        state.acknowledgedTasks.add(id);
        subscribeToTask(id);
      }
    } catch (e) {
      if (e.name === 'AbortError') {
        console.log(`[switchSession] #${mySeqId} 请求超时或被取消`);
        return;
      }
      console.error('加载会话消息失败:', e);
      showToast('加载会话失败: ' + e.message, 'error');
    }
  } finally {
    // 只有当前序列号匹配时才释放锁
    if (mySeqId === _switchSeqId) {
      _switchLock = false;
      console.log(`[switchSession] #${mySeqId} 锁已释放`);
    }
  }
}

