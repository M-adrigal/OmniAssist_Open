/* 24-agent-presets.js — Agent 预设（标准模式 / PTC 模式）
 *
 * 三块 UI：
 * 1. 设置 → Agent 预设：两张卡片，点卡片设为「新任务默认」，底部链接开详情；
 * 2. 详情弹窗：模式说明 / 如何使用（示例任务 + 预期产出）；
 * 3. 输入框工具条 chip：只改当前会话的预设（跟随默认 / 标准 / PTC）。
 *
 * 文案全部来自 GET /api/agent-presets，前端不维护第二份。
 */
let _agentPresets = [];
let _presetDefault = 'standard';
let _presetDetailId = 'standard';
let _presetDetailTab = 'info';
let _presetLoaded = false;
let _presetSessionRaw = '';

function _presetById(id) {
  return _agentPresets.find((p) => p.id === id) || _agentPresets[0] || null;
}

function _presetLabel(id) {
  const p = _presetById(id);
  return p ? p.name : '标准模式';
}

/** 拉取预设定义与当前值；force 时忽略缓存（切会话/改默认后）。 */
async function loadAgentPresets(force) {
  if (_presetLoaded && !force) return;
  const sid = (typeof state !== 'undefined' && state.currentSessionId) ? state.currentSessionId : '';
  const qs = sid ? '?session_id=' + encodeURIComponent(sid) : '';
  const r = await API.get('/api/agent-presets' + qs);
  _agentPresets = (r && r.presets) || [];
  _presetDefault = (r && (r.default || r.current)) || 'standard';
  _presetSessionRaw = (r && r.session_preset) || '';
  _presetLoaded = _agentPresets.length > 0;
}

/** 设置页入口：切到「Agent 预设」时调用。 */
function initAgentPresets() {
  const page = $('#preset-page');
  if (!page) return;
  if (!_presetLoaded) {
    page.innerHTML = '<div class="preset-loading">加载中…</div>';
    loadAgentPresets().then(renderPresetPage).catch((e) => {
      page.innerHTML = '<div class="preset-loading">加载失败：' + escapeHtml(e.message || '未知错误') + '</div>';
    });
    return;
  }
  renderPresetPage();
}

function renderPresetPage() {
  const page = $('#preset-page');
  if (!page) return;
  const cards = _agentPresets.map((p) => {
    const isDefault = p.id === _presetDefault;
    // 非默认卡片的徽标固定「内置」：标准模式的 tag 本身就是「新任务默认」，
    // 直接拿 tag 兜底会出现两张卡都写「新任务默认」。
    const badge = isDefault
      ? '<span class="preset-badge preset-badge-default">新任务默认</span>'
      : '<span class="preset-badge">内置</span>';
    return `
      <article class="preset-card${isDefault ? ' active' : ''}" data-preset-card="${escapeHtml(p.id)}" role="button" tabindex="0">
        <div class="preset-card-head">
          <h4>${escapeHtml(p.name)}</h4>
          ${badge}
          <span class="preset-slug">${escapeHtml(p.slug || p.id)}</span>
        </div>
        <p class="preset-card-summary">${escapeHtml(p.summary || '')}</p>
        <div class="preset-card-foot">
          <button type="button" class="preset-link" data-preset-doc="${escapeHtml(p.id)}" data-preset-tab="info">模式说明</button>
          <button type="button" class="preset-link" data-preset-doc="${escapeHtml(p.id)}" data-preset-tab="how">如何使用</button>
          <span class="preset-doc-icon" aria-hidden="true">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/></svg>
          </span>
        </div>
      </article>`;
  }).join('');

  page.innerHTML = `
    <p class="preset-page-sub">选择 Agent 的工具和工作方式。日常任务用「标准模式」，扩展批量处理能力用「PTC 模式」。</p>
    <div class="preset-group-title">内置</div>
    <div class="preset-grid">${cards}</div>`;
}

async function selectPresetDefault(id) {
  const p = _presetById(id);
  if (!p || id === _presetDefault) return;
  try {
    await API.put('/api/agent-presets/default', { preset: id });
    _presetDefault = id;
    renderPresetPage();
    updatePresetChip(true).catch(() => {});
    showToast('已设为新任务默认：' + p.name, 'success');
  } catch (e) {
    showToast('设置失败：' + (e.message || '未知错误'), 'error');
  }
}

function openPresetDetail(id, tab) {
  _presetDetailId = id || _presetDefault;
  _presetDetailTab = tab === 'how' ? 'how' : 'info';
  renderPresetDetail();
  openModal('modal-preset-detail');
}

function renderPresetDetail() {
  const p = _presetById(_presetDetailId);
  if (!p) return;
  const title = $('#preset-detail-title');
  const sub = $('#preset-detail-sub');
  const body = $('#preset-detail-body');
  const defBtn = $('#preset-detail-default');
  if (title) title.textContent = p.name;
  if (sub) {
    sub.textContent = p.id === 'ptc'
      ? '新建任务时选择「PTC 模式」，说明输入文件、处理规则和输出格式。代码由 Agent 编写。'
      : `新建任务时选择「${p.name}」，说明要完成什么、相关文件在哪里，以及怎样判断任务完成。`;
  }
  $$('#modal-preset-detail .preset-tab').forEach((t) => {
    t.classList.toggle('active', t.dataset.presetTab === _presetDetailTab);
  });

  if (body) {
    if (_presetDetailTab === 'how') {
      body.innerHTML = (p.examples || []).map((ex) => `
        <div class="preset-example">
          <div class="preset-example-head">
            <h5>${escapeHtml(ex.title)}</h5>
            <span class="preset-example-badge">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/></svg>
              示例任务
            </span>
          </div>
          <p class="preset-example-prompt">${escapeHtml(ex.prompt)}</p>
          <p class="preset-example-expected"><span>预期产出：</span>${escapeHtml(ex.expected)}</p>
        </div>`).join('');
    } else {
      body.innerHTML = (p.sections || []).map((sec) => `
        <section class="preset-section">
          <h5>${escapeHtml(sec.title)}</h5>
          <p>${escapeHtml(sec.body).replace(/\n/g, '<br>')}</p>
        </section>`).join('');
    }
  }

  if (defBtn) {
    const isDefault = p.id === _presetDefault;
    defBtn.disabled = isDefault;
    defBtn.textContent = isDefault ? '当前默认' : '设为新任务默认';
  }
}

/** 输入框 chip：显示当前会话生效的预设；菜单可切换会话级预设。 */
async function updatePresetChip(force) {
  const btn = $('#btn-preset');
  if (!btn) return;
  try {
    await loadAgentPresets(force === true || !_presetLoaded);
    const sid = (typeof state !== 'undefined' && state.currentSessionId) ? state.currentSessionId : '';
    let current = _presetDefault;
    _presetSessionRaw = '';
    if (sid) {
      const r = await API.get('/api/agent-presets?session_id=' + encodeURIComponent(sid));
      current = (r && r.current) || _presetDefault;
      _presetSessionRaw = (r && r.session_preset) || '';
      if (r && r.default) _presetDefault = r.default;
    }
    btn.dataset.preset = current;
    const label = $('#preset-label');
    if (label) label.textContent = _presetLabel(current);
    btn.classList.toggle('ptc', current === 'ptc');
    $$('#preset-menu .preset-menu-item').forEach((item) => {
      item.classList.toggle('active', (item.dataset.presetChoice || '') === _presetSessionRaw);
    });
  } catch (e) {
    /* chip 失败不打断主流程 */
  }
}

async function setSessionPreset(pid) {
  const sid = (typeof state !== 'undefined' && state.currentSessionId) ? state.currentSessionId : '';
  if (!sid) {
    // 没有会话时（欢迎页）没有「本会话」可改：选中某个预设就落到用户默认，
    // 「跟随默认」在这里没有意义，提示即可。之前直接报错，看起来像切换没反应。
    if (!pid) {
      _closePresetMenu();
      showToast('当前没有会话；新任务会使用默认预设', 'info');
      return;
    }
    try {
      await API.put('/api/agent-presets/default', { preset: pid });
      _presetDefault = pid;
      _closePresetMenu();
      await updatePresetChip();
      showToast('已设为新任务默认：' + _presetLabel(pid), 'success');
    } catch (e) {
      showToast('设置失败：' + (e.message || '未知错误'), 'error');
    }
    return;
  }
  try {
    const r = await API.put('/api/sessions/' + encodeURIComponent(sid) + '/preset', { preset: pid });
    _presetSessionRaw = pid;
    if (r && r.effective) _presetDefault = r.effective;
    _closePresetMenu();
    await updatePresetChip();
    showToast(pid ? ('本会话已切换为：' + _presetLabel(pid)) : '本会话已跟随默认预设', 'success');
  } catch (e) {
    showToast('切换失败：' + (e.message || '未知错误'), 'error');
  }
}

function _closePresetMenu() {
  const menu = $('#preset-menu');
  const btn = $('#btn-preset');
  if (menu) menu.classList.add('hidden');
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

function initPresetChip() {
  const btn = $('#btn-preset');
  const menu = $('#preset-menu');
  if (!btn || !menu) return;

  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    const open = menu.classList.toggle('hidden') === false;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      const r = btn.getBoundingClientRect();
      menu.style.left = Math.max(12, Math.min(r.left, window.innerWidth - 300)) + 'px';
      menu.style.bottom = (window.innerHeight - r.top + 8) + 'px';
      updatePresetChip().catch(() => {});
    }
  });

  menu.addEventListener('click', (e) => {
    const t = evTarget(e);
    if (!t) return;
    const choice = t.closest('[data-preset-choice]');
    if (choice) {
      setSessionPreset(choice.dataset.presetChoice || '');
      return;
    }
    if (t.closest('[data-preset-detail-link]')) {
      _closePresetMenu();
      openPresetDetail(_presetDefault, 'info');
    }
  });

  document.addEventListener('click', (e) => {
    const t = evTarget(e);
    if (t && !t.closest('#preset-menu') && !t.closest('#btn-preset')) _closePresetMenu();
  });

  // 设置页卡片与链接（事件委托，渲染前后都有效）
  document.addEventListener('click', (e) => {
    const t = evTarget(e);
    if (!t) return;
    const docLink = t.closest('[data-preset-doc]');
    if (docLink) {
      e.stopPropagation();
      openPresetDetail(docLink.dataset.presetDoc, docLink.dataset.presetTab);
      return;
    }
    const card = t.closest('[data-preset-card]');
    if (card) selectPresetDefault(card.dataset.presetCard);
  });

  $$('#modal-preset-detail .preset-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      _presetDetailTab = tab.dataset.presetTab === 'how' ? 'how' : 'info';
      renderPresetDetail();
    });
  });

  const defBtn = $('#preset-detail-default');
  if (defBtn) {
    defBtn.addEventListener('click', async () => {
      await selectPresetDefault(_presetDetailId);
      renderPresetDetail();
    });
  }

  updatePresetChip().catch(() => {});
}

document.addEventListener('DOMContentLoaded', initPresetChip);
