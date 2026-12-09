/* 23-settings-hub.js — 统一设置弹窗（左侧独立项 + 右侧内容舞台）
 *
 * 入口两级：右下角「设置」先开抽屉（设置 / 形象 / 文件库 / 用量统计 / 退出登录），
 * 点「设置」才开这个弹窗。形象、文件库放外面，从抽屉直开独立弹窗，不进这里。
 *
 * 做法：不重写任何配置逻辑，把旧弹窗的 .modal-content 节点**搬进**舞台。
 * DOM 移动不会丢 addEventListener、节点 id 也不变，配置/改密/用户/MCP/技能/
 * 记忆/朗读全部照常工作。技能与智能体共用同一个 modal-skills 节点，切换时把
 * 节点移到对应面板并切 tab（DOM 移动保留事件绑定）。
 *
 * ⚠️ 与其它 js 共享全局作用域；顶层符号跑 scripts/check_static.py 查重名。
 */

// 左侧导航项 → 舞台标题
const HUB_TITLES = {
  password: '修改密码',
  general: '通用设置',
  appnet: '应用联网',
  users: '用户管理',
  config: '模型',
  mcp: 'MCP 服务',
  secrets: '个人密钥',
  skills: '技能',
  agents: '智能体',
  presets: 'Agent 预设',
  memory: '记忆',
  tts: '朗读',
};

// 内嵌的旧弹窗：id → 目标面板。搬移时加 hub-embedded 抹掉外壳样式。
const HUB_MIGRATED = [
  { id: 'modal-change-password', cat: 'password' },
  { id: 'modal-user-management', cat: 'users', admin: true },
  { id: 'modal-config', cat: 'config' },
  { id: 'modal-mcp', cat: 'mcp' },
  { id: 'modal-mcp-secret', cat: 'secrets' },
  { id: 'modal-memory', cat: 'memory' },
  { id: 'modal-tts', cat: 'tts' },
];

let _hubMounted = false;
let _hubSkillsContent = null;   // modal-skills 的内容节点，在 skills/agents 面板间移动

/** 把旧弹窗内容搬进舞台；只做一次，之后切面板只是显隐/移动节点。 */
function mountSettingsHub() {
  if (_hubMounted) return;
  const stage = $('#hub-stage');
  if (!stage) return;
  HUB_MIGRATED.forEach(({ id, cat, admin }) => {
    const modal = document.getElementById(id);
    const panel = stage.querySelector(`.hub-panel[data-panel="${cat}"]`);
    if (!modal || !panel) return;
    const content = modal.querySelector('.modal-content');
    if (!content) return;
    content.classList.add('hub-embedded');
    if (admin) content.classList.add('drawer-item-admin');
    panel.appendChild(content);
  });
  // 技能/智能体共用 modal-skills 的内容节点，默认放在 skills 面板
  const skillsModal = document.getElementById('modal-skills');
  const skillsPanel = stage.querySelector('.hub-panel[data-panel="skills"]');
  if (skillsModal && skillsPanel) {
    _hubSkillsContent = skillsModal.querySelector('.modal-content');
    if (_hubSkillsContent) {
      _hubSkillsContent.classList.add('hub-embedded');
      skillsPanel.appendChild(_hubSkillsContent);
    }
  }
  _hubMounted = true;
}

/** 打开统一设置弹窗，并切到指定项。 */
function openSettingsHub(cat = 'password') {
  mountSettingsHub();
  switchHubCategory(cat);
  openModal('modal-settings-hub');
}

/** 切换左侧项：更新标题/高亮/面板，内嵌项按需加载。 */
function switchHubCategory(cat) {
  if (!HUB_TITLES[cat]) cat = 'password';
  $$('#modal-settings-hub .hub-nav-item[data-cat]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.cat === cat);
  });
  const stage = $('#hub-stage');

  // 技能/智能体：把共用的内容节点移到当前面板，并切到对应 tab
  const isSkills = (cat === 'skills' || cat === 'agents');
  if (stage && _hubSkillsContent && isSkills) {
    const target = stage.querySelector(`.hub-panel[data-panel="${cat}"]`);
    if (target) target.appendChild(_hubSkillsContent);
  }
  $$('#hub-stage .hub-panel').forEach(p => {
    p.classList.toggle('active', p.dataset.panel === cat);
  });
  const title = $('#hub-cat-title');
  if (title) title.textContent = HUB_TITLES[cat];

  if (isSkills) {
    if (typeof loadSkills === 'function') loadSkills();
    if (typeof switchSkillTab === 'function') switchSkillTab(cat === 'agents' ? 'agent' : 'system');
  } else if (cat === 'presets') {
    if (typeof initAgentPresets === 'function') initAgentPresets();
  } else if (cat === 'general') {
    if (typeof initGeneralSettings === 'function') initGeneralSettings();
  } else if (cat === 'appnet') {
    if (typeof appNetworkLoad === 'function') appNetworkLoad();
  } else if (cat === 'config') {
    if (typeof loadConfig === 'function') loadConfig();
  } else if (cat === 'mcp') {
    if (typeof mcpCfgView === 'function') mcpCfgView(false);
    if (typeof mcpLoad === 'function') mcpLoad();
  } else if (cat === 'secrets') {
    if (typeof mcpSecretLoad === 'function') mcpSecretLoad();
  } else if (cat === 'users') {
    if (typeof loadUsers === 'function') loadUsers();
  } else if (cat === 'memory') {
    if (typeof memLoad === 'function') memLoad();
  } else if (cat === 'tts') {
    // 朗读内容已内嵌，不能走 ttsSettingsOpen（它会 openModal 空壳弹窗），只重绘列表
    if (typeof ttsSettingsRender === 'function') ttsSettingsRender();
  }
}

/** 供技能保存后恢复：从设置弹窗进来就回设置弹窗的技能项。 */
function hubRestoreSkills() {
  if (typeof openSettingsHub === 'function') openSettingsHub('skills');
}

document.addEventListener('DOMContentLoaded', () => {
  $$('#modal-settings-hub .hub-nav-item[data-cat]').forEach(btn => {
    btn.addEventListener('click', () => switchHubCategory(btn.dataset.cat));
  });
  // 搬移后旧弹窗自身的 .modal-close 关的是空外壳，重定向到关闭设置弹窗
  HUB_MIGRATED.forEach(({ id }) => {
    const modal = document.getElementById(id);
    if (!modal) return;
    const closeBtn = modal.querySelector('.modal-close');
    if (closeBtn) closeBtn.addEventListener('click', () => closeModal('modal-settings-hub'));
  });
  // 等 updateAdminUI 首次执行后再搬移，保证 .drawer-item-admin 的类被识别
  mountSettingsHub();
  if (typeof updateAdminUI === 'function') updateAdminUI();
});


// ===== 通用设置：外观 / 权限 / 字号 / 语言 =====
let _generalSettingsReady = false;

function _generalThemeValue() {
  return localStorage.getItem('theme') || 'auto';
}

function syncGeneralThemeButtons() {
  const cur = _generalThemeValue();
  $$('#gs-theme [data-theme-mode]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.themeMode === cur);
  });
}

const DEFAULT_PERMISSION_KEY = 'defaultPermissionMode';
const PERMISSION_MODES = ['read', 'workspace', 'full'];
const PERMISSION_LABELS = {
  read: '仅可查看',
  workspace: '工作区内修改',
  full: '完全权限',
};

/** 新会话默认权限：兼容旧值 request/full，非法值一律落回 workspace。 */
function getDefaultPermissionMode() {
  let mode = '';
  try { mode = localStorage.getItem(DEFAULT_PERMISSION_KEY) || ''; } catch (e) { /* 隐私模式 */ }
  if (mode === 'request') mode = 'workspace';
  if (mode === 'trusted') mode = 'full';
  if (!PERMISSION_MODES.includes(mode)) mode = 'workspace';
  // 完全权限仅管理员；换账号后 localStorage 里可能还留着上一个管理员的 full
  if (mode === 'full' && !(state.currentUser && state.currentUser.user_type === 'admin')) {
    mode = 'workspace';
  }
  return mode;
}

function _defaultPermissionAllowed(mode) {
  if (mode === 'full') {
    return !!(state.currentUser && state.currentUser.user_type === 'admin');
  }
  return PERMISSION_MODES.includes(mode);
}

/** 保存默认权限；草稿态同步更新底部 chip，已有会话不碰当前会话的权限。 */
function setDefaultPermissionMode(mode) {
  let next = PERMISSION_MODES.includes(mode) ? mode : 'workspace';
  if (!_defaultPermissionAllowed(next)) next = 'workspace';
  try { localStorage.setItem(DEFAULT_PERMISSION_KEY, next); } catch (e) { /* 隐私模式 */ }
  if (!state.currentSessionId && typeof updateTrustUI === 'function') updateTrustUI(next);
  return next;
}

function initGeneralSettings() {
  const panel = document.querySelector('.hub-panel[data-panel="general"]');
  if (!panel) return;
  if (!_generalSettingsReady) {
    const isAdmin = !!(state.currentUser && state.currentUser.user_type === 'admin');
    panel.innerHTML = `
      <div class="gs-wrap">
        <div class="gs-row">
          <div class="gs-label"><b>权限</b><span>选择新会话的默认权限模式</span></div>
          <select id="gs-permission" class="gs-select">
            <option value="read">仅可查看</option>
            <option value="workspace">工作区内修改</option>
            ${isAdmin ? '<option value="full">完全权限</option>' : ''}
          </select>
        </div>
        <div class="gs-row">
          <div class="gs-label"><b>会话内形象</b><span>关闭后不在对话里浮出助手形象；主页欢迎页仍显示</span></div>
          <label class="toggle-label" title="会话内形象开关">
            <input type="checkbox" id="gs-session-avatar">
            <span class="toggle-switch"></span>
          </label>
        </div>
        <div class="gs-row">
          <div class="gs-label"><b>联网搜索</b><span>需要实时信息时自动搜索；关闭后每轮都不调用</span></div>
          <select id="gs-web-search" class="gs-select">
            <option value="off">关闭</option>
            <option value="auto">自动</option>
          </select>
        </div>
        <div class="gs-row">
          <div class="gs-label"><b>外观</b><span>深浅主题，跟随系统时不写死</span></div>
          <div class="gs-theme" id="gs-theme">
            <button type="button" data-theme-mode="light"><span>☀</span>浅色</button>
            <button type="button" data-theme-mode="dark"><span>☾</span>深色</button>
            <button type="button" data-theme-mode="auto"><span>▣</span>跟随系统</button>
          </div>
        </div>
        <div class="gs-row">
          <div class="gs-label"><b>字号大小</b><span>仅影响会话内容的字号</span></div>
          <select id="gs-font" class="gs-select">
            ${[12,13,14,15,16,17,18].map(n => `<option value="${n}">${n} px</option>`).join('')}
          </select>
        </div>
        <div class="gs-row">
          <div class="gs-label"><b>语言</b><span>界面语言</span></div>
          <select class="gs-select" disabled><option>中文</option></select>
        </div>
      </div>`;
    const perm = $('#gs-permission');
    if (perm) {
      perm.value = getDefaultPermissionMode();
      perm.addEventListener('change', () => {
        const saved = setDefaultPermissionMode(perm.value);
        perm.value = saved;
        showToast('已保存：新会话默认权限为「' + (PERMISSION_LABELS[saved] || saved) + '」', 'info');
      });
    }
    const webSearch = $('#gs-web-search');
    if (webSearch) {
      webSearch.value = state.webSearch === 'auto' ? 'auto' : 'off';
      webSearch.addEventListener('change', () => {
        state.webSearch = webSearch.value === 'auto' ? 'auto' : 'off';
        try { localStorage.setItem('webSearch', state.webSearch); } catch (e) { /* 隐私模式忽略 */ }
        showToast(state.webSearch === 'auto' ? '联网搜索：自动' : '联网搜索：已关闭', 'info');
      });
    }
    const avatarSwitch = $('#gs-session-avatar');
    if (avatarSwitch) {
      avatarSwitch.checked = typeof botAvatarSessionEnabled === 'function'
        ? botAvatarSessionEnabled() : true;
      avatarSwitch.addEventListener('change', () => {
        if (typeof botAvatarSetSessionEnabled === 'function') {
          botAvatarSetSessionEnabled(avatarSwitch.checked);
        }
        showToast(avatarSwitch.checked ? '会话内形象已开启' : '会话内形象已关闭', 'info');
      });
    }
    $$('#gs-theme [data-theme-mode]').forEach(btn => {
      btn.addEventListener('click', () => {
        setThemeMode(btn.dataset.themeMode);
        syncGeneralThemeButtons();
      });
    });
    const font = $('#gs-font');
    if (font) {
      font.value = String(localStorage.getItem('sessionFontSize') || '14');
      font.addEventListener('change', () => applySessionFontSize(font.value));
    }
    _generalSettingsReady = true;
  }
  syncGeneralThemeButtons();
}

/** 新会话按「默认权限」落库：三档都要显式写，不能只处理 full。 */
async function applyDefaultPermissionForSession(sessionId) {
  if (!sessionId) return;
  let mode = getDefaultPermissionMode();
  if (!_defaultPermissionAllowed(mode)) mode = 'workspace';
  try {
    const res = await API.post(`/api/chat/${sessionId}/trust`, { mode });
    if (typeof updateTrustUI === 'function') updateTrustUI((res && res.mode) || mode);
  } catch (e) {
    // 默认权限是体验偏好，失败不打断发消息；非管理员选 full 时降级并记下来
    if (mode === 'full') setDefaultPermissionMode('workspace');
  }
}

document.addEventListener('DOMContentLoaded', () => {
  try { applySessionFontSize(localStorage.getItem('sessionFontSize') || 14); } catch (e) {}
});
