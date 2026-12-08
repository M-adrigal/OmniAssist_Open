/* 01-core.js
 * 核心：API 封装、全局 state、通用工具（$/$$/toast/confirm/formatSize/formatTime）、会话容器、localStorage
 *
 * 由 static/app.js 拆分而来（原第 1-283 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
const API = {
  async get(url) {
    const res = await fetch(url);
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  },
  async post(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  },
  async patch(url, body) {
    const res = await fetch(url, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  },
  async put(url, body) {
    const res = await fetch(url, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  },
  async del(url) {
    const res = await fetch(url, { method: 'DELETE' });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  },
};

const COMMANDS = [
  { command: '/help', description: '显示帮助信息', category: '通用' },
  { command: '/reset', description: '重置对话上下文', category: '对话' },
];

let state = {
  sessions: [],
  workspaces: [],
  currentWorkspaceId: null,
  draftWorkspaceId: null,
  sidebarMode: 'tree',            // tree = 单对话 + 工作区；single = 仅单对话
  sessionSort: 'recent',          // recent | title
  sessionFilterMode: 'active',    // active | all | archived
  expandedWorkspaces: {},         // { workspaceId: true }
  collapsedSidebarSections: {},   // { singles: true, workspaces: true }
  singlesExpanded: false,         // 混合视图默认只露最近 5 条单对话
  currentSessionId: null,
  isStreaming: false,
  streamingSessionId: null,
  backgroundStreamSessionId: null,
  completedBgSessions: new Set(),
  sessionContainers: {},  // { sessionId: { element: HTMLElement, stream: object|null } }
  commandMode: false,
  commandFilter: '',
  selectedCommandIdx: -1,
  currentUser: null,
  permissions: {},
  // 联网搜索开关持久化：刷新后保持上次选择。
  // 之前只存内存，每次刷新都静默回到「关」，而按钮又显示成「联网搜索」，
  // 于是「我开了」和「实际没开」能同时成立 —— 排查成本极高，别改回去。
  webSearch: (function () {
    try { return localStorage.getItem('webSearch') === 'auto' ? 'auto' : 'off'; }
    catch (e) { return 'off'; }
  })(),
  thinkingMode: 'low',  // 推理强度：off/low/high/max（界面显示 Off/Low/High/Max）
  attachedFiles: [],
  // 当前会话已上传文件：文件名 → { path, type }。
  // 历史消息只存文件名（不存路径也不存类型），靠它才能拼出图片地址、
  // 给文档选对图标（switchSession 从 /api/files/uploads 拿到后填充，不额外发请求）。
  uploadFiles: {},
  selectedSkills: [],   // 技能面板里勾选的技能（本轮显式使用，刷新即清空）
  selectedAgents: [],   // 技能面板里勾选的子智能体（本轮优先委派，刷新即清空）
  taskStatuses: {},
  taskStatusesLoaded: false,  // { sessionId: { status, user_message, started_at, completed_at } }
  pendingFinalSync: new Set(),  // SSE 未收到 done 就断开的会话，等任务状态落定后强制同步历史
  acknowledgedTasks: new Set(),  // 已查看过的完成任务 session_id
  subscribingSessionId: null,  // 正在订阅后台任务的 session_id
  sessionFilter: '',  // 侧栏本地过滤词（只筛标题，不做全文搜索）
};

// ===== 已读任务持久化（刷新后不再重复弹出完成气泡）=====
const _ACK_KEY = 'omni_acknowledged_tasks';
function _loadAcknowledged() {
  try {
    const raw = localStorage.getItem(_ACK_KEY);
    if (raw) state.acknowledgedTasks = new Set(JSON.parse(raw));
  } catch (e) { /* 忽略解析错误 */ }
}
function _saveAcknowledged() {
  try {
    localStorage.setItem(_ACK_KEY, JSON.stringify(Array.from(state.acknowledgedTasks)));
  } catch (e) { /* 忽略写入错误（隐私模式等） */ }
}

// ===== 会话持久化（刷新后恢复当前会话）=====
const _SID_KEY = 'omni_current_session_id';
function _saveCurrentSessionId() {
  try { localStorage.setItem(_SID_KEY, state.currentSessionId || ''); } catch (e) { /* ignore */ }
}
function _loadCurrentSessionId() {
  try { return localStorage.getItem(_SID_KEY) || ''; } catch (e) { return ''; }
}

/**
 * 取单个元素。
 *
 * @param {string} sel
 * @returns {HTMLElement | null}
 */
function $(sel) { return /** @type {any} */ (document.querySelector(sel)); }

/**
 * 取多个元素（静态 NodeList）。
 * @param {string} sel
 * @returns {NodeListOf<HTMLElement>}
 */
function $$(sel) { return /** @type {any} */ (document.querySelectorAll(sel)); }

/**
 * 判断是否指定标签名的元素，收窄类型。
 *
 * 为什么需要：`e.target.tagName === 'IMG'` 这种写法运行时是安全的，但 TS
 * 不会据此收窄 EventTarget，后面读 naturalWidth / closest 依然报错。
 * 用这个函数把"判断 + 收窄"合成一步：
 *   const img = asTag(e.target, 'IMG'); if (!img) return; img.naturalWidth
 *
 * @param {EventTarget | null | undefined} t
 * @param {string} tag  大写标签名，如 'IMG'
 * @returns {any}  命中返回该元素（调用方可自行标注具体类型），否则 null
 */
function asTag(t, tag) {
  return (t && /** @type {any} */ (t).nodeType === 1
    && /** @type {Element} */ (t).tagName === tag) ? /** @type {any} */ (t) : null;
}

/**
 * 把事件目标收窄成元素。
 *
 * 为什么需要：`e.target` 的静态类型是 EventTarget，运行时不保证是元素 ——
 * 点到按钮里的文字节点时 target 是 Text（没有 closest），点 SVG 图形时是
 * SVGElement（有 closest 但语义不同）。原来 16 处直接 `e.target.closest(...)`
 * 在这种情形下抛 TypeError，整个点击处理器静默失效。
 *
 * @param {Event} e
 * @returns {Element | null}  不是元素时返回 null，调用方按"没命中"处理即可
 */
function evTarget(e) {
  const t = e && e.target;
  return (t && /** @type {any} */ (t).nodeType === 1) ? /** @type {Element} */ (t) : null;
}

/**
 * 在 textarea 光标处插入文本，并保持「可撤销」。
 *
 * 为什么不用 `input.value = a + text + b` 这种拼法：
 * 直接赋值会把整个撤销栈清掉（用户按 Cmd+Z 会一次性丢掉全部内容），
 * 也不会触发 `input` 事件 —— 而输入框的自动增高、命令补全都挂在
 * input 事件上，拼完高度不更新，多插一个换行也看不出来。
 *
 * `setRangeText` 会同时做对这三件事：保留撤销栈、把光标移到插入内容之后、
 * 触发 input 事件。Safari 从 10.1 起支持，够用。
 *
 * @param {HTMLTextAreaElement} el
 * @param {string} text  要插入的文本（换行传 '\n'）
 */
function insertTextAtCursor(el, text) {
  if (!el) return;
  const start = el.selectionStart != null ? el.selectionStart : el.value.length;
  const end = el.selectionEnd != null ? el.selectionEnd : el.value.length;
  // 'end' = 插入后光标落在文本末尾（默认 replace 会把选区一起替换掉）
  if (typeof el.setRangeText === 'function') {
    el.setRangeText(text, start, end, 'end');
  } else {
    // 兜底：老浏览器。功能可用，代价是撤销栈不连续
    el.value = el.value.slice(0, start) + text + el.value.slice(end);
    el.selectionStart = el.selectionEnd = start + text.length;
  }
  // setRangeText 在部分浏览器里不派发 input 事件，手动补一次，
  // 保证自动增高与命令补全都能跟上。重复派发是无害的（处理器幂等）。
  el.dispatchEvent(new Event('input', { bubbles: true }));
}

// ===== 欢迎页（品牌）=====
// 与 index.html 的静态首屏保持一致，三处容器创建统一调用这里。
// 页面只剩一枚形象与标题：能干什么由侧栏的技能与模型决定，不再在首屏铺能力卡。
function _welcomeHtml() {
  return `
      <div class="welcome-message">
        <div class="welcome-brand">
          <span class="welcome-logo">
            <!-- 与 index.html 静态首屏、侧栏、登录页同一枚线条标记 -->
            <svg width="38" height="38" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="OmniAssist">
              <rect x="1.6" y="1.6" width="44.8" height="44.8" rx="12" stroke="currentColor" stroke-width="2.8"/>
              <path d="M24 36 A 12 12 0 1 1 36 24" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>
              <path d="M24 18 A 6 6 0 1 1 18 24" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/>
            </svg>
          </span>
        </div>
        <h1>OmniAssist</h1>
      </div>`;
}

// ===== Session 容器管理（Per-Session DOM 隔离） =====
function getActiveContainer() {
  const sid = state.currentSessionId || '__default__';
  let sc = state.sessionContainers[sid];
  if (!sc) {
    const wrap = $('#chat-messages');
    // 移除初始欢迎页（index.html 中的静态内容）
    const initWelcome = wrap.querySelector(':scope > .welcome-message');
    if (initWelcome) initWelcome.remove();
    // 隐藏所有已有容器
    Object.values(state.sessionContainers).forEach(c => c.element.style.display = 'none');
    const el = document.createElement('div');
    el.className = 'session-messages';
    el.dataset.sessionId = sid;
    el.innerHTML = _welcomeHtml();
    wrap.appendChild(el);
    sc = { element: el, stream: null };
    state.sessionContainers[sid] = sc;
  }
  return sc;
}

function showSessionContainer(sessionId) {
  const sid = sessionId || '__default__';
  const wrap = $('#chat-messages');
  // 移除初始欢迎页（index.html 中的静态内容）
  const initWelcome = wrap.querySelector(':scope > .welcome-message');
  if (initWelcome) initWelcome.remove();
  // 隐藏所有容器
  Object.values(state.sessionContainers).forEach(c => c.element.style.display = 'none');
  // 确保目标容器存在
  if (!state.sessionContainers[sid]) {
    const el = document.createElement('div');
    el.className = 'session-messages';
    el.dataset.sessionId = sid;
    el.innerHTML = _welcomeHtml();
    wrap.appendChild(el);
    state.sessionContainers[sid] = { element: el, stream: null };
  }
  state.sessionContainers[sid].element.style.display = '';
  wrap.scrollTop = wrap.scrollHeight;
  // 隐藏掉的会话容器不会被销毁，里面那颗欢迎页头像也就一直挂着。毛绒材质是
  // 每实例一个 WebGL 上下文，隐藏了照样占 —— 会话开多了新实例会静默降级成平面。
  // 切会话时清掉看不见的，切回来的由 scan 补挂（容器此刻已可见，能量到宽度）。
  botAvatarPrune();
  botAvatarScan(state.sessionContainers[sid].element);
  // 换了一个会话 → 刻度条要按新会话的用户消息重建。
  // 不重置 dataset.fp 的话，两个会话的标题恰好相同时会误判成"没变化"而跳过重建。
  const nav = $('#msg-nav');
  if (nav) nav.dataset.fp = '';
  scheduleMsgNavRefresh();
  // 切进来的会话可能正在跑（重连订阅中）：把悬浮头像对齐到它的状态，
  // 否则会一直停在"上一个会话还在执行"的样子
  botAvatarFloatSync();
}

function removeSessionContainer(sessionId) {
  const sid = sessionId || '__default__';
  const sc = state.sessionContainers[sid];
  if (sc) {
    sc.element.remove();
    delete state.sessionContainers[sid];
  }
}

function getSessionStream(sessionId) {
  const sc = state.sessionContainers[sessionId];
  return sc ? sc.stream : null;
}

function setSessionStream(sessionId, stream) {
  const sid = sessionId || '__default__';
  let sc = state.sessionContainers[sid];
  if (!sc) {
    // 确保容器存在
    showSessionContainer(sid);
    sc = state.sessionContainers[sid];
  }
  sc.stream = stream;
}

// 切换锁：防止并发切换导致 DOM 状态混乱
let _switchLock = false;
let _switchAbortController = null;
let _switchSeqId = 0;

function scrollToBottom() {
  const wrap = $('#chat-messages');
  wrap.scrollTop = wrap.scrollHeight;
  // 主动滚到底了，浮标得立刻收起来 —— 只依赖 scroll 事件会慢一帧（那是异步派发的），
  // 用户看到的是"已经到底了但箭头还挂着"。
  refreshScrollFab();
}

function showToast(msg, type = 'info') {
  const toast = $('#toast');
  if (!toast) return;
  toast.textContent = msg;
  toast.className = `toast ${type}`;
  // _timeout 是挂在元素上的自定义属性（非 DOM 标准），用来清掉上一条 toast 的定时器
  const t = /** @type {any} */ (toast);
  clearTimeout(t._timeout);
  t._timeout = setTimeout(() => toast.classList.add('hidden'), 3000);
}

function showConfirmDialog(title, message, confirmText = '确认', danger = true) {
  return new Promise((resolve) => {
    const modal = $('#modal-generic-confirm');
    $('#generic-confirm-title').textContent = title;
    $('#generic-confirm-text').textContent = message;
    const confirmBtn = $('#btn-generic-confirm');
    confirmBtn.textContent = confirmText;
    confirmBtn.className = danger ? 'btn-danger' : 'btn-primary';

    const cleanup = () => {
	      modal.classList.add('hidden');
	      confirmBtn.removeEventListener('click', onConfirm);
	      modal.querySelectorAll('.modal-close').forEach(btn => {
	        btn.removeEventListener('click', onCancel);
	      });
	      modal.querySelector('.modal-overlay').removeEventListener('click', onCancel);
	    };

    const onConfirm = () => {
      cleanup();
      resolve(true);
    };

    const onCancel = () => {
      cleanup();
      resolve(false);
    };

    confirmBtn.addEventListener('click', onConfirm);

    modal.querySelectorAll('.modal-close').forEach(btn => {
      btn.addEventListener('click', onCancel);
    });
    modal.querySelector('.modal-overlay').addEventListener('click', onCancel);

    modal.classList.remove('hidden');
  });
}

function formatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

// 时间显示。**同时接受秒级时间戳和 "YYYY-MM-DD HH:MM:SS" 字符串**。
// 历史上这里只按时间戳处理（ts * 1000），而后端 created_at 后来改成了字符串，
// 于是字符串 * 1000 = NaN → 界面显示 "Invalid Date"。这类「字段格式变了、消费方
// 没跟上」不会抛错，只会显示错，所以统一收在一个函数里，调用方不用关心形态。
function formatTime(value) {
  if (value === null || value === undefined || value === '') return '';

  let d;
  const raw = String(value);
  if (typeof value === 'number' || /^\d+$/.test(raw)) {
    const n = Number(value);
    d = new Date(raw.length > 10 ? n : n * 1000);   // 10 位按秒，13 位按毫秒
  } else {
    // 浏览器要求 T 分隔符才按本地时间解析 "2026-10-26 06:00:00"
    d = new Date(raw.replace(' ', 'T'));
  }

  if (isNaN(d.getTime())) return raw.slice(0, 16);   // 解析不了就原样截断，不显示 Invalid Date

  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
  }
  return d.toLocaleDateString('zh-CN', { month: 'short', day: 'numeric' });
}

// 绑定「展开全部 / 收起」按钮。
//
// 全文由调用方直接传进来，不从 data-* 属性读取：属性值里的引号会把内容
// 截断（escapeHtml 不转义双引号），而工具结果基本都是含引号的 JSON ——
// 2026-11-18 的「点展开全部反而缩回去」就是这么来的。
// 状态记在 data-expanded 上，不靠比对按钮文案（文案一改逻辑就静默失效）。
function bindExpandButton(btn, textEl, fullText, previewLen) {
  if (!btn || !textEl) return;
  const full = String(fullText == null ? '' : fullText);
  const limit = previewLen || 200;
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    if (btn.dataset.expanded === '1') {
      textEl.textContent = full.substring(0, limit) + '...';
      textEl.classList.remove('expanded');
      btn.dataset.expanded = '0';
      btn.textContent = '展开全部';
    } else {
      textEl.textContent = full;
      textEl.classList.add('expanded');
      btn.dataset.expanded = '1';
      btn.textContent = '收起';
    }
  });
}

// ===== 会话管理 =====
