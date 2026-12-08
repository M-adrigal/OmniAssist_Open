/* 07-skills.js
 * 技能管理：列表/切换/启停/预览
 *
 * 由 static/app.js 拆分而来（原第 2578-2779 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
let _skillData = { system: [], user: [], agent: [] };
let _skillTab = 'system';
let _skillRendered = [];   // 当前渲染出来的技能/智能体（供事件委托按下标取用）
const SKILL_PAGE_SIZE = 15;  // 卡片一行 4-5 个，三行一页
let _skillPage = 1;

async function loadSkills() {
  const container = $('#skills-container');
  container.innerHTML = '<p class="loading-text">加载中...</p>';
  try {
    // 智能体接口失败不能拖垮技能列表：单独兜底成空数组。
    const [data, agents] = await Promise.all([
      API.get('/api/skills'),
      API.get('/api/agents').catch(() => ({ agents: [] })),
    ]);
    _skillData.system = data.system_skills || [];
    _skillData.user = data.user_skills || [];
    _skillData.agent = agents.agents || [];
    renderSkillList();
  } catch (e) {
    container.innerHTML = `<p class="loading-text" style="color:var(--danger);">加载失败: ${escapeHtml(e.message)}</p>`;
  }
}

function switchSkillTab(tab) {
  _skillTab = tab;
  $$('#skills-tabs .skill-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tab === tab);
  });
  // 智能体页只有一个合并列表（卡片已标「通用 / 我的」），不显示技能页的两个 tab。
  //  tabs 节点被设置舞台复用，切回技能页时必须恢复，否则技能页的 tab 会消失。
  const tabs = $('#skills-tabs');
  if (tabs) tabs.style.display = tab === 'agent' ? 'none' : '';
  const searchBox = $('#skill-search');
  if (searchBox) searchBox.placeholder = tab === 'agent' ? '搜索智能体...' : '搜索技能...';
  $('#skill-search').value = '';
  _skillPage = 1;
  // 筛选行/回收站只在用户技能 tab 出现（系统技能和智能体没有来源/卸载概念）
  const bar = $('#skill-user-filterbar');
  if (bar) bar.style.display = tab === 'user' ? '' : 'none';
  const agentActions = $('#skill-agent-actions');
  if (agentActions) agentActions.style.display = tab === 'agent' ? '' : 'none';
  const trash = $('#skill-trash-panel');
  if (trash && tab !== 'user') trash.classList.add('hidden');

  // 技能市场：本地列表/分页/搜索框都收起，换成广场面板（数据在 13b-skill-hub.js）
  const isHub = tab === 'hub';
  const hubPanel = $('#skill-hub-panel');
  if (hubPanel) hubPanel.classList.toggle('hidden', !isHub);
  const listBox = $('#skills-container');
  if (listBox) listBox.classList.toggle('hidden', isHub);
  const pager = $('#skill-pager');
  if (pager && isHub) pager.classList.add('hidden');
  const searchWrap = /** @type {HTMLElement} */ (document.querySelector('.skill-mg-search'));
  if (searchWrap) searchWrap.style.display = isHub ? 'none' : '';
  if (isHub) {
    if (typeof skillHubOpen === 'function') skillHubOpen();
    return;
  }
  renderSkillList();
}

function filterSkills() {
  _skillPage = 1;   // 搜索词变了必须回第一页，否则会停在一张空白页上
  renderSkillList();
}

function renderSkillList() {
  const container = $('#skills-container');
  const query = ($('#skill-search').value || '').trim().toLowerCase();
  const isAgent = _skillTab === 'agent';
  const skills = isAgent ? _skillData.agent
    : (_skillTab === 'system' ? _skillData.system : _skillData.user);

  let filtered = skills;
  if (query) {
    filtered = skills.filter(s => {
      const name = (s.name || '').toLowerCase();
      const desc = (s.description || '').toLowerCase();
      return name.includes(query) || desc.includes(query);
    });
  }

  // 用户技能按来源/启停筛选（上传安装 / 手动创建 / 文件放置）
  if (_skillTab === 'user') {
    const f = ($('#skill-user-filter') || {}).value || 'all';
    if (f === 'enabled') filtered = filtered.filter(s => s.enabled !== false);
    else if (f === 'disabled') filtered = filtered.filter(s => s.enabled === false);
    else if (f === 'uploaded') filtered = filtered.filter(s => s.source === 'uploaded');
    else if (f === 'editor') filtered = filtered.filter(s => s.source !== 'uploaded' && s.source !== 'filesystem');
    else if (f === 'filesystem') filtered = filtered.filter(s => s.source === 'filesystem');
  }

  // 分页：用实际可见页，上限封顶（切 tab 后数量变少也不越界）
  const totalPages = Math.max(1, Math.ceil(filtered.length / SKILL_PAGE_SIZE));
  if (_skillPage > totalPages) _skillPage = totalPages;
  const pageItems = filtered.slice((_skillPage - 1) * SKILL_PAGE_SIZE, _skillPage * SKILL_PAGE_SIZE);

  const pager = $('#skill-pager');
  if (pager) {
    pager.classList.toggle('hidden', filtered.length <= SKILL_PAGE_SIZE);
    const info = $('#skill-page-info');
    if (info) info.textContent = `${_skillPage} / ${totalPages}`;
    const prev = $('#skill-page-prev');
    const next = $('#skill-page-next');
    if (prev) prev.disabled = _skillPage <= 1;
    if (next) next.disabled = _skillPage >= totalPages;
  }

  if (pageItems.length === 0) {
    container.innerHTML = `<p class="loading-text" style="padding:20px;">暂无${isAgent ? '智能体' : '技能'}</p>`;
    return;
  }

  const isSystem = _skillTab === 'system';
  container.innerHTML = pageItems.map((s, idx) => {
    const name = s.name || s.skill_name || '';
    const desc = s.description || '';
    const enabled = s.enabled !== false;
    const meta = [];
    const isMine = isAgent && s.source === 'user';
    if (isAgent) {
      meta.push(isMine ? '我的' : '通用');
    } else {
      const count = typeof s.scripts_count === 'number' ? s.scripts_count : null;
      if (count !== null) meta.push(`${count} 个脚本`);
      if (s.source === 'uploaded') meta.push('上传安装');
      else if (s.source === 'filesystem') meta.push('文件');
      if (s.risk_level === 'medium') meta.push('敏感操作');
      if (!isSystem && s.version) meta.push(`v${s.version}`);
      if (!isSystem && s.trusted === false) meta.push('待审查');
      if (!isSystem && s.trusted === true) meta.push('已信任');
    }
    return `
      <div class="skill-card${enabled ? '' : ' disabled'}" data-name="${escapeAttr(name)}">
        <div class="skill-card-head">
          <span class="skill-badge ${badgeColor(name)}">${escapeHtml(badgeInitial(name))}</span>
          <span class="skill-card-title">${escapeHtml(name)}</span>
        </div>
        ${desc ? `<div class="skill-card-desc" title="${escapeAttr(desc)}">${escapeHtml(desc)}</div>` : '<div class="skill-card-desc"></div>'}
        ${meta.length ? `<div class="skill-card-meta">${escapeHtml(meta.join(' · '))}</div>` : ''}
        <div class="skill-card-actions">
          <div class="skill-card-buttons">
            <button class="btn-preview" data-skill-action="preview" data-idx="${idx}">预览</button>
            ${!isAgent && !isSystem ? `<button class="btn-preview" data-skill-action="trust" data-idx="${idx}">审查</button>` : ''}
            ${isMine ? `<button class="btn-preview" data-skill-action="edit-agent" data-idx="${idx}">编辑</button>` : ''}
            ${isAgent ? '' : `<button class="btn-preview" data-skill-action="export" data-idx="${idx}"
                    title="导出为 zip（SKILL.md + scripts/），可备份或分享给他人上传">导出</button>`}
            ${isAgent || isSystem ? '' : '<button class="btn-preview skill-uninstall" data-skill-action="uninstall" data-idx="' + idx + '">删除</button>'}
          </div>
          ${isAgent ? '' : `<button class="skill-toggle ${enabled ? 'on' : ''}" data-skill-action="toggle" data-idx="${idx}"
                  title="${enabled ? '点击禁用' : '点击启用'}"></button>`}
        </div>
      </div>
    `;
  }).join('');

  // 事件委托：技能名可能含引号/反斜杠，用 inline onclick 拼字符串会破坏语法
  _skillRendered = pageItems;
  container.querySelectorAll('[data-skill-action]').forEach(btn => {
    btn.addEventListener('click', () => {
      const item = _skillRendered[Number(btn.dataset.idx)];
      if (!item) return;
      const action = btn.dataset.skillAction;
      if (action === 'preview') {
        if (isAgent) previewAgent(item);
        else previewSkill(item, isSystem);
      } else if (action === 'edit-agent') {
        // 编辑个人智能体：关掉设置弹窗，交给共享的编辑弹窗处理
        closeModal('modal-skills');
        if (typeof openAgentEditor === 'function') openAgentEditor(item.name, true);
      } else if (action === 'trust') {
        openSkillTrustReview(item);
      } else if (action === 'export') {
        exportSkill(item);
      } else if (action === 'uninstall') {
        uninstallUserSkill(item);
      } else {
        toggleSkill(item, isSystem, btn);
      }
    });
  });
}

// 智能体详情：profile 里只有 name/description，直接渲染，不再发请求。
function previewAgent(agent) {
  const content = $('#skill-preview-content');
  const title = $('#skill-preview-title');
  title.textContent = `${agent.name} - 智能体详情`;
  content.innerHTML = `
    <div class="skill-preview-section">
      <p style="color:var(--text-muted);margin:0;">${escapeHtml(agent.description || '')}</p>
    </div>
    <div class="skill-preview-section"><h4>使用方式</h4></div>
    <p style="font-size: var(--fs-sm);color:var(--text-secondary);margin:0;">
      在对话框点「+」→「技能 · 智能体」→「智能体」勾选后发送，本轮会优先委派给该智能体。
    </p>`;
  openModal('modal-skill-preview');
}

// 能力审查：只展示声明与限制，信任必须由用户点按钮确认。
async function openSkillTrustReview(skill) {
  const name = skill.name || skill.skill_name;
  try {
    const data = await API.get(`/api/skills/${encodeURIComponent(name)}/manifest`);
    const mf = data.manifest || {};
    const caps = mf.capabilities || {};
    const files = caps.files || {};
    const net = caps.network || {};
    const limits = mf.limits || {};
    const rows = [
      ['版本', `v${data.version || 1}`],
      ['文件读取', (files.read || []).join('、') || '无'],
      ['文件写入', (files.write || []).join('、') || '无'],
      ['删除文件', files.delete ? '允许' : '不允许'],
      ['联网域名', (net.domains || []).join('、') || '无'],
      ['密钥', (caps.secrets || []).join('、') || '无'],
      ['子进程', caps.subprocess && caps.subprocess.allowed ? '允许' : '不允许'],
      ['超时 / 内存', `${limits.timeout_seconds || 60}s / ${limits.memory_mb || 512}MB`],
    ];
    const content = $('#skill-preview-content');
    $('#skill-preview-title').textContent = `${name} - 能力审查`;
    content.innerHTML = `
      <div class="skill-preview-section">
        <p style="color:var(--text-muted);margin:0 0 10px;">${escapeHtml(data.manifest_summary || '')}</p>
        <div class="skill-trust-grid">
          ${rows.map(([k, v]) => `<div class="skill-trust-key">${escapeHtml(k)}</div><div class="skill-trust-val">${escapeHtml(String(v))}</div>`).join('')}
        </div>
      </div>
      <div class="skill-preview-section">
        <h4>能力声明</h4>
        <label class="skill-mf-row">联网域名
          <input id="skill-mf-domains" value="${escapeAttr((net.domains || []).join(', '))}" placeholder="api.example.com, *.api.example.com">
        </label>
        <label class="skill-mf-row">超时（秒）
          <input id="skill-mf-timeout" type="number" min="1" max="600" value="${Number(limits.timeout_seconds || 60)}">
        </label>
        <label class="skill-mf-row">内存（MB）
          <input id="skill-mf-memory" type="number" min="64" max="4096" value="${Number(limits.memory_mb || 512)}">
        </label>
        <label class="skill-mf-row skill-mf-check">
          <input id="skill-mf-delete" type="checkbox" ${files.delete ? 'checked' : ''}> 允许删除工作区文件
        </label>
        <label class="skill-mf-row skill-mf-check">
          <input id="skill-mf-docker" type="checkbox" ${mf.runtime === 'docker' ? 'checked' : ''}> 使用 Docker 隔离运行
        </label>
        <label class="skill-mf-row">可读目录
          <input id="skill-mf-read" value="${escapeAttr((files.read || []).join(', '))}" placeholder="workspace, skill_dir, tmp">
        </label>
        <label class="skill-mf-row">可写目录
          <input id="skill-mf-write" value="${escapeAttr((files.write || []).join(', '))}" placeholder="workspace, skill_dir, tmp">
        </label>
        <label class="skill-mf-row">可用密钥
          <input id="skill-mf-secrets" value="${escapeAttr((caps.secrets || []).join(', '))}" placeholder="qweather_api_key">
        </label>
        <label class="skill-mf-row skill-mf-check">
          <input id="skill-mf-subprocess" type="checkbox" ${caps.subprocess && caps.subprocess.allowed ? 'checked' : ''}> 允许子进程（仅 Docker）
        </label>
        <button class="btn-secondary" id="skill-mf-save">保存能力声明</button>
      </div>
      <div class="skill-preview-section">
        <p style="font-size:var(--fs-sm);color:var(--text-secondary);margin:0 0 10px;">
          信任只对当前版本生效；之后修改代码或能力会重新要求审查。删除 Skill 仍然单独确认。
        </p>
        ${data.trusted
          ? `<div class="skill-trust-current">当前版本 v${data.version || 1} 已信任</div>
             <button class="btn-secondary skill-trust-revoke" id="skill-trust-revoke">取消信任</button>`
          : `<button class="btn-primary" id="skill-trust-confirm">信任此版本</button>`}
      </div>`;
    openModal('modal-skill-preview');
    const saveBtn = $('#skill-mf-save');
    if (saveBtn) saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      try {
        const nextCaps = JSON.parse(JSON.stringify(caps || {}));
        nextCaps.files = nextCaps.files || {};
        nextCaps.files.delete = !!($('#skill-mf-delete') || {}).checked;
        nextCaps.network = nextCaps.network || {};
        nextCaps.network.domains = ($('#skill-mf-domains').value || '')
          .split(',').map(x => x.trim()).filter(Boolean);
        nextCaps.files.read = ($('#skill-mf-read').value || '').split(',').map(x => x.trim()).filter(Boolean);
        nextCaps.files.write = ($('#skill-mf-write').value || '').split(',').map(x => x.trim()).filter(Boolean);
        nextCaps.secrets = ($('#skill-mf-secrets').value || '').split(',').map(x => x.trim()).filter(Boolean);
        nextCaps.subprocess = nextCaps.subprocess || {};
        nextCaps.subprocess.allowed = !!($('#skill-mf-subprocess') || {}).checked;
        await API.put(`/api/skills/${encodeURIComponent(name)}/manifest`, {
          runtime: ($('#skill-mf-docker') || {}).checked ? 'docker' : 'python',
          capabilities: nextCaps,
          limits: {
            timeout_seconds: Number(($('#skill-mf-timeout') || {}).value) || 60,
            memory_mb: Number(($('#skill-mf-memory') || {}).value) || 512,
          },
        });
        showToast('能力声明已保存，请重新审查并信任新版本', 'success');
        await loadSkills();
        closeModal('modal-skill-preview');
      } catch (e) {
        saveBtn.disabled = false;
        showToast(`保存失败: ${e.message}`, 'error');
      }
    });
    const revokeBtn = $('#skill-trust-revoke');
    if (revokeBtn) revokeBtn.addEventListener('click', async () => {
      revokeBtn.disabled = true;
      try {
        await API.del(`/api/skills/${encodeURIComponent(name)}/trust`);
        showToast(`已取消「${name}」的信任`, 'success');
        await loadSkills();
        closeModal('modal-skill-preview');
      } catch (e) {
        revokeBtn.disabled = false;
        showToast(`取消信任失败: ${e.message}`, 'error');
      }
    });
    const btn = $('#skill-trust-confirm');
    if (btn) btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        await API.post(`/api/skills/${encodeURIComponent(name)}/trust`, {
          version: data.version, code_hash: data.code_hash,
        });
        showToast(`已信任「${name}」v${data.version || 1}`, 'success');
        closeModal('modal-skill-preview');
        await loadSkills();
      } catch (e) {
        btn.disabled = false;
        showToast(`信任失败: ${e.message}`, 'error');
      }
    });
  } catch (e) {
    showToast(`读取能力清单失败: ${e.message}`, 'error');
  }
}

// ===== 卸载（软删：备份进回收站，保留 30 天可恢复）=====
async function uninstallUserSkill(skill) {
  const name = skill.name || skill.skill_name;
  if (!confirm(`卸载「${name}」？\n\n卸载后进入回收站保留 30 天，期间可从回收站恢复。`)) return;
  try {
    await API.del(`/api/skills/upload/${encodeURIComponent(name)}`);
    showToast(`技能「${name}」已卸载`, 'success');
    await loadSkills();
    // 输入框旁的技能面板是另一份数据（_skillPanelData），开着就同步刷
    if (_skillPanelOpen && typeof loadSkillPanel === 'function') loadSkillPanel();
    if (!$('#skill-trash-panel').classList.contains('hidden')) loadSkillTrash();
  } catch (e) {
    showToast(`卸载失败: ${e.message}`, 'error');
  }
}

// ===== 回收站 =====
function toggleSkillTrash() {
  const panel = $('#skill-trash-panel');
  if (!panel) return;
  if (panel.classList.contains('hidden')) {
    panel.classList.remove('hidden');
    loadSkillTrash();
  } else {
    panel.classList.add('hidden');
  }
}

async function loadSkillTrash() {
  // ⚠️ $ 是 querySelector 语义，必须带 #。曾写成 $('skill-trash-list')，
  //    查不到元素 → 这里直接 return，界面永远停在静态的「加载中...」，且不报错。
  const box = $('#skill-trash-list');
  if (!box) return;
  box.innerHTML = '<p class="loading-text">加载中...</p>';
  try {
    const data = await API.get('/api/skills/trash');
    const items = data.items || [];
    if (items.length === 0) {
      box.innerHTML = '<p class="loading-text" style="padding:12px;">回收站为空</p>';
      return;
    }
    box.innerHTML = items.map(it => `
      <div id="skill-trash-item">
        <span class="trash-name">
          <span class="skill-badge ${badgeColor(it.name)}">${escapeHtml(badgeInitial(it.name))}</span>
          <span>${escapeHtml(it.name)}${it.risk_level === 'medium' ? ' <span class="skill-meta">敏感操作</span>' : ''}</span>
        </span>
        <span>
          <span class="trash-meta">${escapeHtml(it.deleted_at || '')}</span>
          <button class="skill-mg-ghostbtn" data-trash-restore="${escapeAttr(it.name)}" style="margin-left:8px;">恢复</button>
          <button class="skill-mg-ghostbtn skill-trash-del" data-trash-delete="${escapeAttr(it.backup)}"
                  data-trash-name="${escapeAttr(it.name)}" style="margin-left:6px;">彻底删除</button>
        </span>
      </div>`).join('');
    box.querySelectorAll('[data-trash-delete]').forEach(btn => {
      btn.addEventListener('click', () => {
        deleteTrashItem(btn.dataset.trashDelete, btn.dataset.trashName, btn);
      });
    });
    box.querySelectorAll('[data-trash-restore]').forEach(btn => {
      btn.addEventListener('click', async () => {
        try {
          await API.post(`/api/skills/upload/${encodeURIComponent(btn.dataset.trashRestore)}/restore`, {});
          showToast(`技能「${btn.dataset.trashRestore}」已恢复`, 'success');
          await loadSkills();
          await loadSkillTrash();
        } catch (e) {
          showToast(`恢复失败: ${e.message}`, 'error');
        }
      });
    });
  } catch (e) {
    box.innerHTML = `<p class="loading-text" style="color:var(--danger);">加载失败: ${escapeHtml(e.message)}</p>`;
  }
}

function exportSkill(skill) {
  const name = skill.name || skill.skill_name || '';
  if (!name) return;
  // 走 <a download>：浏览器会带上 Cookie，且失败时能落到后端统一的 JSON 错误里
  const a = document.createElement('a');
  a.href = `/api/skills/export/${encodeURIComponent(name)}`;
  a.download = `${name}.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  showToast(`正在导出「${name}」`, 'success');
}

async function deleteTrashItem(backup, name, btn) {
  if (!confirm(`彻底删除「${name}」的备份？\n\n此操作不可恢复（不是移入回收站，而是直接删除）。`)) return;
  if (btn) btn.disabled = true;
  try {
    await API.del(`/api/skills/trash/${encodeURIComponent(backup)}`);
    showToast(`「${name}」的备份已彻底删除`, 'success');
    await loadSkillTrash();
  } catch (e) {
    showToast(`删除失败: ${e.message}`, 'error');
    if (btn) btn.disabled = false;
  }
}

async function toggleSkill(skill, isSystem, btn) {
  const name = skill.name || skill.skill_name;
  const enable = skill.enabled === false;   // 当前禁用 → 点击后启用

  if (btn) btn.disabled = true;
  try {
    await API.put('/api/skills/0/toggle', { name, enabled: enable });
    // 后端成功后再落本地状态，避免"界面变了但实际没生效"
    const list = isSystem ? _skillData.system : _skillData.user;
    const item = list.find(s => (s.name || s.skill_name) === name);
    if (item) item.enabled = enable;
    skill.enabled = enable;
    renderSkillList();
    if (_skillPanelOpen && typeof loadSkillPanel === 'function') loadSkillPanel();
    showToast(`技能「${name}」已${enable ? '启用' : '禁用'}`, 'success');
  } catch (e) {
    if (btn) btn.disabled = false;
    showToast(`操作失败: ${e.message}`, 'error');
  }
}

async function previewSkill(skill, isSystem) {
  const name = typeof skill === 'string' ? skill : (skill.name || skill.skill_name);
  const content = $('#skill-preview-content');
  const title = $('#skill-preview-title');
  title.textContent = `${name} - 技能详情`;
  content.innerHTML = '<p class="loading-text">加载中...</p>';
  openModal('modal-skill-preview');

  try {
    let url;
    if (isSystem) {
      url = `/api/skills/system/${encodeURIComponent(name)}`;
    } else if (skill && skill.id) {
      url = `/api/skills/${skill.id}`;
    } else {
      // 文件系统用户技能没有数据库 id，按名称查
      url = `/api/skills/user/${encodeURIComponent(name)}`;
    }
    renderSkillPreview(await API.get(url));
  } catch (e) {
    content.innerHTML = `<p class="loading-text" style="color:var(--danger);">加载失败: ${escapeHtml(e.message)}</p>`;
  }
}

function formatSkillParams(params) {
  if (!params || typeof params !== 'object') return '无参数';
  // 兼容两种结构：{name: {...}} 或 JSON Schema {type:'object', properties:{...}}
  const props = params.properties && typeof params.properties === 'object'
    ? params.properties : params;
  const required = Array.isArray(params.required) ? params.required : [];
  const keys = Object.keys(props).filter(k => k !== 'type' && k !== 'required');
  if (keys.length === 0) return '无参数';
  return keys.map(k => {
    const v = props[k];
    const desc = v && typeof v === 'object' ? (v.description || '') : '';
    const mark = required.includes(k) ? '*' : '';
    return `${k}${mark}${desc ? ': ' + desc : ''}`;
  }).join(', ');
}

function renderSkillPreview(data) {
  const content = $('#skill-preview-content');
  const scripts = Array.isArray(data.scripts) ? data.scripts : [];

  let html = '';
  if (data.description) {
    html += `<div class="skill-preview-section">
      <p style="color:var(--text-muted);margin:0;">${escapeHtml(data.description)}</p>
    </div>`;
  }

  // SKILL.md 正文（此前完全没渲染，用户技能预览等于一片空白）
  const instructions = data.instructions || '';
  if (instructions) {
    html += `<div class="skill-preview-section">
      <h4>技能说明</h4>
    </div>
    <div class="skill-preview-script">
      <div style="padding:8px 12px;">
        <pre style="white-space:pre-wrap;">${escapeHtml(instructions)}</pre>
      </div>
    </div>`;
  }

  html += `<div class="skill-preview-section">
    <h4>脚本列表 (${scripts.length})</h4>
  </div>`;

  if (scripts.length === 0) {
    html += '<p class="loading-text">暂无脚本</p>';
  } else {
    html += scripts.map((s, i) => {
      const code = s.execution_code || s.code || s.source || '';
      const paramStr = formatSkillParams(s.parameters);
      return `
        <div class="skill-preview-script">
          <h4>${i + 1}. ${escapeHtml(s.name || '脚本')}</h4>
          <div style="padding:8px 12px;">
            ${s.description ? `<p style="color:var(--text-muted);font-size: var(--fs-sm);margin:0 0 6px;">${escapeHtml(s.description)}</p>` : ''}
            <p style="font-size: var(--fs-xs);color:var(--text-muted);margin:0 0 6px;">参数: ${escapeHtml(paramStr)}</p>
            ${code ? `<pre>${escapeHtml(code)}</pre>` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  content.innerHTML = html;
}

// 翻页按钮只改页码并重渲染；禁用态由 renderSkillList 统一算，避免两处各写一份
document.addEventListener('DOMContentLoaded', () => {
  const prev = $('#skill-page-prev');
  const next = $('#skill-page-next');
  if (prev) prev.addEventListener('click', () => {
    if (_skillPage > 1) { _skillPage--; renderSkillList(); }
  });
  if (next) next.addEventListener('click', () => {
    _skillPage++; renderSkillList();
  });
});

// ===== 云文件选择器 =====
