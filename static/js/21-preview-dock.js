/* 21-preview-dock.js
 * 右侧文件预览坞。
 *
 * 为什么需要：文件预览原来只在弹窗里放大，看代码/网页时要来回开关，
 * 聊天气泡被遮住、对照成本高。现在改成右侧常驻一列：打开预览时聊天区
 * 自动收窄，左边继续看对话，右边看文件；多个文件以标签页叠放，可单独关闭。
 *
 * 布局不靠 JS 算宽度：#preview-dock 是 #app 的 flex 子项，宽度由 CSS
 * clamp() 决定，#chat-area 本来就是 flex:1，会自动让出这一列。
 * 这里只负责开/关/切标签和内容渲染。
 *
 * ⚠️ 本文件与其它 js/ 共享全局作用域，新增顶层符号前先跑 check_static.py。
 */

const PREVIEW_DOCK_ICONS = {
  html: '🌐', htm: '🌐', pdf: '📕',
  png: '🖼️', jpg: '🖼️', jpeg: '🖼️', gif: '🖼️', bmp: '🖼️', svg: '🖼️', webp: '🖼️', ico: '🖼️',
  md: '📝', txt: '📄', csv: '📊', json: '🔧', xml: '📄', css: '🎨', js: '📜', py: '🐍',
  doc: '📘', docx: '📘', xls: '📗', xlsx: '📗', ppt: '📙', pptx: '📙',
  zip: '🗜️', mp3: '🎵', wav: '🎵', m4a: '🎵', ogg: '🎵', flac: '🎵',
  mp4: '🎬', webm: '🎬', mov: '🎬', ogv: '🎬',
};

let previewDockTabs = [];
let previewDockActive = '';
let previewDockStreaming = false;
let previewDockFullscreen = false;
let previewDockWorkspaceFiles = [];
let previewDockWorkspaceLoading = false;
let previewDockView = 'home';  // home | workspace | terminal | browser
let previewDockTermInstance = null;
let previewDockTermWs = null;
let previewDockTermResize = null;
let previewDockTermStatus = '连接中…';
let previewDockTermReconnectTimer = null;
let previewDockTermReconnectAttempts = 0;
let previewDockTermGeneration = 0;
let previewDockTermTabs = [{ id: 'main', name: '终端 1' }];
let previewDockTermActive = 'main';
let previewDockTermSeq = 1;
let previewDockBrowserUrl = '';
let previewDockBrowserWs = null;
let previewDockBrowserViewport = { width: 1440, height: 900 };
let previewDockBrowserStatus = '';
let previewDockBrowserMoveAt = 0;
let previewDockBrowserReconnectTimer = null;
let previewDockBrowserReconnectAttempts = 0;
const PREVIEW_DOCK_BROWSER_URL_PREFIX = 'omni:last-browser-url:';
const PREVIEW_DOCK_ANIM_MS = 230;
const PREVIEW_DOCK_MIN = 320;
const PREVIEW_DOCK_MIN_CHAT = 540;
const PREVIEW_DOCK_MAX = 900;
const PREVIEW_DOCK_WIDTH_KEY = 'omni:preview-dock-width:v2';
let previewDockWidth = 0;
let previewDockCloseTimer = null;
let previewDockSettleTimer = null;

function previewDockRoot() {
  return $('#preview-dock');
}

function previewDockIsOpen(root) {
  root = root || previewDockRoot();
  return !!root && !root.classList.contains('hidden') && root.classList.contains('pd-open');
}

/** 展开：先撤 hidden 让元素参与 flex 布局，再从 0 宽过渡到 clamp() 宽度。 */
function previewDockReveal(root) {
  const wasClosing = !!previewDockCloseTimer;
  if (previewDockCloseTimer) {
    clearTimeout(previewDockCloseTimer);
    previewDockCloseTimer = null;
  }
  // 全屏正在淡出时又打开：先退出全屏，按普通侧栏展开，别一打开又是全屏
  if (wasClosing && previewDockFullscreen) previewDockExitFullscreen();
  const wasHidden = root.classList.contains('hidden');
  const wasClosed = root.classList.contains('pd-closed');
  root.classList.remove('pd-closed');
  root.classList.remove('pd-settled');
  root.classList.remove('hidden');
  root.setAttribute('aria-hidden', 'false');
  previewDockApplyWidth();
  const resizer = $('#preview-dock-resizer');
  if (resizer) resizer.classList.remove('hidden');
  // 从 display:none 直接加 .pd-open 浏览器不会补间，先强制算一次 0 宽布局
  if (wasHidden || wasClosed) void root.offsetWidth;
  root.classList.add('pd-open');
  if (previewDockSettleTimer) clearTimeout(previewDockSettleTimer);
  previewDockSettleTimer = setTimeout(() => {
    previewDockSettleTimer = null;
    if (root.classList.contains('pd-open')) root.classList.add('pd-settled');
  }, PREVIEW_DOCK_ANIM_MS);
  previewDockSyncToggle();
}

/** 收起：先保留元素做宽度/透明度过渡，结束再挂 hidden，避免布局闪断。 */
function previewDockHide(root) {
  if (previewDockSettleTimer) {
    clearTimeout(previewDockSettleTimer);
    previewDockSettleTimer = null;
  }
  root.classList.remove('pd-settled');
  root.classList.remove('pd-open');
  root.setAttribute('aria-hidden', 'true');
  if (previewDockCloseTimer) clearTimeout(previewDockCloseTimer);
  previewDockCloseTimer = setTimeout(() => {
    previewDockCloseTimer = null;
    if (root.classList.contains('pd-open')) return; // 过渡期间又被打开
    // 不挂 .hidden：display:none 会让下一次展开从 0 宽开始的重排丢失过渡。
    // 收起后保留 0 宽的 flex 子项（opacity:0、pointer-events:none），
    // 下次 .pd-open 才能稳定地从 0 -> clamp() 平滑展开。
    if (previewDockFullscreen) previewDockExitFullscreen();
    previewDockBrowserLiveStop();
    previewDockTerminalStop();
    root.classList.add('pd-closed');
    const resizer = $('#preview-dock-resizer');
    if (resizer) resizer.classList.add('hidden');
    const body = $('#preview-dock-body');
    if (body) body.innerHTML = '';
    previewDockSyncToggle();
    previewDockAfterLayout();
  }, PREVIEW_DOCK_ANIM_MS);
  previewDockSyncToggle();
  previewDockAfterLayout();
}

function previewDockFileExt(name) {
  const s = String(name || '');
  const i = s.lastIndexOf('.');
  return i >= 0 ? s.slice(i + 1).toLowerCase() : '';
}

function previewDockIcon(name) {
  return PREVIEW_DOCK_ICONS[previewDockFileExt(name)] || '📄';
}

/** 打开预览：已打开则激活，未打开则新增一个标签页。 */
function previewDockOpen(path, filename) {
  const root = previewDockRoot();
  if (!root) return false;
  previewDockBrowserLiveStop();
  previewDockTerminalStop();

  // 文件库弹窗开着时先收起：预览坞在右侧，弹窗遮罩会把整页压暗。
  const cloudModal = $('#modal-cloud-files');
  if (cloudModal && !cloudModal.classList.contains('hidden') && typeof closeModal === 'function') {
    closeModal('modal-cloud-files');
  }

  let tab = previewDockTabs.find(t => t.path === path);
  if (!tab) {
    tab = { path: path, name: filename || '文件预览', data: null, loading: false, error: '' };
    previewDockTabs.push(tab);
  } else if (filename) {
    tab.name = filename;
  }
  previewDockActive = path;
  previewDockReveal(root);
  previewDockRender();
  previewDockLoad(tab);
  previewDockAfterLayout();
  return true;
}

function previewDockActivate(path) {
  const tab = previewDockTabs.find(t => t.path === path);
  if (!tab) return;
  previewDockActive = path;
  previewDockRender();
  previewDockLoad(tab);
}

/** 关闭一个标签；关到没有就回到工作区文件列表（不收起整坞）。 */
function previewDockClose(path) {
  const idx = previewDockTabs.findIndex(t => t.path === path);
  if (idx < 0) return;
  previewDockTabs.splice(idx, 1);
  if (!previewDockTabs.length) {
    previewDockShowWorkspace();
    return;
  }
  if (previewDockActive === path) {
    previewDockActive = previewDockTabs[Math.min(idx, previewDockTabs.length - 1)].path;
  }
  previewDockRender();
  previewDockAfterLayout();
}

function previewDockCloseAll() {
  previewDockTabs = [];
  previewDockActive = '';
  const root = previewDockRoot();
  if (!root) return;
  // 内容先留到过渡结束再清，否则收起过程中会先白一下
  previewDockHide(root);
}

/**
 * 回到「工作区文件」列表并保留侧栏。
 *
 * 关闭最后一个标签、点「返回」、按 Esc 关文档都走这里：用户要看到的是
 * 同一工作区的文件列表，而不是侧栏被关掉、或者跳回首页那一屏入口卡片。
 */
function previewDockShowWorkspace() {
  previewDockBrowserLiveStop();
  previewDockTerminalStop();
  previewDockView = 'workspace';
  previewDockActive = '';
  const root = previewDockRoot();
  if (!root) return;
  previewDockReveal(root);
  previewDockWorkspaceLoading = true;
  previewDockWorkspaceFiles = [];
  previewDockRender();
  previewDockLoadWorkspace();
  previewDockAfterLayout();
}

/**
 * 任务有产出时自动展开预览坞（用户要求：跑完直接看到成品）。
 *
 * 只在坞**关着**的时候自动开：用户已经打开某个文件在看时，不抢他的视图。
 * 返回是否真的打开了，便于调用方/测试判断。
 */
function previewDockAutoOpen(file) {
  if (!file || !file.path) return false;
  if (previewDockIsOpen()) return false;
  return previewDockOpen(file.path, file.name) !== false;
}

/** 「← 返回」：全屏时先退出全屏；看文档时回到文件列表；已在列表则回首页。 */
function previewDockBack() {
  if (previewDockFullscreen) {
    previewDockExitFullscreen();
    return;
  }
  const root = previewDockRoot();
  if (!root || !previewDockIsOpen(root)) return;
  if (previewDockActive || previewDockView !== 'workspace') {
    previewDockShowWorkspace();
    return;
  }
  previewDockView = 'home';
  previewDockRender();
}

/** 返回按钮的显示与文案：看文档/全屏时出现，回到列表后收起。 */
function previewDockSyncHeader() {
  const back = $('#preview-dock-back');
  if (!back) return;
  const show = previewDockFullscreen || !!previewDockActive;
  back.classList.toggle('hidden', !show);
  const label = previewDockFullscreen ? '退出全屏' : '返回文件列表';
  back.title = label;
  back.setAttribute('aria-label', label);
}

function previewDockRender() {
  previewDockRenderTabs();
  previewDockRenderBody();
  previewDockSyncHeader();
}

function previewDockRenderTabs() {
  const box = $('#preview-dock-tabs');
  if (!box) return;
  box.innerHTML = previewDockTabs.map(tab => {
    const active = tab.path === previewDockActive;
    return `<button type="button" class="pd-tab${active ? ' active' : ''}"
        data-pd-path="${escapeAttr(tab.path)}" role="tab"
        aria-selected="${active ? 'true' : 'false'}" title="${escapeAttr(tab.name)}">
      <span class="pd-tab-name">${escapeHtml(tab.name)}</span>
      <span class="pd-tab-close" data-pd-close="${escapeAttr(tab.path)}"
            title="关闭" aria-label="关闭 ${escapeAttr(tab.name)}">×</span>
    </button>`;
  }).join('');
}

function previewDockRenderBody() {
  const body = $('#preview-dock-body');
  if (!body) return;
  const tab = previewDockTabs.find(t => t.path === previewDockActive);
  if (!tab) {
    if (previewDockView === 'workspace') body.innerHTML = previewDockWorkspaceBody();
    else if (previewDockView === 'terminal') {
      body.innerHTML = previewDockTerminalBody();
      previewDockTerminalAttach();
    }
    else if (previewDockView === 'tools') body.innerHTML = previewDockMoreBody();
    else if (previewDockView === 'browser') {
      body.innerHTML = previewDockBrowserBody();
      previewDockBrowserAttachInput();
    } else body.innerHTML = previewDockHomeBody();
    return;
  }
  if (tab.loading) {
    body.innerHTML = '<div class="pd-state">正在加载预览…</div>';
    return;
  }
  if (tab.error) {
    body.innerHTML = `<div class="pd-state pd-error">预览失败：${escapeHtml(tab.error)}
      <button type="button" class="pd-retry" data-pd-retry="1">重试</button></div>`;
    return;
  }
  body.innerHTML = previewDockContent(tab);
  previewDockApplyStreaming();
  if (tab.data && ['docx', 'xlsx', 'pptx'].includes(tab.data.type)) previewDockMountOffice(tab);
}

function previewDockOnSessionChanged() {
  // 工作区跟着会话走：切会话时清掉上一个会话的预览标签，侧栏开着就展示新工作区
  previewDockTabs = [];
  previewDockActive = '';
  previewDockView = 'home';
  previewDockBrowserLiveStop();
  previewDockTerminalStop();
  previewDockTermTabs = [{ id: 'main', name: '终端 1' }];
  previewDockTermActive = 'main';
  previewDockTermSeq = 1;
  previewDockExitFullscreen();
  const root = previewDockRoot();
  if (!root) return;
  if (previewDockIsOpen(root)) previewDockRender();
}

function previewDockSyncToggle() {
  const btn = $('#btn-toggle-sidepanel');
  const root = previewDockRoot();
  if (!btn || !root) return;
  const open = previewDockIsOpen(root);
  btn.classList.toggle('active', open);
  btn.title = open ? '收起工作区侧栏' : '打开工作区侧栏';
  btn.setAttribute('aria-label', btn.title);
}

/** 右上角按钮：有标签就显隐侧栏；没有标签时打开「工作区文件」列表。 */
function previewDockToggle() {
  const root = previewDockRoot();
  if (!root) return;
  if (previewDockIsOpen(root)) {
    previewDockHide(root);
    return;
  }
  previewDockReveal(root);
  previewDockView = 'home';
  previewDockRender();
  previewDockAfterLayout();
}

function previewDockHomeBody() {
  // 卡片右侧原来印着 ⌘P / ⌃` / ⌘T 快捷键，但这些组合键并没有绑定任何处理函数，
  // 印出来只会让人按了没反应；先删掉，等真的实现快捷键再补。
  const card = (action, icon, title, desc) => `
    <button type="button" class="pd-home-card" data-pd-action="${action}">
      <span class="pd-home-icon">${icon}</span>
      <span class="pd-home-copy"><b>${title}</b><small>${desc}</small></span>
    </button>`;
  return `<div class="pd-home">
    <div class="pd-home-logo">
      <svg width="46" height="46" viewBox="0 0 24 24" fill="none" stroke="currentColor"
           stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2.1 5.1-5.1 2.1 2.1-5.1z"/>
      </svg>
    </div>
    <div class="pd-home-list">
      ${card('workspace', '📁', '工作区文件', '浏览会话工作区的文件')}
      ${card('terminal', '&gt;_', '新建终端', '在会话工作区运行命令')}
      ${card('browser', '🌐', '浏览器', '浏览网页')}
      ${card('more', '▦', '更多工具', '打开设置与工具')}
    </div>
  </div>`;
}

function previewDockMoreBody() {
  const card = (act, icon, title, desc) => `
    <button type="button" class="pd-home-card" data-pd-more-action="${act}">
      <span class="pd-home-icon">${icon}</span>
      <span class="pd-home-copy"><b>${title}</b><small>${desc}</small></span>
      <span class="pd-home-shortcut">›</span>
    </button>`;
  return `<div class="pd-tool">
    ${previewDockToolHead('更多工具', '扩展与配置')}
    <div class="pd-home-list">
      ${card('workspace', '📁', '工作区文件', '浏览当前会话文件')}
      ${card('terminal', '&gt;_', '新建终端', '打开真 PTY 终端')}
      ${card('browser', '🌐', '浏览器', '打开可交互浏览器')}
      ${card('appnet', '🔗', '应用联网', '管理域名白名单')}
      ${card('secrets', '🔑', '个人密钥', '管理 API Key 引用')}
      ${card('settings', '⚙', '统一设置', '模型、技能、MCP 与外观')}
    </div>
  </div>`;
}

function previewDockToolHead(title, sub) {
  return `<div class="pd-tool-head">
    <button type="button" class="pd-home-back" data-pd-home title="返回" aria-label="返回">←</button>
    <strong>${title}</strong>${sub ? `<span>${sub}</span>` : ''}
  </div>`;
}

function previewDockTerminalBody() {
  return `<div class="pd-tool">
    ${previewDockToolHead('终端')}
    <div class="pd-term-tabbar">
      ${previewDockTermTabs.map(t => `<button type="button" class="pd-term-tab${t.id === previewDockTermActive ? ' active' : ''}"
          data-pd-term-tab="${escapeAttr(t.id)}">${escapeHtml(t.name)}
          ${previewDockTermTabs.length > 1 ? `<span data-pd-term-close="${escapeAttr(t.id)}" title="关闭">×</span>` : ''}
        </button>`).join('')}
      <button type="button" class="pd-term-new" data-pd-term-new title="新建终端标签">+</button>
    </div>
    <div class="pd-term-xterm" id="pd-term-xterm"></div>
    <div class="pd-term-status" id="pd-term-status">${escapeHtml(previewDockTermStatus)}</div>
  </div>`;
}

function previewDockTerminalSetStatus(text) {
  previewDockTermStatus = text;
  const el = $('#pd-term-status');
  if (el) el.textContent = text;
}

function previewDockTerminalStop(keepReconnectAttempts = false) {
  previewDockTermGeneration += 1;
  if (!keepReconnectAttempts) previewDockTermReconnectAttempts = 0;
  if (previewDockTermReconnectTimer) {
    clearTimeout(previewDockTermReconnectTimer);
    previewDockTermReconnectTimer = null;
  }
  if (previewDockTermWs) {
    try { previewDockTermWs.close(); } catch (e) { /* ignore */ }
    previewDockTermWs = null;
  }
  if (previewDockTermResize) {
    try { previewDockTermResize.disconnect(); } catch (e) { /* ignore */ }
    previewDockTermResize = null;
  }
  if (previewDockTermInstance) {
    try { previewDockTermInstance.dispose(); } catch (e) { /* ignore */ }
    previewDockTermInstance = null;
  }
}

function previewDockTerminalSendRaw(term, data) {
  if (!previewDockTermWs || previewDockTermWs.readyState !== 1) return false;
  try {
    previewDockTermWs.send(JSON.stringify({ type: 'input', data }));
    return true;
  } catch (e) {
    return false;
  }
}

function previewDockTerminalSwitch(id) {
  if (!previewDockTermTabs.some(t => t.id === id)) return;
  previewDockTermActive = id;
  previewDockTerminalStop();
  previewDockRenderBody();
}

function previewDockTerminalNew() {
  previewDockTermSeq += 1;
  const id = 'tab' + previewDockTermSeq;
  previewDockTermTabs.push({ id, name: '终端 ' + (previewDockTermTabs.length + 1) });
  previewDockTermActive = id;
  previewDockTerminalStop();
  previewDockRenderBody();
}

function previewDockTerminalClose(id) {
  if (previewDockTermTabs.length <= 1) return;
  const sid = state.currentSessionId;
  if (sid) {
    fetch('/api/terminal/close', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sid, tab: id }),
    }).catch(() => {});
  }
  const idx = previewDockTermTabs.findIndex(t => t.id === id);
  if (idx < 0) return;
  previewDockTermTabs.splice(idx, 1);
  if (previewDockTermActive === id) {
    previewDockTermActive = previewDockTermTabs[Math.max(0, idx - 1)].id;
  }
  previewDockTerminalStop();
  previewDockRenderBody();
}

function previewDockTerminalAttach(keepReconnectAttempts = false) {
  const el = $('#pd-term-xterm');
  if (!el) return;
  previewDockTerminalStop(keepReconnectAttempts);
  const termGen = previewDockTermGeneration;
  if (typeof Terminal !== 'function') {
    el.textContent = '当前浏览器未加载终端组件';
    previewDockTerminalSetStatus('终端组件不可用');
    return;
  }
  const term = new Terminal({
    cursorBlink: true,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    fontSize: 13,
    lineHeight: 1.25,
    scrollback: 3000,
    theme: {
      background: '#0d1117', foreground: '#d8dee9', cursor: '#d8dee9',
      selectionBackground: '#3a4a5a', black: '#1b1f27', red: '#e06c75',
      green: '#98c379', yellow: '#e5c07b', blue: '#61afef',
      magenta: '#c678dd', cyan: '#56b6c2', white: '#d8dee9',
    },
  });
  previewDockTermInstance = term;
  window.__omniTerminal = term;
  term.open(el);
  term.focus();

  const sid = state.currentSessionId;
  if (!sid) {
    term.writeln('请先打开一个会话');
    previewDockTerminalSetStatus('未选择会话');
    return;
  }
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/api/terminal/live?session_id=${encodeURIComponent(sid)}&tab=${encodeURIComponent(previewDockTermActive)}`);
  previewDockTermWs = ws;
  ws.onopen = () => {
    previewDockTermReconnectAttempts = 0;
    previewDockTerminalSetStatus('已连接');
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== 'string') return;
    try {
      const m = JSON.parse(ev.data);
      if (m && m.type === 'ready') {
        previewDockTerminalSetStatus('已连接');
        return;
      }
      if (m && m.type === 'error') {
        previewDockTerminalSetStatus(m.message || '终端启动失败');
        return;
      }
    } catch (e) { /* 普通 PTY 输出，不是 JSON */ }
    term.write(ev.data);
  };
  ws.onerror = () => previewDockTerminalSetStatus('终端连接失败');
  ws.onclose = () => {
    if (previewDockTermWs !== ws) return;
    previewDockTermWs = null;
    // 终端面板还在、会话还在时自动重连；避免服务重启/切工作区时停在“已断开”。
    if (termGen !== previewDockTermGeneration) return;
    if (previewDockView === 'terminal' && previewDockIsOpen() && state.currentSessionId
        && previewDockTermReconnectAttempts < 5) {
      previewDockTerminalSetStatus('连接断开，正在重连…');
      const delay = 350 * (previewDockTermReconnectAttempts + 1);
      previewDockTermReconnectAttempts += 1;
      previewDockTermReconnectTimer = setTimeout(() => {
        previewDockTermReconnectTimer = null;
        if (previewDockView === 'terminal' && previewDockIsOpen() && state.currentSessionId) {
          previewDockTerminalAttach(true);
        }
      }, delay);
    } else {
      previewDockTerminalSetStatus('终端连接已断开');
    }
  };

  // 终端本身就是用户主动打开、主动输入的；不再每次首次输入弹一次确认框。
  term.onData((data) => {
    previewDockTerminalSendRaw(term, data);
  });
  term.onResize(({ cols, rows }) => {
    if (previewDockTermWs && previewDockTermWs.readyState === 1) {
      try { previewDockTermWs.send(JSON.stringify({ type: 'resize', cols, rows })); } catch (e) { /* ignore */ }
    }
  });

  const fit = () => {
    if (!previewDockTermInstance) return;
    const r = el.getBoundingClientRect();
    const cols = Math.max(20, Math.floor((r.width - 16) / 7.8));
    const rows = Math.max(5, Math.floor((r.height - 8) / 17));
    if (cols !== term.cols || rows !== term.rows) term.resize(cols, rows);
  };
  previewDockTermResize = new ResizeObserver(fit);
  previewDockTermResize.observe(el);
  setTimeout(fit, 30);
}

function previewDockBrowserBody() {
  return `<div class="pd-tool">
    ${previewDockToolHead('浏览器')}
    <form class="pd-browser-form" id="pd-browser-form">
      <div class="pd-browser-url-row">
        <input id="pd-browser-url" type="text" inputmode="url" autocomplete="off" spellcheck="false"
               placeholder="www.example.com" value="${escapeAttr(previewDockBrowserUrl)}">
        <button type="submit" class="btn-sm btn-accent">打开</button>
      </div>
      <div class="pd-browser-actions">
        <button type="button" class="pd-browser-action" data-pd-browser-back title="后退">←</button>
        <button type="button" class="pd-browser-action" data-pd-browser-reload title="刷新">↻</button>
        <span class="pd-browser-sep"></span>
        <button type="button" class="pd-browser-action" data-pd-browser-shot title="截图">截图</button>
        <button type="button" class="pd-browser-action" data-pd-browser-upload title="上传文件到页面">上传</button>
        <button type="button" class="pd-browser-action" data-pd-browser-paste title="粘贴到页面">粘贴</button>
        <button type="button" class="pd-browser-action" data-pd-browser-copy title="复制页面文本">复制文本</button>
        <input id="pd-browser-file" type="file" style="display:none">
      </div>
    </form>
    <div class="pd-browser-live-wrap">
      <canvas id="pd-browser-canvas" width="1280" height="800" tabindex="0"
              aria-label="网页实时画面，可点击和输入"></canvas>
      <div class="pd-browser-status${previewDockBrowserStatus ? '' : ' hidden'}" id="pd-browser-status">${escapeHtml(previewDockBrowserStatus)}</div>
    </div>
  </div>`;
}

function previewDockBrowserCoords(ev) {
  const c = $('#pd-browser-canvas');
  if (!c) return { x: 0, y: 0 };
  const r = c.getBoundingClientRect();
  const sx = previewDockBrowserViewport.width / Math.max(1, r.width);
  const sy = previewDockBrowserViewport.height / Math.max(1, r.height);
  return { x: (ev.clientX - r.left) * sx, y: (ev.clientY - r.top) * sy };
}

function previewDockBrowserSend(msg) {
  if (previewDockBrowserWs && previewDockBrowserWs.readyState === 1) {
    try { previewDockBrowserWs.send(JSON.stringify(msg)); } catch (e) { /* ignore */ }
  }
}

function previewDockBrowserSetStatus(text) {
  previewDockBrowserStatus = text;
  const el = $('#pd-browser-status');
  if (el) {
    el.textContent = text || '';
    el.classList.toggle('hidden', !text);
  }
}

function previewDockBrowserDrawFrame(data) {
  const c = /** @type {HTMLCanvasElement|null} */ ($('#pd-browser-canvas'));
  if (!c) return;
  const blob = new Blob([data], { type: 'image/jpeg' });
  const url = URL.createObjectURL(blob);
  const img = new Image();
  img.onload = () => {
    try {
      c.width = img.width;
      c.height = img.height;
      const ctx = c.getContext('2d');
      if (ctx) ctx.drawImage(img, 0, 0);
    } finally {
      URL.revokeObjectURL(url);
    }
  };
  img.src = url;
}

function previewDockBrowserLiveStop() {
  if (previewDockBrowserReconnectTimer) {
    clearTimeout(previewDockBrowserReconnectTimer);
    previewDockBrowserReconnectTimer = null;
  }
  previewDockBrowserReconnectAttempts = 0;
  if (previewDockBrowserWs) {
    try { previewDockBrowserWs.close(); } catch (e) { /* ignore */ }
    previewDockBrowserWs = null;
  }
}

function previewDockBrowserLiveStart() {
  previewDockBrowserLiveStop();
  const sid = state.currentSessionId;
  if (!sid || !/^https?:$/.test(location.protocol)) return;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/api/browser/live?session_id=${encodeURIComponent(sid)}`);
  previewDockBrowserWs = ws;
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    previewDockBrowserReconnectAttempts = 0;
    previewDockBrowserSetStatus('已连接，可以点击和输入');
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      try {
        const m = JSON.parse(ev.data);
        if (m.type === 'ready') {
          previewDockBrowserViewport = { width: m.width || 1440, height: m.height || 900 };
          previewDockBrowserSetStatus('已连接，可以点击和输入');
          if (previewDockBrowserUrl) {
            previewDockBrowserSend({ type: 'navigate', url: previewDockBrowserUrl });
          }
        } else if (m.type === 'url') {
          previewDockBrowserUrl = m.url || '';
          try {
            if (sid && previewDockBrowserUrl) {
              localStorage.setItem(PREVIEW_DOCK_BROWSER_URL_PREFIX + sid, previewDockBrowserUrl);
            }
          } catch (e) { /* ignore */ }
          const u = /** @type {HTMLInputElement|null} */ ($('#pd-browser-url'));
          if (u) u.value = previewDockBrowserUrl;
        } else if (m.type === 'download') {
          if (m.state === 'completed' && typeof showToast === 'function') {
            showToast('已下载: ' + (m.filename || '文件') + '（工作区/downloads）', 'success');
          }
        } else if (m.type === 'clipboard') {
          previewDockBrowserClipboard(m.text || '');
        } else if (m.type === 'error') {
          previewDockBrowserSetStatus(m.message || '实时浏览器启动失败');
        }
      } catch (e) { /* ignore */ }
      return;
    }
    previewDockBrowserDrawFrame(ev.data);
  };
  ws.onerror = () => previewDockBrowserSetStatus('实时连接失败');
  ws.onclose = () => {
    if (previewDockBrowserWs !== ws) return;
    previewDockBrowserWs = null;
    const canRetry = previewDockView === 'browser' && previewDockIsOpen()
      && !document.hidden && previewDockBrowserReconnectAttempts < 5;
    if (!canRetry) {
      previewDockBrowserSetStatus('实时连接已断开，重新打开地址可恢复');
      return;
    }
    previewDockBrowserReconnectAttempts += 1;
    previewDockBrowserSetStatus('实时连接已断开，正在重连…');
    const delay = Math.min(5000, 500 * previewDockBrowserReconnectAttempts);
    previewDockBrowserReconnectTimer = setTimeout(() => {
      previewDockBrowserReconnectTimer = null;
      if (previewDockView === 'browser' && previewDockIsOpen() && !previewDockBrowserWs) {
        previewDockBrowserLiveStart();
      }
    }, delay);
  };
}

async function previewDockBrowserUpload() {
  const input = /** @type {HTMLInputElement|null} */ ($('#pd-browser-file'));
  const sid = state.currentSessionId;
  if (!input || !input.files || !input.files.length || !sid) return;
  const file = input.files[0];
  const fd = new FormData();
  fd.append('files', file);
  previewDockBrowserSetStatus('正在上传 ' + file.name + '…');
  try {
    const res = await fetch(`/api/files/upload?session_id=${encodeURIComponent(sid)}`, {
      method: 'POST', body: fd,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || '上传失败');
    const item = (data.uploaded || [])[0];
    if (!item) throw new Error((data.errors || [])[0] || '上传失败');
    previewDockBrowserSend({ type: 'upload', path: item.path });
    previewDockBrowserSetStatus('已上传 ' + item.filename + '，已填入页面文件框');
    showToast('已上传 ' + item.filename, 'success');
  } catch (e) {
    previewDockBrowserSetStatus('上传失败: ' + (e.message || e));
  } finally {
    input.value = '';
  }
}

async function previewDockBrowserClipboard(text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    previewDockBrowserSetStatus('已复制页面文本 ' + text.length + ' 个字符');
    if (typeof showToast === 'function') showToast('页面文本已复制', 'success');
  } catch (e) {
    previewDockBrowserSetStatus('复制失败: ' + (e.message || e));
  }
}

async function previewDockBrowserPaste() {
  if (!navigator.clipboard || !navigator.clipboard.readText) {
    previewDockBrowserSetStatus('当前浏览器不支持读取剪贴板');
    return;
  }
  try {
    const text = await navigator.clipboard.readText();
    if (text) {
      previewDockBrowserSend({ type: 'text', text });
      previewDockBrowserSetStatus('已粘贴 ' + text.length + ' 个字符');
    }
  } catch (e) {
    previewDockBrowserSetStatus('粘贴失败: ' + (e.message || e));
  }
}

function previewDockBrowserAttachInput() {
  const c = /** @type {HTMLCanvasElement|null} */ ($('#pd-browser-canvas'));
  if (!c || c.dataset.pdBound) return;
  c.dataset.pdBound = '1';
  const fileInput = /** @type {HTMLInputElement|null} */ ($('#pd-browser-file'));
  if (fileInput) fileInput.addEventListener('change', () => previewDockBrowserUpload());
  c.addEventListener('click', (ev) => {
    c.focus();
    const p = previewDockBrowserCoords(ev);
    previewDockBrowserSend({ type: 'mouse', event: 'click', x: p.x, y: p.y, button: 'left', clickCount: 1 });
  });
  c.addEventListener('mousemove', (ev) => {
    const now = Date.now();
    if (now - previewDockBrowserMoveAt < 50) return;
    previewDockBrowserMoveAt = now;
    const p = previewDockBrowserCoords(ev);
    previewDockBrowserSend({ type: 'mouse', event: 'move', x: p.x, y: p.y });
  });
  c.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    const p = previewDockBrowserCoords(ev);
    previewDockBrowserSend({ type: 'wheel', x: p.x, y: p.y, deltaX: ev.deltaX, deltaY: ev.deltaY });
  }, { passive: false });
  c.addEventListener('contextmenu', (ev) => ev.preventDefault());
  let composing = false;
  c.addEventListener('compositionstart', () => { composing = true; });
  c.addEventListener('compositionend', (ev) => {
    composing = false;
    if (ev.data) previewDockBrowserSend({ type: 'text', text: ev.data });
  });
  let touchMoved = false;
  let touchLastY = 0;
  c.addEventListener('touchstart', (ev) => {
    c.focus();
    touchMoved = false;
    touchLastY = ev.touches[0] ? ev.touches[0].clientY : 0;
    ev.preventDefault();
  }, { passive: false });
  c.addEventListener('touchmove', (ev) => {
    if (!ev.touches[0]) return;
    touchMoved = true;
    const y = ev.touches[0].clientY;
    const dy = y - touchLastY;
    touchLastY = y;
    const p = previewDockBrowserCoords(ev.touches[0]);
    previewDockBrowserSend({ type: 'wheel', x: p.x, y: p.y, deltaX: 0, deltaY: -dy * 2 });
    ev.preventDefault();
  }, { passive: false });
  c.addEventListener('touchend', (ev) => {
    if (!touchMoved) {
      const t = ev.changedTouches[0];
      if (t) {
        const p = previewDockBrowserCoords(t);
        previewDockBrowserSend({ type: 'mouse', event: 'click', x: p.x, y: p.y, button: 'left', clickCount: 1 });
      }
    }
    ev.preventDefault();
  }, { passive: false });
  c.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'v') {
      ev.preventDefault();
      previewDockBrowserPaste();
      return;
    }
    if (ev.metaKey || ev.ctrlKey || ev.altKey || ev.isComposing || composing) return;
    if (ev.key.length === 1) {
      previewDockBrowserSend({ type: 'text', text: ev.key });
      ev.preventDefault();
      return;
    }
    const map = {
      Enter: ['Enter', 13, '\r'], Backspace: ['Backspace', 8, ''],
      Tab: ['Tab', 9, ''], Escape: ['Escape', 27, ''], Delete: ['Delete', 46, ''],
      ArrowLeft: ['ArrowLeft', 37, ''], ArrowUp: ['ArrowUp', 38, ''],
      ArrowRight: ['ArrowRight', 39, ''], ArrowDown: ['ArrowDown', 40, ''],
      Home: ['Home', 36, ''], End: ['End', 35, ''],
    };
    const item = map[ev.key];
    if (!item) return;
    ev.preventDefault();
    previewDockBrowserSend({ type: 'key', action: 'down', key: item[0], code: item[0], vk: item[1], text: item[2] });
    previewDockBrowserSend({ type: 'key', action: 'up', key: item[0], code: item[0], vk: item[1] });
  });
}

function previewDockBrowserOpen() {
  const input = /** @type {HTMLInputElement|null} */ ($('#pd-browser-url'));
  if (!input) return;
  let url = input.value.trim();
  const sid = state.currentSessionId;
  if (!url || !sid) { if (!sid) showToast('请先打开一个会话', 'info'); return; }
  if (!/^https?:\/\//i.test(url)) url = 'https://' + url;
  previewDockBrowserUrl = url;
  if (previewDockBrowserWs && previewDockBrowserWs.readyState === 1) {
    previewDockBrowserSetStatus('正在打开…');
    previewDockBrowserSend({ type: 'navigate', url });
    return;
  }
  previewDockBrowserSetStatus('正在打开…');
  API.post('/api/browser/open', { session_id: sid, url }).then((r) => {
    if (previewDockView !== 'browser' || state.currentSessionId !== sid || !previewDockIsOpen()) return;
    previewDockBrowserUrl = r.url || url;
    previewDockRenderBody();
    previewDockBrowserLiveStart();
  }).catch((e) => {
    const msg = e.message || String(e);
    previewDockBrowserSetStatus('[打开失败] ' + msg +
      (msg.indexOf('白名单') >= 0 ? '，请到「设置 → 应用联网」添加域名' : ''));
  });
}

async function previewDockBrowserScreenshot() {
  const sid = state.currentSessionId;
  if (!sid) { showToast('请先打开一个会话', 'info'); return; }
  try {
    const r = await API.post('/api/browser/screenshot', { session_id: sid });
    showToast('截图已保存: ' + (r.name || ''), 'success');
  } catch (e) {
    showToast('截图失败: ' + (e.message || e), 'error');
  }
}

function previewDockMoreAction(action) {
  if (action === 'workspace' || action === 'terminal' || action === 'browser') {
    previewDockHomeAction(action);
    return;
  }
  if (action === 'appnet') {
    previewDockHide(previewDockRoot());
    if (typeof openSettingsHub === 'function') openSettingsHub('appnet');
    return;
  }
  if (action === 'secrets') {
    previewDockHide(previewDockRoot());
    if (typeof mcpSecretOpen === 'function') mcpSecretOpen();
    return;
  }
  if (action === 'settings') {
    previewDockHide(previewDockRoot());
    if (typeof openSettingsHub === 'function') openSettingsHub('general');
  }
}

function previewDockHomeAction(action) {
  previewDockBrowserLiveStop();
  previewDockTerminalStop();
  if (action === 'more') {
    previewDockView = 'tools';
    previewDockRenderBody();
    return;
  }
  if (action === 'workspace') {
    previewDockView = 'workspace';
    previewDockRenderBody();
    previewDockLoadWorkspace();
    return;
  }
  if (action === 'terminal') {
    previewDockView = 'terminal';
    previewDockRenderBody();
    setTimeout(() => { if (previewDockTermInstance) previewDockTermInstance.focus(); }, 0);
    return;
  }
  if (action === 'browser') {
    previewDockView = 'browser';
    previewDockRenderBody();
    if (previewDockBrowserUrl) previewDockBrowserLiveStart();
  }
}

function previewDockWorkspaceBody() {
  if (previewDockWorkspaceLoading) {
    return `<div class="pd-tool">${previewDockToolHead('工作区文件', '当前工作区')}<div class="pd-ws-empty">正在加载工作区文件…</div></div>`;
  }
  const files = previewDockWorkspaceFiles || [];
  if (!files.length) {
    return `<div class="pd-tool">${previewDockToolHead('工作区文件', '当前工作区')}<div class="pd-ws-empty">当前工作区还没有产出文件。<br>让模型生成一个页面/文档后，会出现在这里。</div></div>`;
  }
  const rows = files.map(f => {
    const meta = [String(f.ext || '').toUpperCase(),
                  f.source === 'upload' ? '上传' : '生成'].filter(Boolean).join(' · ');
    return `<div class="pd-ws-file" data-pd-path="${escapeAttr(f.path)}" data-pd-name="${escapeAttr(f.name)}" title="${escapeAttr(f.name)}">
      <span>${previewDockIcon(f.name)}</span>
      <span class="pd-ws-name">${escapeHtml(f.name)}</span>
      <span class="pd-ws-meta">${escapeHtml(meta)}</span>
    </div>`;
  }).join('');
  return `<div class="pd-tool">
    ${previewDockToolHead('工作区文件', '当前工作区')}
    <div class="pd-workspace"><div class="pd-ws-head"><span>${files.length} 个文件</span></div>${rows}</div>
  </div>`;
}

async function previewDockLoadWorkspace() {
  const _cur = (Array.isArray(state.sessions) ? state.sessions : [])
    .find(x => x.id === state.currentSessionId);
  const wid = (_cur && _cur.workspace_id) || state.currentWorkspaceId || state.currentSessionId;
  previewDockWorkspaceLoading = true;
  previewDockWorkspaceFiles = [];
  if (previewDockActive) previewDockRenderBody();
  if (!wid) {
    previewDockWorkspaceLoading = false;
    if (!previewDockActive) previewDockRenderBody();
    return;
  }
  try {
    const data = await API.get('/api/files/library?workspace_id=' + encodeURIComponent(wid));
    previewDockWorkspaceFiles = (data && data.files) || [];
  } catch (e) {
    previewDockWorkspaceFiles = [];
  } finally {
    previewDockWorkspaceLoading = false;
    if (!previewDockActive) previewDockRenderBody();
  }
}

function previewDockToggleFullscreen() {
  const root = previewDockRoot();
  if (!root) return;
  previewDockFullscreen = !previewDockFullscreen;
  // 进全屏时收起模型切换浮层：它 z-index 很高，不能让它压在预览上
  if (previewDockFullscreen && typeof closeModelMenu === 'function') closeModelMenu();
  root.classList.toggle('pd-fullscreen', previewDockFullscreen);
  const resizer = $('#preview-dock-resizer');
  if (resizer) resizer.classList.toggle('hidden', previewDockFullscreen);
  previewDockSyncHeader();
  const btn = $('#preview-dock-fullscreen');
  if (btn) {
    btn.title = previewDockFullscreen ? '退出全屏' : '全屏预览';
    btn.setAttribute('aria-label', btn.title);
  }
  previewDockAfterLayout();
}

function previewDockExitFullscreen() {
  if (!previewDockFullscreen) return;
  previewDockFullscreen = false;
  const root = previewDockRoot();
  if (root) root.classList.remove('pd-fullscreen');
  const resizer = $('#preview-dock-resizer');
  if (resizer && previewDockIsOpen(root)) resizer.classList.remove('hidden');
  previewDockSyncHeader();
  const btn = $('#preview-dock-fullscreen');
  if (btn) {
    btn.title = '全屏预览';
    btn.setAttribute('aria-label', '全屏预览');
  }
}

/** 生成开始/结束时暂停或恢复右侧 iframe 预览，避免抢主线程。 */
/** 本轮有文件被新增/改写：若该文件正开在预览坞里，重新拉一次内容。
 *  覆盖写不会换路径，预览 iframe 不会自己知道文件变了；不重拉就会一直
 *  显示旧版本（用户以为“改了但没效果”）。 */
function previewDockOnFilesChanged(files) {
  const list = Array.isArray(files) ? files : [];
  if (!list.length || !previewDockTabs.length) return;
  let touched = false;
  list.forEach(f => {
    if (!f || !f.path) return;
    const tab = previewDockTabs.find(t => t.path === f.path);
    if (!tab) return;
    tab.data = null;
    tab.error = '';
    touched = true;
    if (tab.path === previewDockActive) previewDockLoad(tab);
  });
  if (touched && previewDockTabs.some(t => t.path === previewDockActive && !t.data)) {
    previewDockApplyStreaming();
  }
}

function previewDockSetStreaming(active) {
  previewDockStreaming = !!active;
  previewDockApplyStreaming();
}

function previewDockApplyStreaming() {
  const root = previewDockRoot();
  if (!root) return;
  const body = $('#preview-dock-body');
  const frames = body ? body.querySelectorAll('iframe') : [];
  const hasFrame = frames.length > 0;
  root.classList.toggle('pd-streaming', previewDockStreaming);

  // display:none 只能停绘制，停不掉 iframe 里的 requestAnimationFrame/WebGL 循环。
  // 生成期间直接把 src 换成 about:blank，真正把预览页的 JS 卸载掉；生成结束再恢复。
  frames.forEach(frame => {
    if (previewDockStreaming) {
      if (!frame.dataset.pdSrc) {
        const src = frame.getAttribute('src') || '';
        if (src && src !== 'about:blank') frame.dataset.pdSrc = src;
      }
      if (frame.getAttribute('src') !== 'about:blank') frame.src = 'about:blank';
    } else if (frame.dataset.pdSrc) {
      const src = frame.dataset.pdSrc;
      delete frame.dataset.pdSrc;
      frame.src = src;
    }
  });

  const paused = $('#preview-dock-paused');
  if (paused) paused.classList.toggle('hidden', !(previewDockStreaming && hasFrame));
}

// ===== 文档在线查看：按需加载本地组件 =====
// 不把 2.7MB 的解析器塞进首屏；只有真的打开 docx/xlsx/pptx 才加载。
// 组件全部同源本地文件，不把用户文档上传到 WPS/Office 在线预览。
const PREVIEW_OFFICE_VENDOR = {
  mammoth: { global: 'mammoth', src: '/static/vendor/mammoth/mammoth.browser.js' },
  xlsx: { global: 'XLSX', src: '/static/vendor/sheetjs/xlsx.full.min.js' },
  pptx: { global: 'pptxPreview', src: '/static/vendor/pptx-preview/pptx-preview.umd.js' },
};
let previewDockVendorPromises = {};

function previewDockEnsureVendor(kind) {
  const spec = PREVIEW_OFFICE_VENDOR[kind];
  if (!spec) return Promise.reject(new Error('未知预览组件'));
  if (window[spec.global]) return Promise.resolve(window[spec.global]);
  if (previewDockVendorPromises[kind]) return previewDockVendorPromises[kind];
  previewDockVendorPromises[kind] = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = spec.src;
    s.async = true;
    s.onload = () => window[spec.global]
      ? resolve(window[spec.global])
      : reject(new Error('预览组件加载后未初始化'));
    s.onerror = () => reject(new Error('预览组件加载失败'));
    document.head.appendChild(s);
  }).catch((e) => {
    delete previewDockVendorPromises[kind];
    throw e;
  });
  return previewDockVendorPromises[kind];
}

function previewDockOfficeBytes(path) {
  return fetch('/api/files/download?path=' + encodeURIComponent(path),
               { credentials: 'same-origin' })
    .then((res) => {
      if (!res.ok) throw new Error('文件读取失败 HTTP ' + res.status);
      return res.arrayBuffer();
    });
}

function previewDockSanitizeDocxHtml(html) {
  // Mammoth 只输出文档内容，但文档里的超链接/图片属性仍不可全信。
  // 用 DOM 白名单式清理，避免把 docx 里的脚本带进主站源。
  const doc = new DOMParser().parseFromString(String(html || ''), 'text/html');
  doc.querySelectorAll('script,style,iframe,object,embed,link,meta,base,form,input,button,textarea,select')
    .forEach((el) => el.remove());
  doc.querySelectorAll('*').forEach((el) => {
    Array.from(el.attributes).forEach((attr) => {
      const n = attr.name.toLowerCase();
      const v = String(attr.value || '');
      if (n.startsWith('on') || n === 'srcset' || n === 'formaction') {
        el.removeAttribute(attr.name);
      } else if ((n === 'href' || n === 'src')
                 && !/^(https?:|mailto:|#|data:image\/(png|jpe?g|gif|webp|bmp|x-icon);)/i.test(v)) {
        el.removeAttribute(attr.name);
      }
    });
    if (el.tagName === 'A') {
      el.setAttribute('target', '_blank');
      el.setAttribute('rel', 'noopener noreferrer');
    }
  });
  return doc.body.innerHTML;
}

function previewDockDocxImage(image) {
  // 图片编码成 data URI，预览不产生额外文件请求，也不把文档发到第三方。
  return image.read('base64').then((b64) => ({
    src: 'data:' + (image.contentType || 'image/png') + ';base64,' + b64,
  }));
}

async function previewDockRenderDocx(host, data, path) {
  const mammoth = await previewDockEnsureVendor('mammoth');
  const buf = await previewDockOfficeBytes(path);
  const result = await mammoth.convertToHtml({ arrayBuffer: buf }, {
    convertImage: mammoth.images.imgElement(previewDockDocxImage),
  });
  if (!host.isConnected) return;
  host.innerHTML = `<article class="pd-docx-page">${previewDockSanitizeDocxHtml(result.value)}</article>`;
}

function previewDockXlsxCellText(v) {
  if (v === null || v === undefined) return '';
  return String(v);
}

async function previewDockRenderXlsx(host, data, path) {
  const XLSX = await previewDockEnsureVendor('xlsx');
  const buf = await previewDockOfficeBytes(path);
  const wb = XLSX.read(new Uint8Array(buf), { type: 'array', cellDates: true });
  const names = (wb.SheetNames || []).slice(0, 24);
  if (!names.length) throw new Error('工作簿没有工作表');
  if (!host.isConnected) return;
  host.innerHTML = `<div class="pd-xlsx-view">
    <div class="pd-xlsx-tabs" role="tablist"></div>
    <div class="pd-xlsx-meta preview-meta"></div>
    <div class="pd-xlsx-scroll"></div>
  </div>`;
  const tabs = host.querySelector('.pd-xlsx-tabs');
  const meta = host.querySelector('.pd-xlsx-meta');
  const scroll = host.querySelector('.pd-xlsx-scroll');
  let active = names[0];

  const renderSheet = (name) => {
    active = name;
    const ws = wb.Sheets[name] || {};
    const range = XLSX.utils.decode_range(ws['!ref'] || 'A1');
    const maxRows = Math.min(range.e.r + 1, 500);
    const maxCols = Math.min(range.e.c + 1, 40);
    const raw = XLSX.utils.sheet_to_json(ws, {
      header: 1, raw: false, defval: '', blankrows: true,
    });
    const rows = (raw || []).slice(0, maxRows);
    const colLetters = [];
    for (let c = 0; c < maxCols; c += 1) colLetters.push(XLSX.utils.encode_col(c));
    const head = `<tr><th class="pd-xlsx-rowhead"></th>${colLetters.map(
      (x) => `<th>${x}</th>`).join('')}</tr>`;
    const body = rows.map((r, ri) => {
      const cells = [];
      for (let c = 0; c < maxCols; c += 1) {
        cells.push(`<td title="${escapeAttr(previewDockXlsxCellText(r && r[c]))}">${escapeHtml(
          previewDockXlsxCellText(r && r[c]))}</td>`);
      }
      return `<tr><th class="pd-xlsx-rowhead">${ri + 1}</th>${cells.join('')}</tr>`;
    }).join('');
    scroll.innerHTML = `<table class="pd-xlsx-table"><thead>${head}</thead><tbody>${body}</tbody></table>`;
    const truncated = range.e.r + 1 > maxRows || range.e.c + 1 > maxCols;
    meta.textContent = `${range.e.r + 1} 行 × ${range.e.c + 1} 列`
      + (truncated ? ` · 仅显示前 ${maxRows} 行 × ${maxCols} 列` : '');
    tabs.querySelectorAll('[data-pd-sheet]').forEach((b) => {
      b.classList.toggle('active', b.dataset.pdSheet === name);
    });
  };

  names.forEach((name) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'pd-xlsx-tab';
    b.dataset.pdSheet = name;
    b.textContent = name;
    b.addEventListener('click', () => renderSheet(name));
    tabs.appendChild(b);
  });
  renderSheet(active);
}

async function previewDockRenderPptx(host, data, path) {
  const pptx = await previewDockEnsureVendor('pptx');
  const buf = await previewDockOfficeBytes(path);
  if (!host.isConnected) return;
  const width = Math.max(480, Math.min(1080, Math.round(host.clientWidth || 900)));
  const height = Math.max(270, Math.round(width * 9 / 16));
  host.innerHTML = '<div class="pd-pptx-stage"></div>';
  const stage = host.querySelector('.pd-pptx-stage');
  const viewer = pptx.init(stage, { width, height });
  await viewer.preview(buf);
}

function previewDockOfficeFallback(data, reason) {
  const notice = `<div class="pd-office-notice">在线组件未能渲染${reason ? '（' + escapeHtml(String(reason)) + '）' : ''}，以下是服务端摘要。</div>`;
  if (data.type === 'docx') {
    return notice + `<article class="pd-docx-page pd-docx-fallback"><pre class="preview-code">${escapeHtml(
      data.fallback_text || '')}</pre></article>`;
  }
  if (data.type === 'xlsx') {
    const sheets = data.fallback_sheets || [];
    const html = sheets.map((sh) => {
      const rows = (sh.rows || []).map((r) => `<tr>${r.map(
        (c) => `<td>${escapeHtml(String(c))}</td>`).join('')}</tr>`).join('');
      return `<section class="pd-xlsx-sheet"><h4>${escapeHtml(sh.name || 'Sheet')}</h4>
        <div class="pd-table-scroll"><table class="pd-data-table">${rows}</table></div></section>`;
    }).join('');
    return notice + (html || `<p class="preview-meta">${escapeHtml(data.fallback_hint || '没有可显示的数据')}</p>`);
  }
  if (data.type === 'pptx') {
    const slides = data.fallback_slides || [];
    const html = slides.map((sl, i) => `<section class="pd-slide"><h4>${i + 1}. ${escapeHtml(
      sl.title || '未命名页')}</h4><pre class="pd-slide-text">${escapeHtml(sl.text || '')}</pre></section>`).join('');
    return notice + (html || `<p class="preview-meta">${escapeHtml(data.fallback_hint || '没有可显示的文字')}</p>`);
  }
  return notice;
}

async function renderOfficePreview(host, data, path, filename) {
  if (!host) return;
  try {
    if (data.type === 'docx') await previewDockRenderDocx(host, data, path);
    else if (data.type === 'xlsx') await previewDockRenderXlsx(host, data, path);
    else if (data.type === 'pptx') await previewDockRenderPptx(host, data, path);
    else throw new Error('不支持的文档类型');
  } catch (e) {
    if (host.isConnected) host.innerHTML = previewDockOfficeFallback(data, e && e.message);
  }
}

function previewDockMountOffice(tab) {
  const host = $('#preview-dock-body .pd-office-host');
  if (!host || !tab || !tab.data) return;
  renderOfficePreview(host, tab.data, tab.path, tab.name);
}

function previewDockContent(tab) {
  const d = tab.data || {};
  const path = tab.path;
  const dl = '/api/files/download?path=' + encodeURIComponent(path);
  // 同一个路径可能被「覆盖写」更新；带时间戳防止浏览器复用旧缓存
  const bust = 'v=' + Date.now();

  if (d.type === 'html_interactive') {
    // 路径按段编码但保留 '/' 分隔，交给 artifact 路由逐段还原
    const rel = String(d.path || path).split('/').map(encodeURIComponent).join('/');
    return `<iframe src="/api/files/artifact/${rel}" class="preview-html-frame" title="${escapeAttr(tab.name)}"></iframe>`;
  }
  if (d.type === 'text') {
    return `<pre class="preview-code">${escapeHtml(d.content || '')}</pre>`;
  }
  if (d.type === 'csv_table') {
    return `<p class="preview-meta">${d.rows} 行 × ${d.cols} 列</p>
      <div class="preview-csv-scroll">${d.html || ''}</div>`;
  }
  if (d.type === 'docx' || d.type === 'xlsx' || d.type === 'pptx') {
    return `<div class="pd-office-host"><div class="pd-state">正在渲染文档…</div></div>`;
  }
  if (d.type === 'docx_text') {
    return `<span class="badge-source badge-source-generated">Word 文档</span>
      <pre class="preview-code">${escapeHtml(d.content || '')}</pre>`;
  }
  if (d.type === 'xlsx_preview') {
    return `<span class="badge-source badge-source-generated">Excel 表格</span>
      <pre class="preview-code" style="white-space:pre-wrap;">${escapeHtml(d.content || '')}</pre>
      <p class="preview-meta">提示：仅显示文本内容，完整数据请下载文件查看</p>`;
  }
  if (d.type === 'xlsx_sheets') {
    const sheets = (d.sheets || []).map(sh => {
      const rows = (sh.rows || []).map(r => `<tr>${r.map(c => `<td>${escapeHtml(String(c))}</td>`).join('')}</tr>`).join('');
      return `<section class="pd-xlsx-sheet">
        <h4>${escapeHtml(sh.name || 'Sheet')} <span class="preview-meta">${sh.total_rows || 0} 行 × ${sh.total_cols || 0} 列</span></h4>
        <div class="pd-table-scroll"><table class="pd-data-table">${rows || '<tr><td class="preview-meta">（空表）</td></tr>'}</table></div>
      </section>`;
    }).join('');
    return `<span class="badge-source badge-source-generated">Excel 表格</span>${sheets || '<p class="preview-meta">工作簿里没有可显示的工作表</p>'}`;
  }
  if (d.type === 'pptx_slides') {
    const slides = (d.slides || []).map((sl, i) => `<section class="pd-slide">
      <h4>${i + 1}. ${escapeHtml(sl.title || '未命名页')}</h4>
      <pre class="pd-slide-text">${escapeHtml(sl.text || '')}</pre>
    </section>`).join('');
    return `<span class="badge-source badge-source-generated">PPT · ${d.total || (d.slides || []).length} 页</span>${slides || '<p class="preview-meta">没有可显示的文字内容</p>'}`;
  }
  if (d.type === 'archive') {
    const rows = (d.entries || []).map(x => `<tr><td>${x.dir ? '📁' : '📄'} ${escapeHtml(x.name)}</td><td>${x.dir ? '' : formatSize(x.size || 0)}</td></tr>`).join('');
    return `<span class="badge-source badge-source-generated">压缩包 · ${d.total || 0} 项</span>
      <div class="pd-table-scroll"><table class="pd-data-table">${rows || '<tr><td>（空压缩包）</td></tr>'}</table></div>
      <p class="preview-meta">仅列出目录，完整内容请下载后解压查看</p>`;
  }
  if (d.type === 'media') {
    const src = dl + '&inline=true&' + bust;
    return `<div class="preview-media-wrap">${d.kind === 'video'
      ? `<video src="${src}" class="preview-video" controls preload="metadata"></video>`
      : `<audio src="${src}" class="preview-audio" controls preload="metadata"></audio>`}
      <p class="preview-meta">${escapeHtml(tab.name)}</p></div>`;
  }
  if (d.type === 'image') {
    return `<div class="preview-image-wrap"><img src="${dl}&inline=true&${bust}" class="preview-image" alt="${escapeAttr(tab.name)}"></div>`;
  }
  if (d.type === 'pdf') {
    return `<iframe src="${dl}&inline=true&${bust}" class="preview-pdf" title="${escapeAttr(tab.name)}"></iframe>`;
  }
  const hint = d.hint ? escapeHtml(d.hint) : '该文件类型暂不支持在线预览';
  return `<div class="preview-unsupported">
      <strong>${escapeHtml(tab.name)}</strong><br><br>
      <span style="color:var(--text-muted);font-size:var(--fs-lg);">${hint}</span><br><br>
      <a class="of-download" href="${dl}" target="_blank" rel="noopener"
         style="display:inline-flex;height:30px;padding:0 18px;">下载文件</a>
    </div>`;
}

async function previewDockLoad(tab) {
  if (!tab || tab.loading || tab.data) return;
  tab.loading = true;
  tab.error = '';
  if (previewDockActive === tab.path) previewDockRenderBody();
  try {
    const res = await fetch('/api/files/preview?path=' + encodeURIComponent(tab.path));
    if (!res.ok) {
      // 后端会带 detail（文件不存在或已被清理）；不要只给用户看裸 HTTP 404
      let msg = 'HTTP ' + res.status;
      try { const j = await res.json(); if (j && j.detail) msg = j.detail; } catch (e) { /* 非 JSON */ }
      throw new Error(msg);
    }
    tab.data = await res.json();
  } catch (e) {
    tab.error = e && e.message ? e.message : '加载失败';
  } finally {
    tab.loading = false;
    if (previewDockActive === tab.path) previewDockRender();
  }
}

function previewDockDownload() {
  const tab = previewDockTabs.find(t => t.path === previewDockActive);
  if (!tab) return;
  const a = document.createElement('a');
  a.href = '/api/files/download?path=' + encodeURIComponent(tab.path);
  a.target = '_blank';
  a.rel = 'noopener';
  a.click();
}

/** 宽度变化后让消息导航/滚动相关组件重算（它们监听 window resize）。 */
function previewDockAfterLayout() {
  requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
}

function previewDockApplyWidth() {
  const dock = previewDockRoot();
  if (!dock) return;
  if (!previewDockWidth) {
    const chat = $('#chat-area');
    const defaultWidth = Math.min(420, window.innerWidth * 0.38);
    previewDockWidth = previewDockClampWidth(defaultWidth, chat ? chat.getBoundingClientRect().width : 800);
  } else {
    const chat = $('#chat-area');
    previewDockWidth = previewDockClampWidth(previewDockWidth, chat ? chat.getBoundingClientRect().width : 800);
  }
  if (previewDockWidth > 0) {
    dock.style.setProperty('--pd-width', previewDockWidth + 'px');
  } else {
    dock.style.removeProperty('--pd-width');
  }
}

function previewDockSidebarWidth() {
  const app = $('#app');
  if (app && app.classList.contains('sidebar-collapsed')) return 0;
  const sidebar = $('#sidebar');
  if (!sidebar || getComputedStyle(sidebar).display === 'none') return 0;
  return sidebar.getBoundingClientRect().width;
}

function previewDockClampWidth(width, chatWidth) {
  const maxByChat = Math.max(PREVIEW_DOCK_MIN, Math.round(width + (chatWidth || 0) - PREVIEW_DOCK_MIN_CHAT));
  const maxByViewport = window.innerWidth - previewDockSidebarWidth() - PREVIEW_DOCK_MIN_CHAT;
  const max = Math.min(PREVIEW_DOCK_MAX, maxByChat, Math.max(PREVIEW_DOCK_MIN, maxByViewport));
  return Math.max(PREVIEW_DOCK_MIN, Math.min(Math.round(width), max));
}

function previewDockSetupResizer() {
  const resizer = $('#preview-dock-resizer');
  const dock = previewDockRoot();
  if (!resizer || !dock || resizer.dataset.bound) return;
  resizer.dataset.bound = '1';
  let drag = null;

  const onMove = (ev) => {
    if (!drag) return;
    // 拖动期间只在开始时的固定区间内取值。不要每帧再按当前聊天区宽度
    // 反算一次，否则面板与聊天区互相收紧，会出现来回抖动。
    const width = drag.startWidth + (drag.startX - ev.clientX);
    previewDockWidth = Math.max(PREVIEW_DOCK_MIN, Math.min(Math.round(width), drag.maxWidth));
    dock.style.setProperty('--pd-width', previewDockWidth + 'px');
  };
  const finish = () => {
    if (!drag) return;
    drag = null;
    document.body.classList.remove('pd-resizing');
    try { localStorage.setItem(PREVIEW_DOCK_WIDTH_KEY, String(previewDockWidth)); } catch (e) { /* ignore */ }
    previewDockAfterLayout();
  };

  resizer.addEventListener('pointerdown', (ev) => {
    if (window.matchMedia('(max-width: 900px)').matches) return;
    const chat = $('#chat-area');
    const startChat = chat ? chat.getBoundingClientRect().width : 800;
    const maxByChat = Math.max(PREVIEW_DOCK_MIN, Math.round(dock.getBoundingClientRect().width + startChat - PREVIEW_DOCK_MIN_CHAT));
    const maxByViewport = Math.max(PREVIEW_DOCK_MIN, window.innerWidth - previewDockSidebarWidth() - PREVIEW_DOCK_MIN_CHAT);
    drag = {
      startX: ev.clientX,
      startWidth: dock.getBoundingClientRect().width,
      maxWidth: Math.min(PREVIEW_DOCK_MAX, maxByChat, maxByViewport),
    };
    ev.preventDefault();
    try { resizer.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    document.body.classList.add('pd-resizing');
  });
  resizer.addEventListener('pointermove', onMove);
  resizer.addEventListener('pointerup', finish);
  resizer.addEventListener('pointercancel', finish);
  resizer.addEventListener('dblclick', () => {
    const chat = $('#chat-area');
    previewDockWidth = previewDockClampWidth(420, chat ? chat.getBoundingClientRect().width : 800);
    previewDockApplyWidth();
    try { localStorage.setItem(PREVIEW_DOCK_WIDTH_KEY, String(previewDockWidth)); } catch (e) { /* ignore */ }
    previewDockAfterLayout();
  });
  resizer.addEventListener('keydown', (ev) => {
    if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
    ev.preventDefault();
    const chat = $('#chat-area');
    const base = previewDockWidth || dock.getBoundingClientRect().width;
    previewDockWidth = previewDockClampWidth(
      base + (ev.key === 'ArrowLeft' ? 20 : -20), chat ? chat.getBoundingClientRect().width : 800);
    previewDockApplyWidth();
    try { localStorage.setItem(PREVIEW_DOCK_WIDTH_KEY, String(previewDockWidth)); } catch (e) { /* ignore */ }
    previewDockAfterLayout();
  });

  window.addEventListener('resize', () => {
    if (!previewDockWidth || !previewDockIsOpen(dock)) return;
    const chat = $('#chat-area');
    previewDockWidth = previewDockClampWidth(
      previewDockWidth, chat ? chat.getBoundingClientRect().width : 800);
    previewDockApplyWidth();
  });
}

function previewDockAfterSidebarChange() {
  const dock = previewDockRoot();
  if (!dock || !previewDockIsOpen(dock)) return;
  const chat = $('#chat-area');
  previewDockWidth = previewDockClampWidth(previewDockWidth, chat ? chat.getBoundingClientRect().width : 540);
  previewDockApplyWidth();
  previewDockAfterLayout();
}

function previewDockInit() {
  const tabsBox = $('#preview-dock-tabs');
  const bodyBox = $('#preview-dock-body');
  const dlBtn = $('#preview-dock-download');
  const closeBtn = $('#preview-dock-close');
  const fullBtn = $('#preview-dock-fullscreen');
  const backBtn = $('#preview-dock-back');
  const toggleBtn = $('#btn-toggle-sidepanel');

  try {
    const saved = parseInt(localStorage.getItem(PREVIEW_DOCK_WIDTH_KEY) || '0', 10);
    if (saved > 0) previewDockWidth = Math.max(PREVIEW_DOCK_MIN, Math.min(PREVIEW_DOCK_MAX, saved));
  } catch (e) { /* ignore */ }
  previewDockSetupResizer();
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && previewDockView === 'browser' && previewDockIsOpen()
        && !previewDockBrowserWs && !previewDockBrowserReconnectTimer) {
      previewDockBrowserLiveStart();
    }
  });

  if (tabsBox) {
    tabsBox.addEventListener('click', (ev) => {
      const target = /** @type {HTMLElement} */ (ev.target);
      const closeEl = target.closest('[data-pd-close]');
      if (closeEl) {
        ev.stopPropagation();
        previewDockClose(closeEl.dataset.pdClose || '');
        return;
      }
      const tabEl = target.closest('.pd-tab');
      if (tabEl) previewDockActivate(tabEl.dataset.pdPath || '');
    });
  }

  if (bodyBox) {
    bodyBox.addEventListener('click', (ev) => {
      const target = /** @type {HTMLElement} */ (ev.target);
      const moreEl = target.closest('[data-pd-more-action]');
      if (moreEl) {
        previewDockMoreAction(moreEl.dataset.pdMoreAction || '');
        return;
      }
      const actionEl = target.closest('[data-pd-action]');
      if (actionEl) {
        previewDockHomeAction(actionEl.dataset.pdAction || '');
        return;
      }
      if (target.closest('[data-pd-home]')) {
        previewDockView = 'home';
        previewDockRenderBody();
        return;
      }
      if (target.closest('[data-pd-term-new]')) {
        previewDockTerminalNew();
        return;
      }
      const termClose = target.closest('[data-pd-term-close]');
      if (termClose) {
        ev.stopPropagation();
        previewDockTerminalClose(termClose.dataset.pdTermClose || '');
        return;
      }
      const termTab = target.closest('[data-pd-term-tab]');
      if (termTab) {
        previewDockTerminalSwitch(termTab.dataset.pdTermTab || 'main');
        return;
      }
      if (target.closest('[data-pd-browser-shot]')) {
        previewDockBrowserScreenshot();
        return;
      }
      if (target.closest('[data-pd-browser-upload]')) {
        const fi = $('#pd-browser-file');
        if (fi) fi.click();
        return;
      }
      if (target.closest('[data-pd-browser-paste]')) {
        previewDockBrowserPaste();
        return;
      }
      if (target.closest('[data-pd-browser-copy]')) {
        previewDockBrowserSend({ type: 'copy' });
        previewDockBrowserSetStatus('正在读取页面文本…');
        return;
      }
      if (target.closest('[data-pd-browser-back]')) {
        previewDockBrowserSend({ type: 'back' });
        return;
      }
      if (target.closest('[data-pd-browser-reload]')) {
        previewDockBrowserSend({ type: 'reload' });
        return;
      }
      const wsRow = target.closest('.pd-ws-file');
      if (wsRow) {
        previewDockOpen(wsRow.dataset.pdPath || '', wsRow.dataset.pdName || '');
        return;
      }
      if (!target.closest('[data-pd-retry]')) return;
      const tab = previewDockTabs.find(t => t.path === previewDockActive);
      if (!tab) return;
      tab.error = '';
      tab.data = null;
      previewDockLoad(tab);
    });
    bodyBox.addEventListener('submit', (ev) => {
      const form = ev.target.closest('#pd-browser-form');
      if (!form) return;
      ev.preventDefault();
      previewDockBrowserOpen();
    });
  }

  if (dlBtn) dlBtn.addEventListener('click', previewDockDownload);
  if (closeBtn) closeBtn.addEventListener('click', previewDockCloseAll);
  if (fullBtn) fullBtn.addEventListener('click', previewDockToggleFullscreen);
  if (backBtn) backBtn.addEventListener('click', previewDockBack);
  if (toggleBtn) toggleBtn.addEventListener('click', previewDockToggle);

  // Esc 关当前标签；有弹窗开着时让弹窗先处理（别和设置面板抢 Esc）
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Escape') return;
    const root = previewDockRoot();
    if (!previewDockIsOpen(root)) return;
    if (previewDockFullscreen) { previewDockExitFullscreen(); return; }
    if (document.querySelector('.modal:not(.hidden)')) return;
    if (previewDockActive) previewDockClose(previewDockActive);
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', previewDockInit);
} else {
  previewDockInit();
}
