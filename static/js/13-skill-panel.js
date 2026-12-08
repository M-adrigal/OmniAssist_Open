/* 13-skill-panel.js
 * 「+」菜单 → 技能二级面板：点菜单「技能」项，在其右缘联动展开技能卡片
 * （顶部搜索 / 徽章列表 / 底部「从本地添加技能」「管理技能」）。
 * 点行 = 选用/取消，选用技能在下一条消息里显式注入（见 05-chat-actions.js）。
 *
 * ⚠️ 与其它 js/ 文件共享全局作用域；$ / $$ 是 01-core.js 的全局助手。
 */
let _skillPanelData = { system: [], user: [], agent: [] };
let _skillPanelOpen = false;
let _skillPanelTab = 'skill';   // skill | agent，面板内两个 tab 共用搜索与列表容器

// ===== 面板开合（二级形态：贴一级菜单右缘，菜单保持展开）=====
function openSkillPanel() {
  const panel = $('#skill-panel');
  const mask = $('#skill-panel-mask');
  const menu = $('#attach-menu');
  const menuItem = document.querySelector('.attach-menu-item[data-action="skill"]');
  if (!panel || !menu) return;

  loadSkillPanel();

  // 贴菜单右缘定位；右侧空间不足时翻到左侧
  const rect = menu.getBoundingClientRect();
  const W = 360;
  let left = rect.right + 8;
  if (left + W > window.innerWidth - 12) left = Math.max(12, rect.left - W - 8);
  let top = rect.top;
  const maxH = Math.min(520, window.innerHeight - 120);
  if (top + maxH > window.innerHeight - 12) top = Math.max(12, window.innerHeight - maxH - 12);
  panel.style.left = left + 'px';
  panel.style.top = top + 'px';

  panel.classList.remove('hidden');
  if (mask) mask.classList.remove('hidden');
  if (menuItem) menuItem.classList.add('active');
  _skillPanelOpen = true;
}

function closeSkillPanel() {
  const panel = $('#skill-panel');
  const mask = $('#skill-panel-mask');
  if (panel) panel.classList.add('hidden');
  if (mask) mask.classList.add('hidden');
  document.querySelectorAll('.attach-menu-item.active').forEach(el => el.classList.remove('active'));
  _skillPanelOpen = false;
}

// ===== 数据加载 =====
async function loadSkillPanel() {
  const box = $('#skill-panel-list');
  if (!box) return;
  box.innerHTML = '<p class="loading-text">加载中...</p>';
  try {
    const [all, userOnly, agents] = await Promise.all([
      API.get('/api/skills'),
      API.get('/api/skills?user_only=1'),
      API.get('/api/agents').catch(() => ({ agents: [] })),
    ]);
    _skillPanelData.system = all.system_skills || [];
    _skillPanelData.user = userOnly.user_skills || [];
    _skillPanelData.agent = agents.agents || [];
    renderSkillPanelList();
  } catch (e) {
    box.innerHTML = `<p class="loading-text" style="color:var(--danger);">加载失败: ${escapeHtml(e.message)}</p>`;
  }
}

function renderSkillPanelList() {
  const box = $('#skill-panel-list');
  if (!box) return;
  const q = ($('#skill-panel-q').value || '').trim().toLowerCase();
  const isAgent = _skillPanelTab === 'agent';

  $$('#skill-panel-tabs .skill-panel-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tab === _skillPanelTab);
  });
  // 按钮可见性跟着 tab 状态走，而不是只在点击时设置：
  // 关掉面板再打开时 tab 仍是 agent，若不在渲染里同步，按钮会一直藏着。
  const newBtn = $('#btn-agent-new');
  if (newBtn) newBtn.style.display = isAgent ? '' : 'none';

  const rows = [];
  const push = (list, kind, key) => {
    list.forEach(s => {
      const name = s.name || s.skill_name || '';
      if (!name) return;
      const desc = s.description || '';
      if (q && !name.toLowerCase().includes(q) && !desc.toLowerCase().includes(q)) return;
      rows.push({ name, desc, enabled: s.enabled !== false, kind, key });
    });
  };
  if (isAgent) {
    // 个人池标「我的」，系统池标「智能体」——前者可编辑，后者只读
    _skillPanelData.agent.forEach(s => {
      const name = s.name || '';
      if (!name) return;
      const desc = s.description || '';
      if (q && !name.toLowerCase().includes(q) && !desc.toLowerCase().includes(q)) return;
      rows.push({
        name, desc, enabled: s.enabled !== false,
        kind: s.source === 'user' ? '我的' : '智能体', key: 'agent',
      });
    });
  } else {
    push(_skillPanelData.system, '系统', 'skill');
    push(_skillPanelData.user, '我的', 'skill');
  }

  if (rows.length === 0) {
    box.innerHTML = `<p class="loading-text" style="padding:20px;">暂无${isAgent ? '智能体' : '技能'}</p>`;
    return;
  }

  box.innerHTML = rows.map(r => {
    const selected = isAgent
      ? state.selectedAgents.includes(r.name)
      : state.selectedSkills.includes(r.name);
    // 个人智能体带「我的」标签，右侧给一个编辑按钮（系统内置的只读）
    const mine = isAgent && r.kind === '我的';
    return `
      <div class="skill-row${selected ? ' selected' : ''}${r.enabled ? '' : ' disabled'}"
           data-name="${escapeAttr(r.name)}" data-kind="${r.key}" role="button" tabindex="0">
        <span class="skill-badge ${badgeColor(r.name)}">${escapeHtml(badgeInitial(r.name))}</span>
        <span class="skill-row-name">${escapeHtml(r.name)}<span class="skill-row-tag">${r.kind}</span></span>
        <span class="skill-row-desc">${escapeHtml(r.desc)}</span>
        ${mine ? `<button class="agent-row-edit" data-edit="${escapeAttr(r.name)}" title="编辑">编辑</button>` : ''}
        <svg class="skill-row-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
      </div>`;
  }).join('');

  // 点行 = 选用/取消（禁用技能不可选）。选中态同步到 #file-chips 的 chip 行，
  // 用户在输入框上方点 × 也能反向取消这里的勾选。
  box.querySelectorAll('.agent-row-edit').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();  // 不要同时切换选中态
      openAgentEditor(btn.dataset.edit);
    });
  });
  box.querySelectorAll('.skill-row').forEach(row => {
    const toggle = () => {
      if (row.classList.contains('disabled')) return;
      const name = row.dataset.name;
      const isAgentRow = row.dataset.kind === 'agent';
      const picked = isAgentRow ? state.selectedAgents : state.selectedSkills;
      const idx = picked.indexOf(name);
      if (idx >= 0) {
        picked.splice(idx, 1);
        row.classList.remove('selected');
      } else {
        picked.push(name);
        row.classList.add('selected');
      }
      renderFileChips();
    };
    row.addEventListener('click', toggle);
    row.addEventListener('keydown', (/** @type {KeyboardEvent} */ e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); }
    });
  });
}

// 徽章首字符：中文取首字，英文取大写首字母
function badgeInitial(name) {
  const ch = (name || '?').trim().charAt(0);
  return /[a-z]/.test(ch) ? ch.toUpperCase() : ch;
}

// 徽章色：按名字稳定取色（同一技能每次颜色一致）
function badgeColor(name) {
  const palette = ['bg-green', 'bg-amber', 'bg-blue', 'bg-teal', 'bg-purple', 'bg-pink'];
  let h = 0;
  for (let i = 0; i < (name || '').length; i++) h = (h * 31 + name.charCodeAt(i)) % 997;
  return palette[h % palette.length];
}

// ===== 上传本地技能 =====
// 选择文件 → POST /api/skills/upload（FormData）→ 三态渲染
function pickSkillFile() {
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = '.zip,.md';
  input.onchange = () => {
    if (input.files.length > 0) uploadSkillFile(input.files[0]);
  };
  input.click();
}

async function uploadSkillFile(file, acknowledge) {
  const body = $('#skill-upload-body');
  const title = $('#skill-upload-title');
  $('#skill-upload-file').textContent = file.name;
  body.innerHTML = '<p class="loading-text">正在解析与扫描...</p>';
  try {
    const fd = new FormData();
    fd.append('file', file);
    const url = '/api/skills/upload' + (acknowledge ? '?acknowledge=true' : '');
    const res = await fetch(url, { method: 'POST', body: fd });
    const data = await res.json().catch(() => ({}));

    if (!res.ok) {
      // 400 = 结构错误或 P0 拦截；409 = 同名冲突
      const detail = data.detail || {};
      renderSkillUploadResult(title, body, {
        status: detail.code === 'blocked' ? 'blocked' : 'error',
        message: detail.message || data.detail || ('上传失败 ' + res.status),
        findings: detail.findings || [],
      });
      return;
    }

    if (data.status === 'needs_confirm') {
      renderSkillUploadResult(title, body, {
        status: 'confirm',
        name: data.name,
        message: `「${data.name}」包含敏感操作，确认后才会安装`,
        findings: (data.scan && data.scan.findings) || [],
        file: file,
      });
      return;
    }

    // installed
    renderSkillUploadResult(title, body, {
      status: 'ok',
      name: data.name,
      message: `「${data.name}」已安装（${data.scripts_count || 0} 个脚本），可在技能面板勾选使用`,
    });
    loadSkillPanel();   // 面板列表刷新
    // 设置里的技能列表是另一份快照（_skillData），它可能正开着：
    // 只刷面板的话，用户切回设置会觉得"刚装的技能没出现"，只能 F5。
    if (typeof loadSkills === 'function') loadSkills();
  } catch (e) {
    renderSkillUploadResult(title, body, { status: 'error', message: e.message });
  }
}

// 三态结果渲染。confirm 态带「确认安装」按钮（带 acknowledge=true 重传同一文件）
function renderSkillUploadResult(title, body, r) {
  title.textContent = '上传本地技能';
  let html = '';
  if (r.status === 'ok') {
    html = `<div class="skill-upload-banner ok">${escapeHtml(r.message)}</div>`;
  } else if (r.status === 'confirm') {
    html = `<div class="skill-upload-banner warn">${escapeHtml(r.message)}</div>`;
  } else {
    html = `<div class="skill-upload-banner block">${escapeHtml(r.message)}</div>`;
  }

  if (r.findings && r.findings.length) {
    html += '<div class="skill-upload-findings">' + r.findings.map(f => `
      <div class="skill-finding severity-${f.severity === 'block' ? 'block' : 'confirm'}">
        <div class="skill-finding-msg">${escapeHtml(f.message)}</div>
        <div class="skill-finding-meta">${escapeHtml(f.rule || '')}${f.file ? ' · ' + escapeHtml(f.file) : ''}${f.line ? ':' + f.line : ''}</div>
      </div>`).join('') + '</div>';
  }

  if (r.status === 'confirm' && r.file) {
    html += `<button class="btn-sm btn-accent" id="btn-skill-confirm">我了解上述风险，确认安装</button>
             <button class="btn-sm" id="btn-skill-cancel-confirm" style="margin-left:8px;">取消</button>`;
  } else if (r.status === 'ok') {
    html += `<button class="btn-sm" id="btn-skill-upload-another">再传一个</button>`;
  } else {
    html += `<button class="btn-sm" id="btn-skill-upload-retry">重新选择</button>`;
  }
  body.innerHTML = html;

  const bind = (id, fn) => { const el = $(id); if (el) el.addEventListener('click', fn); };
  bind('btn-skill-confirm', () => {
    // 同一文件重传 + acknowledge=true；P0 此时仍会被服务端拒绝
    uploadSkillFile(r.file, true);
  });
  bind('btn-skill-cancel-confirm', resetSkillUploadModal);
  bind('btn-skill-upload-another', resetSkillUploadModal);
  bind('btn-skill-upload-retry', resetSkillUploadModal);
}

// acknowledge 重传：同一文件 + ?acknowledge=true；P0 此时仍会被服务端拒绝
function resetSkillUploadModal() {
  const body = $('#skill-upload-body');
  const title = $('#skill-upload-title');
  title.textContent = '上传本地技能';
  body.innerHTML = `
    <p style="color:var(--text-muted);font-size: var(--fs-base);margin:0 0 12px;">
      支持 zip 压缩包（Anthropic 技能规范：内含 SKILL.md 的文件夹）或单个 SKILL.md 文件。
      安装前会自动扫描风险：涉及敏感操作需确认，高风险直接拦截。
    </p>
    <button class="btn-sm btn-accent" id="btn-skill-pick-file">选择文件</button>
    <span id="skill-upload-file" style="margin-left:8px;font-size: var(--fs-sm);color:var(--text-muted);"></span>`;
  $('#btn-skill-pick-file').addEventListener('click', pickSkillFile);
}

// ===== 个人智能体编辑 =====
let _agentEditing = null;  // null=新建，字符串=要编辑的名字
let _agentEditFromSettings = false;  // 从设置弹窗进来，保存后要恢复并刷新它

function openAgentEditor(name, fromSettings = false) {
  const modal = $('#modal-agent-edit');
  if (!modal) return;
  _agentEditing = name || null;
  _agentEditFromSettings = fromSettings;
  // 两个面板各有自己的数据副本：设置弹窗走 _skillData，二级面板走 _skillPanelData。
  // 从任一入口进来都要能找到记录。
  const pool = (typeof _skillData !== 'undefined' && _skillData.agent?.length)
    ? _skillData.agent : _skillPanelData.agent;
  const found = name ? pool.find(a => a.name === name) : null;
  $('#agent-edit-title').textContent = found ? `编辑智能体 · ${name}` : '新建智能体';
  $('#agent-edit-name').value = found ? found.name : '';
  $('#agent-edit-name').disabled = !!found;
  $('#agent-edit-desc').value = found ? (found.description || '') : '';
  $('#agent-edit-prompt').value = '';   // 列表接口不返回提示词，编辑时必须重新填
  $('#agent-edit-skills').value = found ? (found.assigned_skills || []).join(',') : '';
  $('#agent-edit-msg').textContent = '';
  closeSkillPanel();   // 弹窗层级低于二级面板，先收面板
  openModal('modal-agent-edit');
}

async function saveAgentEditor() {
  const msg = $('#agent-edit-msg');
  const name = ($('#agent-edit-name').value || '').trim();
  const prompt = ($('#agent-edit-prompt').value || '').trim();
  const skills = ($('#agent-edit-skills').value || '').split(',')
    .map(s => s.trim()).filter(Boolean);
  if (!name) { msg.textContent = '请填写名称'; return; }
  if (!prompt) { msg.textContent = '请填写提示词'; return; }
  msg.textContent = '';
  const body = { name, description: ($('#agent-edit-desc').value || '').trim(), system_prompt: prompt, assigned_skills: skills };
  try {
    if (_agentEditing) {
      await API.put('/api/agents/' + encodeURIComponent(_agentEditing), body);
    } else {
      await API.post('/api/agents', body);
    }
    closeModal('modal-agent-edit');
    // 从哪个入口进来就刷新哪个列表；没打开的一边界空闲着，下次打开时自然会加载。
    if (_agentEditFromSettings) {
      await loadSkills();
      if (typeof hubRestoreSkills === 'function') hubRestoreSkills();
      else openModal('modal-skills');   // 编辑时关过，保存后恢复
    } else {
      await loadSkillPanel();
    }
  } catch (e) {
    msg.textContent = e.message || '保存失败';
  }
}

// ===== 初始化 =====
document.addEventListener('DOMContentLoaded', () => {
  const mask = $('#skill-panel-mask');
  if (mask) mask.addEventListener('click', closeSkillPanel);
  const search = $('#skill-panel-q');
  if (search) search.addEventListener('input', renderSkillPanelList);
  $$('#skill-panel-tabs .skill-panel-tab').forEach(btn => {
    btn.addEventListener('click', () => {
      _skillPanelTab = btn.dataset.tab;
      if (search) search.value = '';
      renderSkillPanelList();
    });
  });
  const newAgentBtn = $('#btn-agent-new');
  if (newAgentBtn) newAgentBtn.addEventListener('click', () => openAgentEditor(null));
  // 设置弹窗里的「新建智能体」：同样收起设置弹窗再开编辑窗（层级限制）
  const newAgentModalBtn = $('#btn-agent-new-modal');
  if (newAgentModalBtn) newAgentModalBtn.addEventListener('click', () => {
    closeModal('modal-skills');
    openAgentEditor(null, true);
  });
  const saveAgentBtn = $('#btn-agent-edit-save');
  if (saveAgentBtn) saveAgentBtn.addEventListener('click', saveAgentEditor);
  const cancelAgentBtn = $('#btn-agent-edit-cancel');
  if (cancelAgentBtn) cancelAgentBtn.addEventListener('click', () => closeModal('modal-agent-edit'));
  const upBtn = $('#btn-skill-upload');
  // 弹窗 z-index 低于二级面板，先收面板再开弹窗，否则弹窗被盖住
  if (upBtn) upBtn.addEventListener('click', () => { closeSkillPanel(); resetSkillUploadModal(); openModal('modal-skill-upload'); });
  const mgBtn = $('#btn-skill-manage');
  if (mgBtn) mgBtn.addEventListener('click', () => {
    closeSkillPanel();
    if (typeof openSettingsHub === 'function') openSettingsHub('skills');
    else { loadSkills(); openModal('modal-skills'); }
  });

  // Esc：弹窗开着时优先关弹窗（由弹窗自身逻辑处理），否则关面板
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !_skillPanelOpen) return;
    const modalOpen = $('#modal-skill-upload') && !$('#modal-skill-upload').classList.contains('hidden');
    if (!modalOpen) closeSkillPanel();
  });
});
