/* 10-model-switch.js
 * 模型切换：聊天工具栏模型菜单、思考模式开关
 *
 * 由 static/app.js 拆分而来（原第 3613-3810 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
let _chatModels = [];
let _chatResolved = {};
let _pendingSwitch = null;

/* ===== 推理强度 =====
 * 四档：关 / 低 / 高 / 最高，与后端 thinking_mode（off/low/high/max）一一对应。
 * max 不是"凑数的第四档"：DeepSeek 的 reasoning_effort 本身就支持 max（顶格、
 * 默认 max_tokens 放宽到 128K）；不支持 max 的厂商由网关按模型上限落回 high
 * （见 model_gateway.build_params），不会把一个会 400 的值发出去。
 */
const THINK_MODES = ['off', 'low', 'high', 'max'];
// 与模型厂商的枚举同名，不做中文化：reasoning_effort 的原词就是 low/high/max，
// 界面上叫「最高」会让人以为是另一个参数。Off 是关掉思考（thinking_mode=off）。
const THINK_LABELS = { off: 'Off', low: 'Low', high: 'High', max: 'Max' };
const THINK_SHORT = THINK_LABELS;
const THINK_LAST = THINK_MODES.length - 1;
let _thinkFrom = null;   // 拖动/点轨道之前所在的档位：保存失败要能退回去

function _thinkMode() {
  return THINK_MODES.includes(state.thinkingMode) ? state.thinkingMode : 'low';
}

/**
 * 思考内容是否要展示。低档只在内部思考、不把过程铺在界面上（省 token 也省屏幕），
 * 高的两档都展示。写在函数里而不是每处各写一份数组 —— 加档位时只需要改这一行。
 */
function thinkShowsContent() {
  const m = _thinkMode();
  return m === 'high' || m === 'max';
}

/**
 * 单点渲染：触发器上的强度字、面板大字、滑块位置、刻度点、localStorage。
 *
 * @param {number} [previewPos] 拖动中的连续位置（0..3）。传了它表示"手指还在拖"：
 *        只把圆点/填充画到该位置，不同步滑杆的 value（同步会把拖动打断）、不写
 *        localStorage（每帧写一次没必要）。
 */
function updateThinkingModeUI(previewPos) {
  const mode = _thinkMode();
  state.thinkingMode = mode;
  const idx = THINK_MODES.indexOf(mode);
  const preview = typeof previewPos === 'number' && !isNaN(previewPos);

  const eff = $('#model-effort');
  if (eff) {
    eff.textContent = THINK_SHORT[mode];
    eff.dataset.mode = mode;
  }

  const name = $('#mm-effort-name');
  if (name) name.textContent = THINK_LABELS[mode];

  const slider = $('#mm-slider');
  if (slider) {
    const pos = preview ? previewPos : idx;
    // 三位小数：与 CSS 里刻度点的 33.333% / 66.667% 对齐，也避免浮点长尾；
    // 再 parseFloat 去掉 100.000 这种尾零
    const pct = parseFloat((pos / THINK_LAST * 100).toFixed(3));
    slider.style.setProperty('--p', pct + '%');
  }

  const range = $('#mm-range');
  if (range) {
    if (!preview && range.value !== String(idx)) range.value = String(idx);
    range.setAttribute('aria-valuetext', THINK_LABELS[mode]);
  }

  // 当前档那一点被圆点盖着，所以只点亮它左边的（严格小于）
  document.querySelectorAll('#mm-slider .mm-slider-ticks i').forEach(t => {
    t.classList.toggle('on', THINK_MODES.indexOf(t.dataset.think) < idx);
  });

  if (!preview) {
    try { localStorage.setItem('thinkingMode', mode); } catch (e) { /* 隐私模式忽略 */ }
  }
}

function _thinkIdxFromRange() {
  const range = $('#mm-range');
  const raw = range ? parseFloat(range.value) : NaN;
  const n = isNaN(raw) ? THINK_MODES.indexOf(_thinkMode()) : Math.round(raw);
  return Math.max(0, Math.min(THINK_LAST, n));
}

// 拖动中：圆点跟手（连续），大字跟最近的档位（文字先给出反馈）。
// 真正落库在 change —— 一次拖动会连发几十个 input，每个都发请求没有意义。
function onThinkSliderInput() {
  const range = $('#mm-range');
  if (!range) return;
  const raw = parseFloat(range.value);
  if (isNaN(raw)) return;

  const slider = $('#mm-slider');
  if (slider) slider.classList.add('dragging');

  const next = THINK_MODES[_thinkIdxFromRange()];
  if (next !== state.thinkingMode) {
    if (!_thinkFrom) _thinkFrom = state.thinkingMode;
    state.thinkingMode = next;
  }
  updateThinkingModeUI(raw);
}

// 松手：吸附到整档，发起保存。吸附靠重新开过渡实现 —— .dragging 一去掉，
// 圆点就从手指松开的位置滑到档位点，这就是"吸入"的那一下。
async function onThinkSliderChange() {
  const slider = $('#mm-slider');
  if (slider) slider.classList.remove('dragging');

  const range = $('#mm-range');
  const idx = _thinkIdxFromRange();
  if (range && range.value !== String(idx)) range.value = String(idx);

  const prev = _thinkFrom;
  _thinkFrom = null;
  updateThinkingModeUI();

  const next = _thinkMode();
  if (!prev || prev === next) return;
  try {
    await API.put('/api/config', { thinking_mode: next });
  } catch (err) {
    state.thinkingMode = prev;
    updateThinkingModeUI();
    showToast('保存思考设置失败: ' + err.message, 'error');
  }
}

// 键盘：range 是 step="any"，方向键默认只挪 1%，形同无反应，
// 这里改成整档跳（←/→/↑/↓、Home、End）
function onThinkSliderKey(e) {
  const step = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 };
  let target = null;
  if (e.key in step) target = THINK_MODES.indexOf(state.thinkingMode) + step[e.key];
  else if (e.key === 'Home') target = 0;
  else if (e.key === 'End') target = THINK_LAST;
  if (target === null) return;

  e.preventDefault();
  target = Math.max(0, Math.min(THINK_LAST, target));
  if (THINK_MODES[target] === state.thinkingMode) return;

  _thinkFrom = _thinkFrom || state.thinkingMode;
  state.thinkingMode = THINK_MODES[target];
  const range = $('#mm-range');
  if (range) range.value = String(target);
  updateThinkingModeUI();
  onThinkSliderChange();
}

function showEffortView() {
  const effort = $('#mm-view-effort');
  const models = $('#mm-view-models');
  if (models) models.classList.add('hidden');
  if (effort) effort.classList.remove('hidden');
  updateThinkingModeUI();
}

function showModelsView() {
  renderModelMenuList();
  const effort = $('#mm-view-effort');
  const models = $('#mm-view-models');
  if (effort) effort.classList.add('hidden');
  if (models) models.classList.remove('hidden');
  const list = $('#model-menu-list');
  if (list) {
    list.scrollTop = 0;
    const act = list.querySelector('.mm-item.active');
    if (act) act.scrollIntoView({ block: 'nearest' });
  }
}

async function refreshChatModelBadge() {
  const label = $('#model-label');
  if (!label) return;
  try {
    const sid = state.currentSessionId || '';
    const url = '/api/config/models' + (sid ? `?session_id=${encodeURIComponent(sid)}` : '');
    const data = await API.get(url);
    _chatModels = data.models || [];
    _chatResolved = data.resolved || {};
    // 管理员把模型全部隐藏时，这里必须说「无可用模型」——
    // 之前会显示上次选中的那个（已下架）模型名，看着像能用。
    const _hasModels = (_chatModels || []).length > 0;
    label.textContent = _hasModels ? (_chatResolved.display_name || '模型') : '无可用模型';
    // 面板里的模型行与触发器同一文案：两处不同步时，改完模型打开面板会看到旧名字
    const rowName = $('#mm-model-row-name');
    if (rowName) rowName.textContent = label.textContent;
    const btn = $('#btn-model');
    if (btn) {
      btn.classList.toggle('model-unavailable', !_hasModels);
      if (!_hasModels) {
        btn.title = '管理员未开放任何模型，请联系管理员开通';
      } else {
        const who = _chatResolved.owner === 'user' ? '（自配 Key）' : '';
        btn.title = `${_chatResolved.display_name || '未配置模型'} · ${_chatResolved.provider_name || ''}${who}`;
      }
    }
  } catch (e) {
    label.textContent = '模型';
    const rowName = $('#mm-model-row-name');
    if (rowName) rowName.textContent = '模型';
  }
}

// 列表首字图标：显示名首字符（英文取大写），代替厂商 logo——没有可用的 logo 资源，
// 首字符至少能让用户按「同一个模型族」快速扫读，且不会引入外部图片依赖。
function _modelInitial(name) {
  const s = (name || '').trim();
  if (!s) return '·';
  const ch = Array.from(s)[0];   // 用 Array.from 取首个完整字符，避免 emoji 被切成半个代理对
  return /[a-z]/i.test(ch) ? ch.toUpperCase() : ch;
}

function closeModelMenu() {
  const m = $('#model-menu');
  if (m) m.classList.add('hidden');
  const btn = $('#btn-model');
  if (btn) btn.classList.remove('open');
}

function renderModelMenuList() {
  const list = $('#model-menu-list');
  if (!list) return;

  if (!_chatModels.length) {
    list.innerHTML = '<div class="mm-empty">没有可用模型<br>'
      + '<span>点下方「配置自定义模型」添加，或联系管理员开通</span></div>';
    return;
  }

  const curId = _chatResolved.entry_id;
  list.innerHTML = _chatModels.map(x => {
    const active = x.entry_id === curId;
    const tags = [
      `<span class="mm-tag${x.owner === 'user' ? ' mm-tag-user' : ''}">`
      + (x.owner === 'user' ? '自配' : '平台') + '</span>',
    ];
    if (x.is_default) tags.push('<span class="mm-tag">默认</span>');

    // 右侧数值位：选中项放勾；其余放上下文长度（没有倍率数据，不用假数字占位）
    const right = active
      ? '<svg class="mm-check" width="16" height="16" viewBox="0 0 24 24" fill="none" '
        + 'stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">'
        + '<path d="M20 6L9 17l-5-5"/></svg>'
      : `<span class="mm-ctx">${escapeHtml(x.context_limit || '—')}</span>`;

    return `<button type="button" class="mm-item${active ? ' active' : ''}" `
      + `data-entry="${x.entry_id}" title="${escapeAttr(x.model_id || x.display_name || '')}">`
      + `<span class="mm-ico">${escapeHtml(_modelInitial(x.display_name))}</span>`
      + '<span class="mm-text">'
      + `<span class="mm-name">${escapeHtml(x.display_name)}</span>`
      + `<span class="mm-tags">${tags.join('')}</span>`
      + '</span>'
      + right
      + '</button>';
  }).join('');
}

function openModelMenu() {
  const m = $('#model-menu');
  if (!m) return;
  if (!m.classList.contains('hidden')) { closeModelMenu(); return; }

  // 每次打开都落回第一层（强度）：从上次停的模型列表里打开，
  // 会让人以为「这个面板就是模型列表」，强度那层永远发现不了。
  showEffortView();
  m.classList.remove('hidden');
  const btn = $('#btn-model');
  if (btn) {
    btn.classList.add('open');
    anchorMenuToTrigger(m, btn);
  }
}

/**
 * 面板右缘对齐模型触发器的右缘。
 *
 * 不写死 CSS right：工具栏上按钮增减会让偏移量漂。也不贴工具栏右缘（right:0）——
 * 那会正好压在发送按钮上方，看起来像从发送键弹出来的，而它的锚点明明是模型名。
 *
 * 触发器的右缘要用 rect 差算，不能用 offsetLeft/clientWidth 组合：那两个含/不含
 * padding 的口径不一致，工具栏一旦加右内边距就会差几像素。
 */
function anchorMenuToTrigger(m, btn) {
  const tb = btn.offsetParent;
  if (!tb || !tb.getBoundingClientRect) return;
  const fromRight = Math.round(tb.getBoundingClientRect().right - btn.getBoundingClientRect().right);
  // 窄屏上面板比剩余空间宽：往左推会溢出容器，夹在 [0, 容器宽 - 面板宽]
  const max = Math.max(0, tb.clientWidth - m.offsetWidth);
  m.style.right = Math.min(Math.max(0, fromRight), max) + 'px';
}

async function onPickModel(entryId) {
  closeModelMenu();
  entryId = parseInt(entryId, 10);
  const target = _chatModels.find(x => x.entry_id === entryId);
  if (!target) return;
  if (_chatResolved.entry_id === entryId) return;

  // 还没有会话：不存在「本会话」可切，直接改默认模型，不弹成本提示（还没开始花钱）
  if (!state.currentSessionId) {
    try {
      await API.put('/api/config/current-model', { entry_id: entryId });
      showToast('默认模型已更新', 'success');
      await refreshChatModelBadge();
    } catch (e) {
      showToast('切换失败: ' + e.message, 'error');
    }
    return;
  }

  _pendingSwitch = target;
  const fromEl = $('#switch-from-name');
  const toEl = $('#switch-to-name');
  if (fromEl) fromEl.textContent = _chatResolved.display_name || '当前模型';
  if (toEl) toEl.textContent = target.display_name;

  const meta = [];
  if (target.provider_name) meta.push(target.provider_name);
  meta.push(target.owner === 'user' ? '自配 Key' : '平台 Key');
  if (target.context_limit) meta.push('上下文 ' + target.context_limit);
  const metaEl = $('#switch-to-meta');
  if (metaEl) metaEl.textContent = meta.join(' · ');

  // 切到自配模型等于把内容送到另一家的地址，这点必须当场说清楚
  const note = $('#switch-privacy-note');
  if (note) {
    if (target.owner === 'user' && target.provider_name) {
      note.textContent = `本会话的对话内容与上传文件会发送到「${target.provider_name}」。`;
      note.classList.remove('hidden');
    } else {
      note.classList.add('hidden');
    }
  }

  openModal('modal-switch-model');
}

async function confirmSwitchModel() {
  if (!_pendingSwitch) return;
  const entryId = _pendingSwitch.entry_id;
  const name = _pendingSwitch.display_name;
  const btn = $('#btn-confirm-switch-model');
  if (btn) btn.disabled = true;
  try {
    await API.put(`/api/sessions/${state.currentSessionId}/model`, { entry_id: entryId });
    _pendingSwitch = null;
    closeModal('modal-switch-model');
    showToast(`已切换到 ${name}`, 'success');
    await refreshChatModelBadge();
  } catch (e) {
    showToast('切换失败: ' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function initModelSwitchEvents() {
  const btn = $('#btn-model');
  if (btn) btn.addEventListener('click', (e) => { e.stopPropagation(); openModelMenu(); });

  const menu = $('#model-menu');
  if (menu) {
    menu.addEventListener('click', (e) => {
      const item = evTarget(e)?.closest('[data-entry]');
      if (item) onPickModel(item.dataset.entry);
    });
  }

  // 第一层 → 第二层（模型列表）
  const openModels = $('#mm-open-models');
  if (openModels) openModels.addEventListener('click', (e) => {
    e.stopPropagation();
    showModelsView();
  });

  // 第二层 → 第一层
  const back = $('#mm-back');
  if (back) back.addEventListener('click', (e) => {
    e.stopPropagation();
    showEffortView();
  });

  const range = $('#mm-range');
  if (range) {
    range.addEventListener('input', onThinkSliderInput);
    range.addEventListener('change', onThinkSliderChange);
    range.addEventListener('keydown', onThinkSliderKey);
    // pointercancel（拖动被打断，比如手势被系统接管）不会有 change，
    // 兜底把 dragging 摘掉，否则下一次移动就没有吸附动画了
    range.addEventListener('pointercancel', () => {
      const slider = $('#mm-slider');
      if (slider) slider.classList.remove('dragging');
    });
  }

  // Esc：在模型列表里先退回强度层，再按才关面板——和「一层一层退出去」一致
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const m = $('#model-menu');
    if (!m || m.classList.contains('hidden')) return;
    const models = $('#mm-view-models');
    if (models && !models.classList.contains('hidden')) {
      showEffortView();
      return;
    }
    closeModelMenu();
  });

  // 底部固定入口：进「设置 → 模型配置 · 个人」自配或改默认
  const cfgBtn = $('#mm-configure');
  if (cfgBtn) cfgBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    closeModelMenu();
    switchConfigTab('personal');
    // 内容已搬进统一设置弹窗，这里只开新弹窗，不再打开旧的空壳
    if (typeof openSettingsHub === 'function') {
      openSettingsHub('config');
      switchConfigTab('personal');   // 打开后再切 tab，确保生效
    }
  });

  document.addEventListener('click', (e) => {
    // 注意用 !(x?.closest(...)) 而不是 !x?.closest(...)：后者在"目标不是元素"
    // 时前半句是 undefined，取反得 true，会误判成"点在菜单外"而关闭菜单。
    const t = evTarget(e);
    if (t && !t.closest('#model-menu') && !t.closest('#btn-model')) closeModelMenu();
  });

  const ok = $('#btn-confirm-switch-model');
  if (ok) ok.addEventListener('click', confirmSwitchModel);
}

