/* 12-theme-init.js
 * 主题与初始化：主题切换、DOMContentLoaded 入口（必须是最后一个加载）
 *
 * 由 static/app.js 拆分而来（原第 4254-4980 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
function setThemeIcon(mode) {
  const btn = $('#theme-toggle');
  if (btn) btn.dataset.mode = mode;
}

function initTheme() {
  const saved = localStorage.getItem('theme');
  if (saved === 'dark') {
    document.documentElement.classList.add('dark');
    setThemeIcon('dark');
    $('#theme-toggle').title = '当前：暗色模式（点击切换）';
  } else if (saved === 'light') {
    document.documentElement.classList.remove('dark');
    setThemeIcon('light');
    $('#theme-toggle').title = '当前：亮色模式（点击切换）';
  } else {
    applySystemTheme();
    $('#theme-toggle').title = '当前：自动模式（点击切换）';
  }
}

function applySystemTheme() {
  const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
  if (prefersDark) {
    document.documentElement.classList.add('dark');
  } else {
    document.documentElement.classList.remove('dark');
  }
  setThemeIcon('auto');
}

/** 设置页专用：直接切到 light/dark/auto，不循环。 */
function setThemeMode(mode) {
  const m = (mode === 'dark' || mode === 'light') ? mode : 'auto';
  if (m === 'auto') {
    localStorage.removeItem('theme');
    applySystemTheme();
  } else {
    localStorage.setItem('theme', m);
    document.documentElement.classList.toggle('dark', m === 'dark');
    setThemeIcon(m);
  }
  const btn = $('#theme-toggle');
  if (btn) btn.title = m === 'dark' ? '当前：暗色模式' : (m === 'light' ? '当前：亮色模式' : '当前：自动模式');
  if (typeof syncGeneralThemeButtons === 'function') syncGeneralThemeButtons();
}

function applySessionFontSize(px) {
  const n = Math.max(11, Math.min(20, parseInt(px, 10) || 14));
  document.documentElement.style.setProperty('--session-font-size', n + 'px');
  try { localStorage.setItem('sessionFontSize', String(n)); } catch (e) {}
}

function toggleTheme() {
  const saved = localStorage.getItem('theme');
  if (!saved || saved === 'auto') {
    localStorage.setItem('theme', 'dark');
    document.documentElement.classList.add('dark');
    setThemeIcon('dark');
    $('#theme-toggle').title = '当前：暗色模式（点击切换）';
  } else if (saved === 'dark') {
    localStorage.setItem('theme', 'light');
    document.documentElement.classList.remove('dark');
    setThemeIcon('light');
    $('#theme-toggle').title = '当前：亮色模式（点击切换）';
  } else {
    localStorage.removeItem('theme');
    applySystemTheme();
    $('#theme-toggle').title = '当前：自动模式（点击切换）';
  }
}

window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', (e) => {
  const saved = localStorage.getItem('theme');
  if (!saved || saved === 'auto') {
    if (e.matches) {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
    setThemeIcon('auto');
  }
});

// ===== 事件绑定 =====
document.addEventListener('DOMContentLoaded', () => {
  initTheme();

  /* 登录页那枚 logo 是飞到左上角才跳转的，这里给它一个落位的缩放，
     两个页面才接得上。标记用完即删：刷新页面不该再播一遍。
     标签页关掉 sessionStorage 就没了，正好只覆盖「刚登录完」这一种进入方式。 */
  try {
    if (sessionStorage.getItem('oa-brand-land')) {
      sessionStorage.removeItem('oa-brand-land');
      const bl = document.querySelector('.brand-logo');
      if (bl) {
        bl.classList.add('is-landing');
        // 动画只该播一次。让它自然播完再摘类，否则 fill:both 会一直挂着，
        // 之后任何一次「重新加类」都不会再有动画（同一个 animation 不重播）
        bl.addEventListener('animationend', () => bl.classList.remove('is-landing'), { once: true });
      }
    }
  } catch (e) { /* 隐私模式下 sessionStorage 会抛，静默跳过 */ }

  // 消息导航（右侧问题刻度条 + 回到底部浮标）。
  // 必须在这里初始化：它依赖 #chat-messages 与 state.sessionContainers 都已就位，
  // 早于 DOMContentLoaded 绑不上滚动容器。
  initMsgNav();
  // 消息「重新生成」：只挂在最后一条回答上，事件委托到 document，后补进来的按钮也生效
  document.addEventListener('click', (e) => {
    const btn = evTarget(e)?.closest('.msg-act[data-regenerate]');
    if (!btn) return;
    regenerateLastTurn();
  });

  // 消息「复制」：clipboard API 只在 https / localhost 可用，其余场景走 textarea 兜底
  document.addEventListener('click', (e) => {
    const btn = evTarget(e)?.closest('.msg-act[data-copy]');
    if (!btn) return;
    const area = btn.closest('.message') && btn.closest('.message').querySelector('.answer-area');
    if (!area) return;
    const text = (area.innerText || '').trim();
    if (!text) return;

    const done = () => {
      // 按钮里是图标而不是文字，所以用类切换：对勾替换复制图标，1.4s 后还原
      btn.classList.add('copied');
      btn.title = '已复制';
      setTimeout(() => { btn.classList.remove('copied'); btn.title = '复制'; }, 1400);
    };
    const fallback = () => {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.cssText = 'position:fixed;top:-9999px;opacity:0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        done();
      } catch (err) {
        showToast('复制失败，请手动选择文本', 'error');
      }
    };

    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else {
      fallback();
    }
  });
  // 刷新前已查看过的完成任务，恢复已读标记，避免完成气泡重复弹出
  _loadAcknowledged();

  // 文件库预览「返回文件列表」按钮（事件委托，兼容动态生成的按钮）
  document.addEventListener('click', (e) => {
    if (evTarget(e)?.closest('#preview-back-btn')) {
      e.preventDefault();
      returnToFileList();
    }
  });

  $('#theme-toggle').addEventListener('click', toggleTheme);

  // ===== 侧栏折叠 =====
  // 折叠＝给 #sidebar 一个等于自身宽度的负 margin，让它整块滑出视口。
  // 不用 display:none / width:0：前者没有过渡，后者会把里面的文字一路挤变形。
  const SIDEBAR_KEY = 'sidebarCollapsed';
  const appEl = $('#app');
  const sidebarEl = $('#sidebar');
  const collapseBtn = $('#btn-collapse-sidebar');
  const logoBtn = $('#btn-logo-sidebar');

  function setSidebarCollapsed(collapsed, persist) {
    appEl.classList.toggle('sidebar-collapsed', collapsed);
    // 侧栏只是移出视口，里面的按钮仍然能被 Tab 命中，必须同时移出焦点顺序。
    // 先手动 blur：对"内部还有焦点元素"的子树设 inert / aria-hidden 会被浏览器拒绝或报警告。
    if (collapsed) {
      if (document.activeElement && sidebarEl.contains(document.activeElement)) document.activeElement.blur();
      sidebarEl.setAttribute('inert', '');
      sidebarEl.setAttribute('aria-hidden', 'true');
    } else {
      sidebarEl.removeAttribute('inert');
      sidebarEl.removeAttribute('aria-hidden');
    }
    collapseBtn.setAttribute('aria-expanded', String(!collapsed));
    if (logoBtn) logoBtn.setAttribute('aria-expanded', String(!collapsed));
    if (typeof previewDockAfterSidebarChange === 'function') previewDockAfterSidebarChange();
    if (persist) {
      try { localStorage.setItem(SIDEBAR_KEY, collapsed ? '1' : '0'); } catch (e) { /* 隐私模式下写不了，忽略 */ }
    }
  }

  // 记住上次的状态：每次刷新都重新展开一遍会很烦
  let _sidebarCollapsed = false;
  try { _sidebarCollapsed = localStorage.getItem(SIDEBAR_KEY) === '1'; } catch (e) { /* ignore */ }
  // 首帧不许有过渡：否则恢复"已收起"时会先滑一遍再到位。等两帧后恢复动画；
  // 后台标签页里 rAF 会被节流甚至不触发，补一个 setTimeout 兜底，别让过渡永久失效。
  appEl.classList.add('no-sidebar-anim');
  setSidebarCollapsed(_sidebarCollapsed, false);
  requestAnimationFrame(() => requestAnimationFrame(() => appEl.classList.remove('no-sidebar-anim')));
  setTimeout(() => appEl.classList.remove('no-sidebar-anim'), 120);

  collapseBtn.addEventListener('click', (e) => {
    setSidebarCollapsed(true, true);
    // 只有键盘触发（Enter / Space，detail 为 0）才搬焦点：按钮马上要变成 inert，
    // 不搬的话焦点会掉回文档开头。鼠标点击不搬，否则会留一个像"选中态"的蓝圈。
    if (e.detail === 0) $('#btn-expand-sidebar').focus();
  });
  $('#btn-expand-sidebar').addEventListener('click', (e) => {
    setSidebarCollapsed(false, true);
    if (e.detail === 0) collapseBtn.focus();
  });
  // 收起态左上角的品牌 logo = 展开入口：点它显示左侧会话列表。
  if (logoBtn) {
    logoBtn.addEventListener('click', (e) => {
      if (!appEl.classList.contains('sidebar-collapsed')) return;
      setSidebarCollapsed(false, true);
      if (e.detail === 0) collapseBtn.focus();
    });
  }
  $('#btn-rail-new').addEventListener('click', createSession);

  if (localStorage.getItem('thinkingMode')) {
    state.thinkingMode = localStorage.getItem('thinkingMode') || 'low';
  }
  updateThinkingModeUI();

  try {
    const _savedSidebarMode = localStorage.getItem('omni_sidebar_mode');
    if (_savedSidebarMode === 'tree' || _savedSidebarMode === 'single') {
      state.sidebarMode = _savedSidebarMode;
    }
    const _savedSections = JSON.parse(localStorage.getItem('omni_sidebar_sections') || '{}');
    if (_savedSections && typeof _savedSections === 'object') {
      state.collapsedSidebarSections = _savedSections;
    }
  } catch (e) { /* ignore */ }
  loadSessions();
  loadWorkspaces();

  // 恢复上次活跃的会话（刷新后不再丢失当前会话）
  const _savedSid = _loadCurrentSessionId();
  if (_savedSid) {
    // 延迟一帧等待 loadSessions 渲染完成
    requestAnimationFrame(() => {
      const exists = state.sessions.some(s => s.id === _savedSid);
      if (exists) { switchSession(_savedSid); }
      else { localStorage.removeItem(_SID_KEY); }  // session 已被删除，清除残留
    });
  }

  $('#btn-new-session').addEventListener('click', () => createSession());
  const sidebarFilterBtn = $('#btn-sidebar-filter');
  if (sidebarFilterBtn) sidebarFilterBtn.addEventListener('click', _sidebarFilterToggle);
  const sidebarSearchBtn = $('#btn-sidebar-search');
  if (sidebarSearchBtn) sidebarSearchBtn.addEventListener('click', openSearchDialog);
  const newWorkspaceBtn = $('#btn-new-workspace');
  if (newWorkspaceBtn) newWorkspaceBtn.addEventListener('click', openWorkspaceCreateModal);
  const filterMenu = $('#sidebar-filter-menu');
  if (filterMenu) {
    filterMenu.addEventListener('click', (e) => {
      const mode = e.target.closest('[data-sidebar-mode]');
      if (mode) { setSidebarMode(mode.dataset.sidebarMode); return; }
      const sort = e.target.closest('[data-session-sort]');
      if (sort) {
        state.sessionSort = sort.dataset.sessionSort || 'recent';
        _syncFilterMenuActive();
        renderSessions();
        return;
      }
      const filt = e.target.closest('[data-session-filter]');
      if (filt) {
        state.sessionFilterMode = filt.dataset.sessionFilter || 'all';
        _syncFilterMenuActive();
        renderSessions();
      }
    });
  }
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#sidebar-filter-menu') && !e.target.closest('#btn-sidebar-filter')) {
      _sidebarFilterClose();
    }
    if (!e.target.closest('.workspace-row-menu') && !e.target.closest('[data-workspace-menu]')) {
      closeWorkspaceRowMenu();
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeWorkspaceRowMenu();
  });
  // 新建工作区弹窗
  const wsCreateModal = $('#modal-workspace-create');
  if (wsCreateModal) {
    $('#btn-workspace-create-close')?.addEventListener('click', closeWorkspaceCreateModal);
    $('#btn-workspace-create-cancel')?.addEventListener('click', closeWorkspaceCreateModal);
    $('#btn-workspace-create-submit')?.addEventListener('click', submitWorkspaceCreate);
    wsCreateModal.querySelector('.modal-overlay')?.addEventListener('click', closeWorkspaceCreateModal);
    const wsNameInput = $('#workspace-name-input');
    if (wsNameInput) {
      wsNameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitWorkspaceCreate(); }
        if (e.key === 'Escape') closeWorkspaceCreateModal();
      });
    }
  }
  // 右下角「设置」先开极简抽屉（设置 / 用量统计 / 退出登录），
  // 点抽屉里的「设置」才打开统一设置弹窗。
  $('#btn-settings').addEventListener('click', toggleDrawer);
  $('#btn-close-drawer').addEventListener('click', () => $('#settings-drawer').classList.add('hidden'));

  // 侧栏本地过滤：只筛当前列表的标题，不发请求
  const sessionFilter = $('#session-filter');
  if (sessionFilter) {
    sessionFilter.addEventListener('input', () => {
      state.sessionFilter = sessionFilter.value;
      renderSessions();
    });
    sessionFilter.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        sessionFilter.value = '';
        state.sessionFilter = '';
        renderSessions();
        sessionFilter.blur();
      }
    });
  }

  // 搜索对话弹窗
  const searchDialog = $('#modal-search-dialog');
  const searchDialogInput = $('#search-dialog-input');
  const searchDialogResults = $('#search-dialog-results');
  let _searchDialogTimer = null;
  let _searchScope = 'all';

  // 侧栏里的搜索按钮和折叠后胶囊里的搜索按钮走同一段逻辑
  function openSearchDialog() {
    searchDialog.classList.remove('hidden');
    setTimeout(() => searchDialogInput.focus(), 100);
    searchDialogInput.value = '';
    _searchScope = 'all';
    document.querySelectorAll('[data-search-scope]').forEach(el => {
      el.classList.toggle('active', el.dataset.searchScope === 'all');
    });
    searchDialogResults.innerHTML = '<p class="search-dialog-hint">搜索会话、工作区，或当前工作区内的会话</p>';
  }

  $('#btn-search-dialog').addEventListener('click', openSearchDialog);
  $('#btn-rail-search').addEventListener('click', openSearchDialog);

  $('#btn-search-dialog-close').addEventListener('click', () => {
    searchDialog.classList.add('hidden');
  });

  searchDialog.querySelector('.modal-overlay').addEventListener('click', () => {
    searchDialog.classList.add('hidden');
  });

  document.querySelectorAll('[data-search-scope]').forEach(el => {
    el.addEventListener('click', () => {
      _searchScope = el.dataset.searchScope || 'all';
      document.querySelectorAll('[data-search-scope]').forEach(x => {
        x.classList.toggle('active', x.dataset.searchScope === _searchScope);
      });
      if (searchDialogInput.value.trim()) searchSessionsDialog(searchDialogInput.value.trim());
    });
  });

  searchDialogInput.addEventListener('input', () => {
    clearTimeout(_searchDialogTimer);
    const query = searchDialogInput.value.trim();
    if (!query) {
      searchDialogResults.innerHTML = '<p class="search-dialog-hint">输入关键词搜索历史对话</p>';
      return;
    }
    _searchDialogTimer = setTimeout(() => searchSessionsDialog(query), 300);
  });

  async function searchSessionsDialog(query) {
    const q = String(query || '').trim();
    if (!q) return;
    try {
      const raw = await API.get(`/api/sessions/search?q=${encodeURIComponent(q)}`);
      const allSessions = Array.isArray(raw) ? raw : [];
      let scoped = allSessions;
      if (_searchScope === 'workspace') {
        scoped = state.currentWorkspaceId
          ? allSessions.filter(s => s.workspace_id === state.currentWorkspaceId)
          : allSessions.filter(s => !s.workspace_kind || s.workspace_kind === 'single');
      }
      const workMatches = _searchScope === 'all'
        ? (state.workspaces || []).filter(w => (w.name || '').toLowerCase().includes(q.toLowerCase()))
        : [];
      const parts = [];
      if (workMatches.length) {
        parts.push('<div class="search-result-section">工作区</div>');
        parts.push(workMatches.slice(0, 12).map(w => `
          <div class="search-dialog-item search-workspace-result" data-workspace-id="${escapeAttr(w.id)}">
            <div class="item-icon">📁</div>
            <div class="item-info">
              <div class="item-title">${escapeHtml(w.name || '未命名工作区')}</div>
              <div class="item-meta">${w.session_count || 0} 个对话</div>
            </div>
            <div class="item-enter">→</div>
          </div>`).join(''));
      }
      const sessions = scoped.slice(0, 40);
      if (sessions.length) {
        parts.push('<div class="search-result-section">会话</div>');
        parts.push(sessions.map(s => {
          const timeStr = formatTime(s.created_at);
          const ws = s.workspace_kind === 'project' && s.workspace_name
            ? ` · ${escapeHtml(s.workspace_name)}` : '';
          return `
          <div class="search-dialog-item" data-id="${s.id}">
            <div class="item-icon">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
            </div>
            <div class="item-info">
              <div class="item-title">${escapeHtml(s.title || '新对话')}</div>
              <div class="item-meta">${timeStr} · ${s.message_count || 0} 条消息${ws}</div>
            </div>
            <div class="item-enter">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12h14M12 5l7 7-7 7"/></svg>
            </div>
          </div>`;
        }).join(''));
      }
      if (!parts.length) {
        searchDialogResults.innerHTML = '<p class="search-dialog-empty">未找到匹配的工作区或对话</p>';
        return;
      }
      searchDialogResults.innerHTML = parts.join('');
      searchDialogResults.querySelectorAll('.search-workspace-result').forEach(el => {
        el.addEventListener('click', () => {
          searchDialog.classList.add('hidden');
          jumpToWorkspace(el.dataset.workspaceId);
        });
      });
      searchDialogResults.querySelectorAll('.search-dialog-item[data-id]').forEach(el => {
        el.addEventListener('click', () => {
          searchDialog.classList.add('hidden');
          jumpToSession(el.dataset.id);
        });
      });
    } catch (e) {
      searchDialogResults.innerHTML = '<p class="search-dialog-empty">搜索失败: ' + escapeHtml(e.message) + '</p>';
    }
  }

  // 文件库搜索（事件委托：骨架重建后旧 input 会被销毁，绑定在 document 上可持久生效）
  let cloudSearchTimer;
  document.addEventListener('input', (e) => {
    if (e.target && e.target.id === 'cloud-search') {
      clearTimeout(cloudSearchTimer);
      cloudSearchTimer = setTimeout(() => loadCloudFiles(), 300);
    }
  });

  // 文件库「文档类型」「来源方式」筛选（事件委托，同上原因）
  document.addEventListener('change', (e) => {
    if (e.target && (e.target.id === 'cloud-type-filter' || e.target.id === 'cloud-source-filter')) {
      _applyCloudFilters();
    }
  });

  const pickerSearch = $('#picker-search');
  if (pickerSearch) {
    let pickerSearchTimer;
    pickerSearch.addEventListener('input', () => {
      clearTimeout(pickerSearchTimer);
      pickerSearchTimer = setTimeout(() => loadPickerFiles(pickerSearch.value), 300);
    });
  }

  const btnPickerConfirm = $('#btn-picker-confirm');
  if (btnPickerConfirm) {
    btnPickerConfirm.addEventListener('click', confirmPickerSelection);
  }

  const btnPickerCancel = $('#btn-picker-cancel');
  if (btnPickerCancel) {
    btnPickerCancel.addEventListener('click', () => {
      closeModal('modal-file-picker');
    });
  }

  $('#btn-send').addEventListener('click', () => {
    // 必须先判 subscribingSessionId 非空：草稿态（新建对话还没落库时）
    // currentSessionId 与 subscribingSessionId 都是 null，直接用
    // `null === null` 会把「发送」误判成「停止生成」——点了没反应。
    const _sub = state.subscribingSessionId;
    if (state.isStreaming || (_sub && _sub === state.currentSessionId)) {
      stopGeneration();
    } else if (_sub) {
      showToast('后台任务正在执行中，请等待完成', 'info');
    } else {
      sendMessage();
    }
  });

  $('#btn-attach').addEventListener('click', (e) => {
    e.stopPropagation();
    const menu = $('#attach-menu');
    if (!menu.classList.contains('hidden')) {
      menu.classList.add('hidden');
      if (typeof closeSkillPanel === 'function') closeSkillPanel();
      return;
    }
    const btn = $('#btn-attach');
    const rect = btn.getBoundingClientRect();
    menu.style.left = rect.left + 'px';
    menu.style.bottom = (window.innerHeight - rect.top + 6) + 'px';
    menu.style.position = 'fixed';
    menu.classList.remove('hidden');
  });

  $$('.attach-menu-item').forEach(item => {
    item.addEventListener('click', (e) => {
      e.stopPropagation();
      const action = item.dataset.action;
      // 「技能」是二级联动项：点它不关一级菜单，改为在菜单右缘展开技能面板；
      // 再点一次则收起（面板开关由 openSkillPanel/closeSkillPanel 内部判断）。
      if (action === 'skill') {
        if (typeof _skillPanelOpen !== 'undefined' && _skillPanelOpen) {
          closeSkillPanel();
        } else {
          openSkillPanel();
        }
        return;
      }
      // 其他项：关菜单，同时收起可能开着的技能二级面板
      $('#attach-menu').classList.add('hidden');
      if (typeof closeSkillPanel === 'function') closeSkillPanel();
      if (action === 'upload') {
        const input = document.createElement('input');
        input.type = 'file';
        input.multiple = true;
        input.accept = '.txt,.md,.csv,.json,.xml,.html,.css,.js,.py,.log,.yaml,.yml,.ini,.cfg,.toml,.sh,.bash,.zsh,.sql,.r,.rb,.go,.rs,.java,.c,.cpp,.h,.hpp,.ts,.tsx,.jsx,.vue,.conf,.env,.properties,.pdf,.docx,.xlsx,.pptx,.png,.jpg,.jpeg,.gif,.webp,.bmp';
        input.onchange = () => {
          if (input.files.length > 0) {
            uploadFiles(input.files);
          }
        };
        input.click();
      } else if (action === 'cloud') {
        openFilePicker();
      }
    });
  });

  // ===== 拖拽上传：拖文件到页面任意位置即弹出整屏提示，任意位置松手均可上传 =====
  (function initDropZone() {
    const overlay = $('#drop-overlay');
    if (!overlay) return;
    let dragDepth = 0;  // 进入/离开子元素会触发 dragenter/leave，用计数器避免闪烁

    const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');

    const show = () => overlay.classList.remove('hidden');
    const hide = () => { dragDepth = 0; overlay.classList.add('hidden'); };

    // 在 window 级别拦截，确保拖到页面任意位置都能响应
    window.addEventListener('dragenter', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth++;
      show();
    });
    window.addEventListener('dragover', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
    });
    window.addEventListener('dragleave', (e) => {
      if (!hasFiles(e)) return;
      // 离开浏览器窗口（拖出到外部）时 relatedTarget 为空，直接隐藏
      if (e.relatedTarget === null) { hide(); return; }
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) hide();
    });
    window.addEventListener('drop', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      hide();
      const files = e.dataTransfer.files;
      if (files && files.length > 0) {
        uploadFiles(files);
      }
    });
  })();

  /* `$` 的返回类型只能是通用 HTMLElement —— 选择器是运行时字符串，静态类型
     无从推断（见 global.d.ts 开头说明）。这里按 index.html 里的实际标签收窄一次：
     `#chat-input` 是 <textarea>。
     不收窄的代价：输入框逻辑要用到的 selectionStart / setRangeText / scrollHeight
     只在表单控件上存在，就得在每个调用点各转一次，且「把输入框逻辑用到 div 上」
     这类错误再也检查不出来。
     ⚠️ 若 index.html 把该 id 换成别的标签，这一行必须同步改。 */
  const input = /** @type {HTMLTextAreaElement} */ ($('#chat-input'));
  let isComposing = false;

  input.addEventListener('compositionstart', () => { isComposing = true; });
  input.addEventListener('compositionend', () => { isComposing = false; });

  // ===== 粘贴图片：截图后直接在输入框 Ctrl/Cmd+V 即可作为附件上传 =====
  // 只拦截「剪贴板里含图片文件」的粘贴；纯文本粘贴放行，不干扰正常输入。
  input.addEventListener('paste', (e) => {
    const items = (e.clipboardData && e.clipboardData.items) || [];
    const imageFiles = [];
    for (const item of items) {
      if (item.kind === 'file' && String(item.type || '').indexOf('image/') === 0) {
        const f = item.getAsFile();
        if (f) imageFiles.push(f);
      }
    }
    if (imageFiles.length === 0) return;
    e.preventDefault();
    uploadFiles(imageFiles);
  });

  input.addEventListener('keydown', (e) => {
    /* 判「这是 Enter」不能只看 e.key。
       输入法激活时 Chromium 会把 key 改写成 'Process'（keyCode 229），
       `e.key === 'Enter'` 就不成立了，整段按键逻辑被跳过 —— 表现为
       「按 Cmd+Enter 一点反应都没有」，而且不报错、不留给任何痕迹。
       e.code 是物理键位，不受输入法改写；keyCode 13 兜更老的实现。 */
    const isEnter = e.key === 'Enter' || e.code === 'Enter' || e.keyCode === 13;

    /* 发送 = 裸 Enter。**任何**修饰键在场都不发送：Shift 换行是老习惯，
       而 Cmd/Ctrl/Alt + Enter 用户拿来当"换行"或"什么都不做"，
       之前只判了 `!e.shiftKey`，于是 Cmd+Enter 被当成裸 Enter 直接发出去
       （用户 2026-10-29 反馈「按 command+enter 没反应，直接发送出去了」）。
       判据换成「没有任何修饰键」才最贴近"裸 Enter"这个语义：
       以后再加别的组合键也不会意外发送。 */
    if (isEnter && !e.shiftKey && !e.metaKey && !e.ctrlKey && !e.altKey) {
      if (isComposing || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      if (state.commandMode && state.selectedCommandIdx >= 0) {
        const container = $('#command-suggestions');
        const selected = container.querySelector('.command-item.selected');
        if (selected) {
          const idx = parseInt(selected.dataset.idx);
          const filter = state.commandFilter.toLowerCase();
          const filtered = COMMANDS.filter(c => c.command.toLowerCase().includes(filter));
          if (filtered[idx]) selectCommand(filtered[idx]);
          return;
        }
      }
      sendMessage();
      return;
    }
    /* Cmd/Ctrl + Enter：显式换行。
       不依赖"浏览器对带修饰键的 Enter 不会插换行"这个默认行为 ——
       macOS 上 Safari / 部分输入框实现里它确实可能什么都不做，
       用户的原话就是「没反应」。这里手动插入，行为可控。

       **这里不能再按输入法状态提前返回**（裸 Enter 那道守卫要有，这里不能有）：
       带修饰键的 Enter 输入法不会拿去提交候选，让位的结果只有一种 ——
       组字中按这个组合键，什么都没发生（用户 2026-11-18 反馈
       「组合键换行没生效」，实测组字中值停在拼音 `dierhang`、一个字符都没变）。
       实测组字中 setRangeText 插入换行不会丢拼音（`dierhang` → `dierhang\n`），
       所以直接插；光标落到换行之后，接着选词也仍在同一行内完成。 */
    if (isEnter && (e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey) {
      e.preventDefault();
      insertTextAtCursor(input, '\n');
      return;
    }
    if (e.key === 'ArrowDown') { e.preventDefault(); navigateCommand(1); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); navigateCommand(-1); return; }
    if (e.key === 'Escape') { hideCommandSuggestions(); return; }
  });

  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 200) + 'px';
    handleCommandInput(input.value);
  });

  input.addEventListener('blur', () => {
    setTimeout(() => hideCommandSuggestions(), 150);
  });

  input.addEventListener('focus', () => {
    if (input.value.startsWith('/')) {
      state.commandMode = true;
      state.commandFilter = input.value;
      state.selectedCommandIdx = 0;
      showCommandSuggestions();
    }
  });

  document.addEventListener('click', (e) => {
    // 先收窄成元素再判断。不用 `!evTarget(e)?.closest(...)`：目标不是元素时
    // 那个表达式是 undefined，取反为 true，会把"点到文字节点"误判成"点在外面"。
    const t = evTarget(e);
    if (t && !t.closest('.chat-input-container') && !t.closest('#command-suggestions')) {
      hideCommandSuggestions();
    }
    // 点空白处：一级菜单与技能二级面板一起收（点在面板内不关，面板有自己的 mask）
    if (t && !t.closest('#attach-menu') && !t.closest('#btn-attach')
        && !t.closest('#skill-panel')) {
      $('#attach-menu').classList.add('hidden');
      if (typeof closeSkillPanel === 'function') closeSkillPanel();
    }
  });

  // ===== Token 消耗看板浮层 =====
  // 覆盖在当前页面上，不开新标签、不做页面跳转：关闭后聊天状态与滚动位置完全不丢
  let usageOverlayOpen = false;

  function showUsageOverlay() {
    const overlay = $('#usage-overlay');
    const frame = $('#usage-frame');
    if (!overlay || !frame) return;
    if (frame.dataset.loaded !== '1') {
      frame.src = '/usage';
      frame.dataset.loaded = '1';
    }
    overlay.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    usageOverlayOpen = true;
    // 主题跟随主页面（iframe 只在首次加载时读过一次 localStorage）
    try {
      const idoc = frame.contentDocument;
      if (idoc && idoc.documentElement) {
        idoc.documentElement.classList.toggle('dark', document.documentElement.classList.contains('dark'));
      }
    } catch (e) { /* 跨域时忽略 */ }
  }

  function hideUsageOverlay() {
    const overlay = $('#usage-overlay');
    if (!overlay || overlay.classList.contains('hidden')) return;
    overlay.classList.add('hidden');
    document.body.style.overflow = '';
    usageOverlayOpen = false;
  }

  function openUsageOverlay() {
    if (usageOverlayOpen) return;
    showUsageOverlay();
    // 记一条历史：浏览器后退键是关闭看板，而不是退出当前对话
    history.pushState({ usageOverlay: true }, '');
  }

  function closeUsageOverlay() {
    if (!usageOverlayOpen) return;
    if (history.state && history.state.usageOverlay) {
      history.back(); // 由 popstate 统一收口，避免历史栈越堆越多
    } else {
      hideUsageOverlay();
    }
  }

  window.addEventListener('popstate', () => {
    if (usageOverlayOpen) hideUsageOverlay();
  });

  window.addEventListener('message', (e) => {
    if (e.origin !== window.location.origin) return;
    if (e.data && e.data.type === 'usage:close') closeUsageOverlay();
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeUsageOverlay();
  });

  // 设置抽屉菜单
  $$('.drawer-item').forEach(item => {
    item.addEventListener('click', () => {
      const action = item.dataset.action;
      $('#settings-drawer').classList.add('hidden');
      // 抽屉项：设置 / 形象 / 文件库 / 用量统计 / 退出登录。
      // 形象、文件库放外面（抽屉直开独立弹窗），不进设置弹窗。
      if (action === 'settings') {
        if (typeof openSettingsHub === 'function') openSettingsHub('password');
      } else if (action === 'avatar') {
        if (typeof openAvatarPanel === 'function') openAvatarPanel();
      } else if (action === 'files') {
        if (typeof loadCloudFiles === 'function') loadCloudFiles();
        openModal('modal-cloud-files');
      } else if (action === 'usage') {
        openUsageOverlay();
      }
      if (action === 'logout') {
        // 通知服务端吊销令牌（fire-and-forget），再清 cookie 跳转
        fetch('/api/auth/logout', { method: 'POST' }).catch(() => {});
        document.cookie = 'auth_token=; path=/; max-age=0';
        window.location.href = '/login.html';
      }
    });
  });

  // 模态框关闭
  // 关闭一律走 memTryClose：记忆弹窗有未保存改动时它会先问一句，
  // 其余弹窗直接关（保持原来的行为）。
  $$('.modal-close').forEach(btn => {
    btn.addEventListener('click', () => {
      const m = btn.closest('.modal');
      memTryClose(m, () => m.classList.add('hidden'));
    });
  });

  $$('.modal-overlay').forEach(overlay => {
    overlay.addEventListener('click', () => {
      const m = overlay.closest('.modal');
      memTryClose(m, () => m.classList.add('hidden'));
    });
  });

  // 配置保存
  $('#btn-save-config').addEventListener('click', saveConfig);

  // 记忆（四段 + 开关 + 整理 + 导入导出）
  initMemoryEvents();

  // 模型配置（供应商 / 模型池 / 自配模型）与聊天页模型切换
  initModelConfigEvents();
  initModelSwitchEvents();

  // 修改密码
  $('#btn-save-password').addEventListener('click', savePassword);

  // 用户管理
  $('#btn-add-user').addEventListener('click', openAddUser);
  $('#btn-submit-user').addEventListener('click', submitUserForm);
  $('#btn-confirm-delete').addEventListener('click', confirmDeleteUser);
  $('#user-search').addEventListener('input', filterUsers);

  // 密码显示切换
  $('#btn-toggle-user-password').addEventListener('click', () => {
    const input = $('#user-form-password');
    const btn = $('#btn-toggle-user-password');
    if (input.type === 'password') {
      input.type = 'text';
      btn.textContent = '🙈';
    } else {
      input.type = 'password';
      btn.textContent = '👁';
    }
  });

  // 加载当前用户信息
  loadCurrentUser();

  // 模型标识（失败不阻塞启动：拿不到就显示「模型」占位）
  refreshChatModelBadge();

  // 启动任务状态轮询（检测后台任务完成，显示气泡通知）
  startTaskPolling();

  const urlParams = new URLSearchParams(window.location.search);
  if (urlParams.get('must_change_password') === '1') {
    setTimeout(() => {
      if (typeof openSettingsHub === 'function') openSettingsHub('password');
      else openChangePassword();
      showToast('首次登录，请修改默认密码', 'info');
      if (window.history && window.history.replaceState) {
        window.history.replaceState({}, '', '/');
      }
    }, 500);
  }

  // 联网搜索两态切换: off -> auto -> off
  const WEB_SEARCH_MODES = ['off', 'auto'];
  // 关闭态也必须把「关」写出来：只写「联网搜索」时，按钮看起来像已开启，
  // 用户会以为搜索在生效，实际每轮都把 web_search 工具剔掉了。
  const WEB_SEARCH_LABELS = {
    off: '联网搜索·关',
    auto: '联网搜索·自动',
  };
  function renderWebSearchBtn() {
    const btn = $('#btn-web-search');
    if (!btn) return;
    btn.dataset.mode = state.webSearch;
    const label = btn.querySelector('span');
    if (label) label.textContent = WEB_SEARCH_LABELS[state.webSearch];
    btn.classList.remove('active', 'auto');
    if (state.webSearch === 'auto') btn.classList.add('auto');
    btn.title = WEB_SEARCH_LABELS[state.webSearch];
  }
  // 首帧按持久化的状态渲染：原来只存内存，刷新即回到「关」，
  // 于是「我明明开了」和「实际没开」会同时成立 —— 正是"搜索没生效"的来源之一。
  renderWebSearchBtn();
  // 联网搜索开关已移到「设置 → 通用设置」；这里保留旧按钮的绑定只为兼容
  // 老页面缓存，按钮不存在时直接跳过（不再往工具栏塞这个低频开关）。
  const _wsBtn = $('#btn-web-search');
  if (_wsBtn) _wsBtn.addEventListener('click', () => {
    const btn = $('#btn-web-search');
    if (isChipMenuOpenFor(btn)) { closeChipMenus(); return; }
    openChipMenu(btn, [
      { value: 'off', label: '关闭', desc: '不调用联网搜索', active: state.webSearch === 'off' },
      { value: 'auto', label: '自动', desc: '需要实时信息时自动搜索', active: state.webSearch === 'auto' },
    ], (mode) => {
      state.webSearch = mode;
      try { localStorage.setItem('webSearch', state.webSearch); } catch (e) { /* 隐私模式下忽略 */ }
      renderWebSearchBtn();
    });
  });

  // 推理强度：滑块在模型面板第一层，事件绑在 initModelSwitchEvents()
  // （与模型切换共用同一个面板状态，绑在一处才不会两边各记一份）

  // 会话访问范围：仅可查看 / 工作区内修改 / 完全权限（管理员）
  const btnPerm = $('#btn-perm');

  // 菜单和 chip 用同一套盾牌图标：勾 / 清单 / 感叹号
  function permModeIconSvg(mode) {
    const inner = {
      read: '<path d="M9 12l2 2 4-4"/>',
      workspace: '<path d="M9 10h6M9 13h6M9 16h4"/>',
      full: '<path d="M12 8v4M12 15h.01"/>',
    }[mode] || '<path d="M9 10h6M9 13h6M9 16h4"/>';
    return `<svg class="chip-menu-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2l8 4v6c0 5-3.5 8-8 10-4.5-2-8-5-8-10V6z"/>${inner}</svg>`;
  }

  async function applyPermMode(mode) {
    if (!btnPerm || mode === btnPerm.dataset.permMode) return;
    btnPerm.disabled = true;
    try {
      const res = await API.post(`/api/chat/${state.currentSessionId}/trust`, { mode });
      if (!res || res.success !== true) throw new Error('返回异常');
      updateTrustUI(res.mode || mode);
      showToast(`访问范围：${PERM_MODE_LABELS[res.mode || mode] || mode}`, 'info');
    } catch (e) {
      showToast('切换访问范围失败: ' + (e.message || e), 'error');
    } finally {
      btnPerm.disabled = false;
    }
  }

  if (btnPerm) {
    btnPerm.addEventListener('click', () => {
      if (isChipMenuOpenFor(btnPerm)) { closeChipMenus(); return; }
      const isAdmin = !!(state.currentUser && state.currentUser.user_type === 'admin');
      // 草稿态没有会话：菜单改的是「新会话默认权限」，发第一句话时落库。
      const cur = state.currentSessionId
        ? (btnPerm.dataset.permMode || 'workspace')
        : (typeof getDefaultPermissionMode === 'function'
            ? getDefaultPermissionMode() : (btnPerm.dataset.permMode || 'workspace'));
      const items = [
        { value: 'read', label: '仅可查看', desc: '只读取，不写文件、不执行命令', active: cur === 'read', icon: permModeIconSvg('read') },
        { value: 'workspace', label: '工作区内修改', desc: '生成/修改本会话文件，敏感操作仍需确认', active: cur === 'workspace', icon: permModeIconSvg('workspace') },
      ];
      if (isAdmin) {
        items.push({ value: 'full', label: '完全权限', desc: '仅管理员；敏感操作直接执行', active: cur === 'full', icon: permModeIconSvg('full') });
      }
      openChipMenu(btnPerm, items, (mode) => {
        if (!state.currentSessionId) {
          const saved = typeof setDefaultPermissionMode === 'function'
            ? setDefaultPermissionMode(mode) : mode;
          showToast(`新会话默认权限：${PERM_MODE_LABELS[saved] || saved}`, 'info');
          return;
        }
        void applyPermMode(mode);
      });
    });
  }

  // 访问范围的说明现在直接写在每个选项的 desc 里，不再有独立弹窗

  // 保存搜索配置
  // 配置标签页切换
  document.querySelectorAll('.config-tab').forEach(tab => {
    tab.addEventListener('click', () => switchConfigTab(tab.dataset.tab));
  });

  // 快捷键
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      // 记忆内容已内嵌进设置弹窗：读记忆面板是否 active，不能只看空壳弹窗的 hidden
      const hub = $('#modal-settings-hub');
      const memInHub = hub && !hub.classList.contains('hidden')
        && hub.querySelector('.hub-panel[data-panel="memory"].active');
      const memModal = $('#modal-memory');
      const memStandalone = memModal && !memModal.classList.contains('hidden');
      if (memInHub || memStandalone) {
        memTryClose(memInHub ? hub : memModal, () => closeAllModals());
      } else {
        closeAllModals();
      }
      hideCommandSuggestions();
      $('#settings-drawer').classList.add('hidden');
    }
  });

  // 点击聊天区域关闭抽屉
  $('#chat-area').addEventListener('click', () => {
    $('#settings-drawer').classList.add('hidden');
  });
});
