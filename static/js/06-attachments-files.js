/* 06-attachments-files.js
 * 附件与云文件：上传附件 chips、云文件列表/筛选/渲染
 *
 * 由 static/app.js 拆分而来（原第 2300-2577 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
const UPLOAD_FILE_ICONS = {
  text: 'T', pdf: 'P', docx: 'W', xlsx: 'E', pptx: 'S', csv: 'C',
};

function getFileChipIcon(fileType) {
  const cls = UPLOAD_FILE_ICONS[fileType] ? fileType : 'text';
  return `<span class="chip-icon ${cls}">${UPLOAD_FILE_ICONS[fileType] || 'F'}</span>`;
}

// chip 行占的是文本框预留的空白。出现/消失时要重算文本框高度：
// 输入事件写过 inline height，只改 CSS min-height 不会生效，输入卡照样长高，
// 欢迎页的 logo 与形象就会跟着跳。
function syncComposerForChips() {
  const wrap = $('#chat-input-container');
  const chips = $('#file-chips');
  if (!wrap || !chips) return;
  wrap.classList.toggle('has-chips', !chips.classList.contains('hidden'));
  const input = $('#chat-input');
  if (!input) return;
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 200) + 'px';
}

// 输入框内部：图片/文件/技能共用一行；智能体单独放在工具栏「请求批准」后面。
// 两处都带 × 关闭，且都从这里统一渲染，避免模板各写一份导致样式漂移。
function renderFileChips() {
  const container = $('#file-chips');
  const agentBox = $('#agent-chips');
  if (!container) return;
  const files = state.attachedFiles || [];
  const skills = state.selectedSkills || [];
  const agents = state.selectedAgents || [];

  // 智能体 chip 在工具栏里，不占输入框的 chip 槽位
  if (agentBox) {
    agentBox.innerHTML = agents.map((name, i) => `
      <div class="pick-chip agent-chip" title="本轮优先委派给智能体：${escapeAttr(name)}">
        <span class="chip-badge ${badgeColor(name)}">${escapeHtml(badgeInitial(name))}</span>
        <span class="chip-name">${escapeHtml(name)}</span>
        <button class="chip-remove" data-chip-kind="agent" data-idx="${i}" title="关闭智能体">&times;</button>
      </div>`).join('');
    agentBox.classList.toggle('hidden', agents.length === 0);
  }

  if (!files.length && !skills.length) {
    container.classList.add('hidden');
    container.innerHTML = '';
    syncComposerForChips();
  } else {
    container.classList.remove('hidden');
    let html = '';
    files.forEach((f, i) => {
      html += `
        <div class="file-chip" title="${escapeAttr(f.summary || f.filename)}">
          ${f.type === 'image'
            ? `<img class="chip-thumb" src="/api/files/download?path=${encodeURIComponent(f.path)}&inline=true" alt="">`
            : getFileChipIcon(f.type)}
          <span class="chip-name">${escapeHtml(f.filename)}</span>
          <button class="chip-remove" data-chip-kind="file" data-idx="${i}" title="移除文件">&times;</button>
        </div>`;
    });
    skills.forEach((name, i) => {
      html += `
        <div class="pick-chip skill-chip" title="本轮显式使用技能：${escapeAttr(name)}">
          <svg class="pick-chip-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2l2.4 4.9 5.4.8-3.9 3.8.9 5.4-4.8-2.5-4.8 2.5.9-5.4L4.2 7.7l5.4-.8z"/></svg>
          <span class="chip-name">${escapeHtml(name)}</span>
          <button class="chip-remove" data-chip-kind="skill" data-idx="${i}" title="移除技能">&times;</button>
        </div>`;
    });
    container.innerHTML = html;
    syncComposerForChips();
  }

  const removeButtons = [...container.querySelectorAll('.chip-remove'),
                         ...(agentBox ? agentBox.querySelectorAll('.chip-remove') : [])];
  removeButtons.forEach(btn => {
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const idx = parseInt(btn.dataset.idx);
      const kind = btn.dataset.chipKind;
      if (kind === 'skill') {
        const name = state.selectedSkills[idx];
        state.selectedSkills.splice(idx, 1);
        if (name) {
          const row = document.querySelector(`#skill-panel-list .skill-row[data-kind="skill"][data-name="${CSS.escape(name)}"]`);
          if (row) row.classList.remove('selected');
        }
      } else if (kind === 'agent') {
        const name = state.selectedAgents[idx];
        state.selectedAgents.splice(idx, 1);
        // 同步二级面板里的勾选态（面板可能正开着）
        if (name) {
          const row = document.querySelector(`#skill-panel-list .skill-row[data-kind="agent"][data-name="${CSS.escape(name)}"]`);
          if (row) row.classList.remove('selected');
        }
      } else {
        const file = state.attachedFiles[idx];
        if (!file) return;
        try {
          await API.del(`/api/files/upload?session_id=${state.currentSessionId}&filename=${encodeURIComponent(file.filename)}`);
        } catch (_) {}
        state.attachedFiles.splice(idx, 1);
      }
      renderFileChips();
    });
  });
}

async function loadAttachedFiles() {
  if (!state.currentSessionId) {
    state.attachedFiles = [];
    renderFileChips();
    return;
  }
  try {
    const data = await API.get(`/api/files/uploads?session_id=${state.currentSessionId}`);
    state.attachedFiles = data.files || [];
  } catch (_) {
    state.attachedFiles = [];
  }
  renderFileChips();
}

async function uploadFiles(fileList) {
  // 草稿态先传文件：文件要落在某个会话的上传目录里，所以这里必须先建会话。
  // 标题给个中性的「文件对话」，等用户真的发了第一句话，后端会归纳成主题。
  if (!state.currentSessionId) {
    try {
      const s = await API.post('/api/sessions', { title: '文件对话', workspace_id: state.draftWorkspaceId || null });
      if (s.workspace_id) state.currentWorkspaceId = s.workspace_id;
      _adoptDraftContainer(s.id);
      state.currentSessionId = s.id;
      if (typeof applyDefaultPermissionForSession === 'function') {
        await applyDefaultPermissionForSession(s.id);
      }
      refreshChatModelBadge();
      _saveCurrentSessionId();
      await loadSessions();
      if (typeof loadWorkspaces === 'function') await loadWorkspaces();
      updateChatTitle();
    } catch (e) {
      showToast('创建会话失败: ' + e.message, 'error');
      return;
    }
  }

  const formData = new FormData();
  for (const file of fileList) {
    formData.append('files', file);
  }

  try {
    const res = await fetch(`/api/files/upload?session_id=${state.currentSessionId}`, {
      method: 'POST',
      body: formData,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || '上传失败');

    if (data.errors && data.errors.length > 0) {
      data.errors.forEach(e => showToast(e, 'warning'));
    }
    if (data.uploaded && data.uploaded.length > 0) {
      state.attachedFiles = state.attachedFiles.concat(data.uploaded);
      showToast(`已上传 ${data.uploaded.length} 个文件`, 'success');
    }
    renderFileChips();
  } catch (e) {
    showToast('上传失败: ' + e.message, 'error');
  }
}

function clearAttachedFiles() {
  state.attachedFiles = [];
  renderFileChips();
}

// ===== 我的文件库：按工作区/会话分组的抽屉式列表 =====
let _cloudFiles = [];           // 当前用户文件库全量缓存（含临时文件）
let _sessionFiles = new Map();  // 当前会话已产出文件：文件名 -> 相对路径（用于把聊天文本中的文件名转成下载链接）
let _cloudGroups = [];          // 分组：一个工作区（或旧版会话）一组
let _cloudGroupKey = 'all';     // 当前选中的分组：all / junk / ws:<key>
let _cloudSelected = new Set(); // 勾选的文件 path

function _rebuildCloudFileSkeleton() {
  const modal = $('#modal-cloud-files');
  if (!modal) return;
  const body = modal.querySelector('.modal-body');
  if (!body) return;
  // 预览回退路径会把 body.innerHTML 整个覆盖，回来时按需重建
  if ($('#cloud-tree') && $('#cloud-table-body')) return;
  body.innerHTML = `
    <div class="cloud-layout">
      <aside class="cloud-tree" id="cloud-tree" aria-label="文件分组"></aside>
      <div class="cloud-main">
        <div class="cloud-toolbar">
          <input type="text" id="cloud-search" class="cloud-search-input" placeholder="搜索文件名...">
          <select id="cloud-type-filter" class="cloud-filter-select" title="按文档类型筛选">
            <option value="">全部类型</option>
          </select>
          <select id="cloud-source-filter" class="cloud-filter-select" title="按来源方式筛选">
            <option value="">全部来源</option>
            <option value="generated">平台生成</option>
            <option value="junk">临时文件</option>
          </select>
        </div>
        <div class="cloud-bulk hidden" id="cloud-bulk">
          <span id="cloud-bulk-count">已选 0 项</span>
          <button type="button" class="btn-sm danger" id="cloud-bulk-delete">删除所选</button>
          <button type="button" class="btn-sm" id="cloud-bulk-clear">取消</button>
        </div>
        <div class="cloud-table-wrap">
          <table class="cloud-table">
            <thead>
              <tr>
                <th class="cloud-check-col"><input type="checkbox" id="cloud-check-all" title="全选当前列表"></th>
                <th>文件名</th>
                <th>分组</th>
                <th>类型</th>
                <th>大小</th>
                <th>时间</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody id="cloud-table-body"><tr><td colspan="7" class="loading-text">加载中...</td></tr></tbody>
          </table>
        </div>
      </div>
    </div>`;
}

async function loadCloudFiles() {
  _rebuildCloudFileSkeleton();
  const titleEl = $('#modal-cloud-files .modal-header h3');
  if (titleEl) titleEl.textContent = '我的文件库';

  const searchEl = $('#cloud-search');
  const search = searchEl ? searchEl.value.trim() : '';
  const tbody = $('#cloud-table-body');
  if (!tbody) return;
  tbody.innerHTML = '<tr><td colspan="7" class="loading-text">加载中...</td></tr>';

  try {
    const params = new URLSearchParams({ include_junk: '1' });
    if (search) params.set('search', search);
    const data = await API.get(`/api/files/library?${params.toString()}`);
    _cloudFiles = data.files || [];
    _cloudSelected.clear();
    _buildCloudGroups();
    renderCloudTree();
    _populateCloudTypeFilter();
    _applyCloudFilters();
  } catch (e) {
    const tb = $('#cloud-table-body');
    if (tb) tb.innerHTML = `<tr><td colspan="7" class="loading-text" style="color:var(--danger)">加载失败: ${escapeHtml(e.message)}</td></tr>`;
  }
}

function _cloudGroupOf(f) {
  const wid = f.workspace_id || f.session_id || '';
  const owner = f.owner || '';
  return (owner ? owner + '::' : '') + (wid || '__none__');
}

function _buildCloudGroups() {
  const map = new Map();
  for (const f of _cloudFiles) {
    const key = _cloudGroupOf(f);
    let g = map.get(key);
    if (!g) {
      g = { key, files: [] };
      map.set(key, g);
    }
    g.files.push(f);
  }
  const isAdmin = !!(state.currentUser && state.currentUser.user_type === 'admin');
  _cloudGroups = [...map.values()].map(g => {
    const first = g.files[0] || {};
    const junk = g.files.filter(f => f.junk).length;
    const _rawId = String(first.workspace_id || '');
    const label = first.workspace_name || first.session_title
      || (_rawId ? '未命名 · ' + _rawId.slice(0, 8) : '未分组');
    const ownerPrefix = (isAdmin && first.owner_name) ? first.owner_name + ' · ' : '';
    return {
      key: g.key,
      hasNormal: g.files.some(f => !f.junk),
      junk,
      label: ownerPrefix + label,
      sub: [g.files.length + ' 个文件', junk ? junk + ' 个临时' : ''].filter(Boolean).join(' · '),
    };
  }).sort((a, b) => a.label.localeCompare(b.label, 'zh'));
}

function _cloudTreeItem(key, label, sub, danger) {
  const active = key === _cloudGroupKey;
  return `<button type="button" class="cloud-tree-item${active ? ' active' : ''}${danger ? ' is-junk' : ''}"
      data-cloud-group="${escapeAttr(key)}" title="${escapeAttr(label)}">
    <span class="cloud-tree-label">${escapeHtml(label)}</span>
    <span class="cloud-tree-sub">${escapeHtml(sub)}</span>
  </button>`;
}

function renderCloudTree() {
  const box = $('#cloud-tree');
  if (!box) return;
  const normal = _cloudFiles.filter(f => !f.junk).length;
  const junk = _cloudFiles.filter(f => f.junk).length;
  const items = [_cloudTreeItem('all', '全部文件', normal + ' 个', false)];
  for (const g of _cloudGroups) {
    if (!g.hasNormal) continue;
    items.push(_cloudTreeItem('ws:' + g.key, g.label, g.sub, false));
  }
  items.push(_cloudTreeItem('junk', '临时文件', junk + ' 个', true));
  box.innerHTML = items.join('');
  box.querySelectorAll('.cloud-tree-item').forEach(btn => {
    btn.addEventListener('click', () => {
      _cloudGroupKey = btn.dataset.cloudGroup || 'all';
      _cloudSelected.clear();
      renderCloudTree();
      _applyCloudFilters();
    });
  });
}

function _cloudGroupFiles() {
  if (_cloudGroupKey === 'junk') return _cloudFiles.filter(f => f.junk);
  if (_cloudGroupKey && _cloudGroupKey.startsWith('ws:')) {
    const key = _cloudGroupKey.slice(3);
    return _cloudFiles.filter(f => _cloudGroupOf(f) === key);
  }
  return _cloudFiles.filter(f => !f.junk);
}

function _populateCloudTypeFilter() {
  const sel = $('#cloud-type-filter');
  if (!sel) return;
  const prev = sel.value;
  const cats = [...new Set(_cloudFiles.filter(f => !f.junk).map(f => f.category).filter(Boolean))].sort();
  sel.innerHTML = '<option value="">全部类型</option>' +
    cats.map(c => `<option value="${escapeAttr(c)}">${escapeHtml(c)}</option>`).join('');
  sel.value = cats.includes(prev) ? prev : '';
}

function _applyCloudFilters() {
  const typeSel = $('#cloud-type-filter');
  const srcSel = $('#cloud-source-filter');
  const typeFilter = typeSel ? typeSel.value : '';
  const srcFilter = srcSel ? srcSel.value : '';
  let files = _cloudGroupFiles();
  if (typeFilter) files = files.filter(f => f.category === typeFilter);
  if (srcFilter === 'generated') files = files.filter(f => !f.junk);
  if (srcFilter === 'junk') files = files.filter(f => f.junk);
  renderCloudFiles(files);
}

/* 表格行内操作图标：等宽图标按钮省宽度，语义靠 title 兜底 */
const ICON = {
  eye: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="2.6"/></svg>',
  download: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5"/><path d="M12 15V3"/></svg>',
  pen: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>',
  trash: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/></svg>',
};

function _cloudGroupLabelOf(f) {
  const isAdmin = !!(state.currentUser && state.currentUser.user_type === 'admin');
  const name = f.workspace_name || f.session_title || f.workspace_id || '';
  return (isAdmin && f.owner_name ? f.owner_name + ' · ' : '') + (name || '—');
}

function _cloudFormatSize(size) {
  if (size < 1024) return `${size}B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)}KB`;
  return `${(size / (1024 * 1024)).toFixed(1)}MB`;
}

function renderCloudFiles(files) {
  const tbody = $('#cloud-table-body');
  if (!tbody) return;
  _cloudVisibleFiles = files || [];
  if (!files || files.length === 0) {
    tbody.innerHTML = '<tr><td colspan="7" class="loading-text">这里还没有文件</td></tr>';
    _cloudSyncCheckAll();
    _cloudUpdateBulk();
    return;
  }

  const iconMap = {
    txt: 'T', md: 'M', csv: 'C', json: 'J', xml: 'X', html: 'H', css: 'C', js: 'JS',
    py: 'P', pdf: 'P', docx: 'W', xlsx: 'E', pptx: 'S', png: 'I', jpg: 'I', jpeg: 'I',
    gif: 'I', bmp: 'I', svg: 'I', webp: 'I', ico: 'I',
  };

  tbody.innerHTML = files.map((f, i) => {
    const ext = String(f.ext || '').toLowerCase();
    const iconCls = iconMap[ext] ? ext : 'text';
    const icon = iconMap[ext] || 'F';
    const dpath = escapeAttr(f.path);
    const dname = escapeAttr(f.name);
    const checked = _cloudSelected.has(f.path) ? ' checked' : '';
    return `
      <tr class="${f.junk ? 'cloud-row-junk' : ''}">
        <td class="cloud-check-col"><input type="checkbox" class="cloud-row-check" data-idx="${i}"${checked}></td>
        <td title="${dname}">
          <a class="cloud-file-link" href="/api/files/download?path=${dpath}" target="_blank" rel="noopener">
            <span class="picker-file-icon ${iconCls}">${icon}</span>${escapeHtml(f.name)}
          </a>
          ${f.junk ? '<span class="badge badge-junk">临时</span>' : ''}
        </td>
        <td class="cloud-group-cell" title="${escapeAttr(_cloudGroupLabelOf(f))}">${escapeHtml(_cloudGroupLabelOf(f))}</td>
        <td><span class="badge badge-type">${(ext || 'file').toUpperCase()}</span></td>
        <td>${_cloudFormatSize(f.size || 0)}</td>
        <td>${escapeHtml(f.mtime || '')}</td>
        <td class="cloud-ops">
          <button class="btn-preview" data-idx="${i}" title="预览">${ICON.eye}</button>
          <a class="btn-download" href="/api/files/download?path=${encodeURIComponent(f.path)}" target="_blank" rel="noopener" title="下载">${ICON.download}</a>
          <button class="btn-rename" data-idx="${i}" title="重命名">${ICON.pen}</button>
          <button class="btn-delete-cloud" data-idx="${i}" title="删除">${ICON.trash}</button>
        </td>
      </tr>`;
  }).join('');

  tbody.querySelectorAll('.cloud-row-check').forEach(cb => {
    cb.addEventListener('change', () => {
      const f = files[parseInt(cb.dataset.idx)];
      if (!f) return;
      if (cb.checked) _cloudSelected.add(f.path); else _cloudSelected.delete(f.path);
      _cloudUpdateBulk();
      _cloudSyncCheckAll();
    });
  });

  tbody.querySelectorAll('.btn-preview').forEach(btn => {
    btn.addEventListener('click', () => {
      const f = files[parseInt(btn.dataset.idx)];
      if (f) previewOutputFile(f.path, f.name, f.session_id, f.owner);
    });
  });

  tbody.querySelectorAll('.btn-rename').forEach(btn => {
    btn.addEventListener('click', async () => {
      const f = files[parseInt(btn.dataset.idx)];
      if (!f) return;
      const newName = prompt(`重命名文件「${f.name}」为：`, f.name);
      if (!newName || newName.trim() === f.name) return;
      try {
        await API.post('/api/files/rename', { path: f.path, new_name: newName.trim() });
        showToast('已重命名', 'success');
        loadCloudFiles();
      } catch (e) {
        showToast('重命名失败: ' + e.message, 'error');
      }
    });
  });

  tbody.querySelectorAll('.btn-delete-cloud').forEach(btn => {
    btn.addEventListener('click', async () => {
      const f = files[parseInt(btn.dataset.idx)];
      if (!f) return;
      const confirmed = await showConfirmDialog('删除文件', `确定要删除 "${f.name}" 吗？此操作不可撤销。`, '删除');
      if (!confirmed) return;
      try {
        await API.del(`/api/files?path=${encodeURIComponent(f.path)}`);
        showToast(`已删除 "${f.name}"`, 'success');
        loadCloudFiles();
      } catch (e) {
        showToast('删除失败: ' + e.message, 'error');
      }
    });
  });

  _cloudSyncCheckAll();
  _cloudUpdateBulk();
}

// 当前列表里可见的文件（全选用）
let _cloudVisibleFiles = [];

function _cloudSyncCheckAll() {
  const all = /** @type {HTMLInputElement} */ ($('#cloud-check-all'));
  if (!all) return;
  const visible = _cloudVisibleFiles || [];
  const checkedCount = visible.filter(f => _cloudSelected.has(f.path)).length;
  all.checked = visible.length > 0 && checkedCount === visible.length;
  all.indeterminate = checkedCount > 0 && checkedCount < visible.length;
}

function _cloudUpdateBulk() {
  const bar = $('#cloud-bulk');
  const countEl = $('#cloud-bulk-count');
  if (!bar || !countEl) return;
  const n = _cloudSelected.size;
  bar.classList.toggle('hidden', n === 0);
  countEl.textContent = `已选 ${n} 项`;
}

async function _cloudDeleteSelected() {
  const paths = [..._cloudSelected];
  if (!paths.length) return;
  const junkCount = _cloudFiles.filter(f => f.junk && _cloudSelected.has(f.path)).length;
  const tip = `确定删除选中的 ${paths.length} 个文件吗？` +
    (junkCount ? `（其中 ${junkCount} 个是临时文件）` : '') + '此操作不可撤销。';
  const confirmed = await showConfirmDialog('批量删除', tip, '删除');
  if (!confirmed) return;
  try {
    const res = await API.post('/api/files/delete-batch', { paths });
    const failed = (res && res.failed) || [];
    if (failed.length) {
      showToast(`已删除 ${(res.deleted || []).length} 个，${failed.length} 个失败：${failed[0].reason || ''}`, 'error');
    } else {
      showToast(`已删除 ${(res.deleted || []).length} 个文件`, 'success');
    }
    _cloudSelected.clear();
    loadCloudFiles();
  } catch (e) {
    showToast('批量删除失败: ' + e.message, 'error');
  }
}

// 事件委托：骨架可能被重建，按钮只绑一次（文件库相关控件）
document.addEventListener('change', (e) => {
  const t = /** @type {HTMLInputElement} */ (e.target);
  if (!t || t.id !== 'cloud-check-all') return;
  const visible = _cloudVisibleFiles || [];
  if (t.checked) visible.forEach(f => _cloudSelected.add(f.path));
  else visible.forEach(f => _cloudSelected.delete(f.path));
  document.querySelectorAll('#cloud-table-body .cloud-row-check').forEach(cb => { cb.checked = t.checked; });
  _cloudUpdateBulk();
});

document.addEventListener('click', (e) => {
  const t = e.target;
  if (!t) return;
  if (t.id === 'cloud-bulk-delete') { _cloudDeleteSelected(); return; }
  if (t.id === 'cloud-bulk-clear') {
    _cloudSelected.clear();
    document.querySelectorAll('#cloud-table-body .cloud-row-check').forEach(cb => { cb.checked = false; });
    _cloudSyncCheckAll();
    _cloudUpdateBulk();
  }
});

// ===== 技能列表 =====
