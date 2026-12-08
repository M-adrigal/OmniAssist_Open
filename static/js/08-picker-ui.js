/* 08-picker-ui.js
 * 通用 UI：文件选择器、命令建议、抽屉、模态框、信任模式 UI
 *
 * 由 static/app.js 拆分而来（原第 2780-3014 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
let pickerAllFiles = [];
let pickerSelected = {};

async function openFilePicker() {
  const pickerSearch = $('#picker-search');
  if (pickerSearch) pickerSearch.value = '';
  pickerSelected = {};
  openModal('modal-file-picker');
  await loadPickerFiles('');
}

async function loadPickerFiles(search) {
  const list = $('#picker-list');
  list.innerHTML = '<div class="loading-text" style="padding:40px;text-align:center;">加载中...</div>';

  try {
    const data = await API.get(`/api/files/all-uploads?search=${encodeURIComponent(search)}`);
    pickerAllFiles = data.files || [];
    renderPickerFiles();
  } catch (e) {
    list.innerHTML = `<div class="loading-text" style="padding:40px;text-align:center;color:var(--danger);">加载失败: ${escapeHtml(e.message)}</div>`;
  }
}

function renderPickerFiles() {
  const list = $('#picker-list');
  const iconMap = {
    text: 'T', pdf: 'P', docx: 'W', xlsx: 'E', pptx: 'S', csv: 'C',
  };

  if (pickerAllFiles.length === 0) {
    list.innerHTML = '<div class="loading-text" style="padding:40px;text-align:center;">暂无上传文件</div>';
  } else {
    list.innerHTML = pickerAllFiles.map(f => {
      const sizeStr = f.size < 1024 ? `${f.size}B` : f.size < 1024 * 1024 ? `${(f.size / 1024).toFixed(1)}KB` : `${(f.size / (1024 * 1024)).toFixed(1)}MB`;
      const icon = iconMap[f.type] || 'F';
      const iconCls = iconMap[f.type] ? f.type : 'text';
      const checked = pickerSelected[f.path] ? ' checked' : '';
      return `
        <div class="picker-item" data-path="${escapeAttr(f.path)}">
          <input type="checkbox"${checked} data-path="${escapeAttr(f.path)}">
          <span class="picker-file-icon ${iconCls}">${icon}</span>
          <div class="picker-file-info">
            <div class="picker-file-name">${escapeHtml(f.filename)}</div>
            <div class="picker-file-meta">${sizeStr} · ${escapeHtml(f.session_id || '')} · ${escapeHtml(f.upload_time || '')}</div>
          </div>
        </div>`;
    }).join('');
  }

  updatePickerCount();
  bindPickerEvents();
}

function bindPickerEvents() {
  $$('#picker-list .picker-item input[type="checkbox"]').forEach(cb => {
    cb.removeEventListener('change', handlePickerCheck);
    cb.addEventListener('change', handlePickerCheck);
  });
}

function handlePickerCheck(e) {
  const path = e.target.dataset.path;
  if (e.target.checked) {
    pickerSelected[path] = true;
  } else {
    delete pickerSelected[path];
  }
  updatePickerCount();
}

function updatePickerCount() {
  const count = Object.keys(pickerSelected).length;
  $('#picker-count').textContent = `已选 ${count} 个文件`;
}

async function confirmPickerSelection() {
  const paths = Object.keys(pickerSelected);
  if (paths.length === 0) {
    showToast('请先选择文件', 'info');
    return;
  }

  if (!state.currentSessionId) {
    try {
      const s = await API.post('/api/sessions', { title: '文件对话', workspace_id: state.draftWorkspaceId || null });
      if (s.workspace_id) state.currentWorkspaceId = s.workspace_id;
      state.currentSessionId = s.id;
      state.draftWorkspaceId = null;
      if (s.workspace_id) state.currentWorkspaceId = s.workspace_id;
      refreshChatModelBadge();
      await loadSessions();
      if (typeof loadWorkspaces === 'function') await loadWorkspaces();
    } catch (e) {
      showToast('创建会话失败: ' + e.message, 'error');
      return;
    }
  }

  try {
    const data = await API.post('/api/files/reference-files', {
      paths: paths,
      session_id: state.currentSessionId,
    });

    if (data.errors && data.errors.length > 0) {
      data.errors.forEach(e => showToast(e, 'warning'));
    }
    if (data.referenced && data.referenced.length > 0) {
      state.attachedFiles = state.attachedFiles.concat(data.referenced);
      showToast(`已引用 ${data.referenced.length} 个文件`, 'success');
    }
    renderFileChips();
    closeModal('modal-file-picker');
  } catch (e) {
    showToast('引用失败: ' + e.message, 'error');
  }
}

// ===== 命令自动完成 =====
function handleCommandInput(value) {
  if (value.startsWith('/')) {
    state.commandMode = true;
    state.commandFilter = value;
    state.selectedCommandIdx = 0;
    showCommandSuggestions();
  } else {
    state.commandMode = false;
    hideCommandSuggestions();
  }
}

function showCommandSuggestions() {
  const container = $('#command-suggestions');
  const filter = state.commandFilter.toLowerCase();
  const filtered = COMMANDS.filter(c => c.command.toLowerCase().includes(filter));

  if (filtered.length === 0) {
    container.classList.add('hidden');
    return;
  }

  container.innerHTML = filtered.map((c, i) => `
    <div class="command-item${i === state.selectedCommandIdx ? ' selected' : ''}" data-idx="${i}">
      <span class="cmd-name">${escapeHtml(c.command)}</span>
      <span class="cmd-desc">${escapeHtml(c.description)}</span>
      <span class="cmd-category">${escapeHtml(c.category)}</span>
    </div>
  `).join('');

  container.classList.remove('hidden');

  container.querySelectorAll('.command-item').forEach(el => {
    el.addEventListener('click', () => {
      const cmd = filtered[parseInt(el.dataset.idx)];
      selectCommand(cmd);
    });
  });
}

function hideCommandSuggestions() {
  $('#command-suggestions').classList.add('hidden');
  state.selectedCommandIdx = -1;
}

function selectCommand(cmd) {
  $('#chat-input').value = cmd.command + ' ';
  hideCommandSuggestions();
  $('#chat-input').focus();
}

function navigateCommand(direction) {
  if (!state.commandMode) return;
  const container = $('#command-suggestions');
  const items = container.querySelectorAll('.command-item');
  if (items.length === 0) return;

  state.selectedCommandIdx += direction;
  if (state.selectedCommandIdx < 0) state.selectedCommandIdx = items.length - 1;
  if (state.selectedCommandIdx >= items.length) state.selectedCommandIdx = 0;

  items.forEach((el, i) => {
    el.classList.toggle('selected', i === state.selectedCommandIdx);
  });

  const selected = items[state.selectedCommandIdx];
  if (selected) {
    selected.scrollIntoView({ block: 'nearest' });
  }
}

// ===== 设置抽屉 =====
function toggleDrawer() {
  const drawer = $('#settings-drawer');
  drawer.classList.toggle('hidden');
}

// ===== 模态框 =====
function openModal(id) {
  // 模型面板挂在工具栏上、层级只比弹窗低一档：弹窗盖下来时它还开着，
  // 就会在遮罩上露出一块（用户以为是弹窗排版坏了）。打开任何弹窗前先收掉。
  if (typeof closeModelMenu === 'function') closeModelMenu();
  $(`#${id}`).classList.remove('hidden');
}

function closeModal(id) {
  $(`#${id}`).classList.add('hidden');
}

function closeAllModals() {
  $$('.modal').forEach(m => m.classList.add('hidden'));
}

// ===== 会话权限模式（请求批准 / 完全访问权限）=====
// 定义在顶层作用域：switchSession / sendMessage 等顶层函数需要调用。
const PERM_MODE_LABELS = {
  read: '仅可查看',
  workspace: '工作区内修改',
  full: '完全权限',
};

function updateTrustUI(mode) {
  const btnPerm = $('#btn-perm');
  if (!btnPerm) return;
  const m = PERM_MODE_LABELS[mode] ? mode : 'workspace';
  btnPerm.dataset.mode = m;
  // 三档都是「已选中」；颜色不再区分危险级别
  btnPerm.classList.add('active');
  btnPerm.dataset.permMode = m;
  const permLabel = $('#perm-label');
  if (permLabel) permLabel.textContent = PERM_MODE_LABELS[m];
  btnPerm.title = m === 'full'
    ? '访问范围：完全权限（管理员，敏感操作直接执行）'
    : m === 'workspace'
      ? '访问范围：工作区内修改（敏感操作仍需确认）'
      : '访问范围：仅可查看（不写文件、不执行命令）';
}

// ===== 上拉选择菜单（联网搜索 / 访问范围）=====
// 工具栏在页面底部，菜单必须往上弹；两个 chip 共用同一份定位/关闭逻辑，
// 避免各写一套「点到外面不关、切另一个不关」。
let _chipMenuState = null;
let _chipMenuDocBound = false;

function _chipMenuBindDismiss() {
  if (_chipMenuDocBound) return;
  _chipMenuDocBound = true;
  document.addEventListener('click', (e) => {
    if (!_chipMenuState) return;
    if (e.target.closest('#chip-menu') || e.target.closest('#btn-web-search')
        || e.target.closest('#btn-perm')) return;
    closeChipMenus();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeChipMenus();
  });
}

function closeChipMenus() {
  if (!_chipMenuState) return;
  const { menu, trigger } = _chipMenuState;
  if (menu) menu.classList.add('hidden');
  if (trigger) {
    trigger.classList.remove('chip-menu-open');
    trigger.setAttribute('aria-expanded', 'false');
  }
  _chipMenuState = null;
}

function isChipMenuOpenFor(trigger) {
  return !!(_chipMenuState && _chipMenuState.trigger === trigger);
}

function openChipMenu(trigger, items, onPick) {
  if (!trigger) return;
  _chipMenuBindDismiss();
  closeChipMenus();

  const host = trigger.closest('.chat-input-toolbar') || trigger.parentElement;
  let menu = $('#chip-menu');
  if (!menu) {
    menu = document.createElement('div');
    menu.id = 'chip-menu';
    menu.className = 'chip-menu hidden';
    menu.setAttribute('role', 'menu');
  }
  if (host && menu.parentElement !== host) host.appendChild(menu);

  menu.innerHTML = (items || []).map(it => {
    const active = !!it.active;
    return `<button type="button" class="chip-menu-item${active ? ' active' : ''}"`
      + ` data-value="${escapeAttr(it.value)}" role="menuitemradio" aria-checked="${active}"`
      + `${it.disabled ? ' disabled' : ''}>`
      + (it.icon ? `<span class="chip-menu-icon">${it.icon}</span>` : '')
      + '<span class="chip-menu-text">'
      + `<b>${escapeHtml(it.label || '')}</b>`
      + `${it.desc ? `<small>${escapeHtml(it.desc)}</small>` : ''}`
      + '</span>'
      + `<span class="chip-menu-check" aria-hidden="true">${active ? '✓' : ''}</span>`
      + '</button>';
  }).join('');
  menu.onclick = (e) => {
    const btn = e.target.closest('.chip-menu-item');
    if (!btn || btn.disabled) return;
    const value = btn.dataset.value;
    closeChipMenus();
    if (typeof onPick === 'function') onPick(value);
  };

  menu.classList.remove('hidden');
  // 菜单宽度由 CSS 定；展开后按触发器左缘对齐，右边越界时向左夹
  if (host) {
    const hostRect = host.getBoundingClientRect();
    const trigRect = trigger.getBoundingClientRect();
    const maxLeft = Math.max(8, host.clientWidth - menu.offsetWidth - 8);
    const left = Math.min(Math.max(8, trigRect.left - hostRect.left), maxLeft);
    menu.style.left = left + 'px';
  }
  trigger.classList.add('chip-menu-open');
  trigger.setAttribute('aria-expanded', 'true');
  _chipMenuState = { menu, trigger };
}

// 拉取当前会话的权限模式并刷新 UI（切换/新建会话时调用）
async function refreshTrustState() {
  const sid = state.currentSessionId;
  if (!sid) {
    // 草稿态没有会话可查，就显示「新会话默认权限」，而不是写死请求批准
    const fallback = typeof getDefaultPermissionMode === 'function'
      ? getDefaultPermissionMode() : 'workspace';
    updateTrustUI(fallback);
    return;
  }
  try {
    const data = await API.get(`/api/chat/${sid}/trust`);
    updateTrustUI(data && data.mode);
  } catch (e) {
    updateTrustUI('request');
  }
}

// ===== 模型配置 =====
