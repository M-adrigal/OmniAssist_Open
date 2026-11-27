/* 11d-avatar-panel.js
 * 形象面板：预设 / 自然语言描述生成 / 颜色，应用后立刻生效。
 *
 * 生成走服务端 /api/avatar/generate（用用户自己的模型 + 官方设计提示词），
 * 拿回来的形状**还要过一遍引擎自己的校验**再上屏 —— 服务端只查结构、字符数
 * 和越界，眼睛是否压在轮廓上、孔洞朝向这些几何规则只有引擎说了算。
 */

/* 形状来自 11e-avatar-shapes.js 的 AV_SHAPE_LIB（引擎 7 个 + 官方画廊 16 个）。
 * 不能只用 OpenBotAvatar.examples：引擎只打包了 7 个，且一半是物件，看着单调。 */

// 空串 = 跟随主题强调色。取色只在 12 个色板里挑太窄，末尾那颗自定义圆盘
// 直接开系统的取色器，任何颜色都能选（官网编辑器也是这么做的）。
const AV_BODY_COLORS = [
  { value: '', label: '跟随主题' },
  { value: '#ffffff', label: '白' },
  { value: '#f2b544', label: '琥珀' },
  { value: '#ef7d3a', label: '橙' },
  { value: '#e4573d', label: '砖红' },
  { value: '#e0489b', label: '桃红' },
  { value: '#8b5cf6', label: '紫' },
  { value: '#6366f1', label: '靛' },
  { value: '#1976d2', label: '蓝' },
  { value: '#14b8a6', label: '青' },
  { value: '#10b981', label: '绿' },
  { value: '#9ca3af', label: '灰' },
];

/* 眼睛色。空串 = 引擎默认（近黑 #151515）。深色底上的白眼睛、木色系的棕眼睛
 * 是两种完全不同的气质，所以这一行不是摆设。 */
const AV_EYE_COLORS = [
  { value: '', label: '默认' },
  { value: '#ffffff', label: '白' },
  { value: '#5b3a2e', label: '棕' },
  { value: '#1d4ed8', label: '深蓝' },
  { value: '#0f766e', label: '墨绿' },
];

/* 材质。引擎只自带「平涂 / 毛绒」，玻璃是本平台叠的一层高光与边缘光，
 * 所以三个值里只有毛绒会真的换引擎参数。不改引擎、不引第二个渲染器。 */
const AV_MATERIALS = [
  { value: 'flat', label: '平涂' },
  { value: 'glass', label: '玻璃' },
  { value: 'fluffy', label: '毛绒' },
];
/* 空串 = 无背景，纯透明。它不是第三种形状，所以「底色」行要跟着收起。 */
const AV_BG_SHAPES = [
  { value: '', label: '无' },
  { value: 'circle', label: '圆形' },
  { value: 'rounded', label: '圆角方' },
];
/* 大小滑块的整数百分比，与后端 sanitize_scale 的 0.6~1.5 一致。
 * 两处各写一份是容易漂的，但一个是 UI 步长、一个是服务端边界，含义不同。 */
const AV_SCALE_MIN = 60, AV_SCALE_MAX = 150;

// 面板里"还没保存"的选择。definition 为 null 表示用默认形象
let _avDraft = {
  definition: null, color: '', eyeColor: '',
  material: 'fluffy', scale: 1, bgShape: '', bgColor: '',
};
// 预览用的姿态。面板里可以逐个试，不写回服务端（姿态是运行态，不是形象的一部分）
let _avState = 'idle';
// 预览用的表情。null = 随姿态（idle/done 笑眼，其余中性），点胶囊后固定成用户选的
let _avMood = null;
let _avPreviewHandle = null;
let _avBusy = false;

/* 六个姿态，与引擎一致，也是悬浮头像实际会走的六种。 */
const AV_STATES = [
  { value: 'idle', label: '待命' },
  { value: 'thinking', label: '思考' },
  { value: 'working', label: '执行' },
  { value: 'waiting', label: '等审批' },
  { value: 'blocked', label: '出错' },
  { value: 'done', label: '完成' },
];

/* 两个表情。引擎里只有 neutral / happy，差别全在眼睛：happy 是弯成一道的
 * ^ ^ 笑眼（eyes.arc = 1），neutral 是圆眼。 */
const AV_MOODS = [
  { value: '', label: '随姿态' },
  { value: 'neutral', label: '中性' },
  { value: 'happy', label: '开心' },
];

/** 预览实际要用的表情：用户选了就听用户的，没选就按姿态表。
 *
 * 这里**不能**用 `botAvatarMoodFor()` —— 那个会优先返回已保存的固定表情，
 * 于是「随姿态」这一项在预览里永远等于保存值，用户没法看出两者差别。
 * 面板预览要展示的是「如果选它，会是什么样」。
 */
function avPreviewMood() {
  return _avMood || BOT_MOOD_BY_STATE[_avState] || 'neutral';
}

function avDefinitionLabel(def) {
  if (!def) return '默认形象';
  const hit = (typeof AV_SHAPE_LIB !== 'undefined')
    ? AV_SHAPE_LIB.find((s) => s.id === def.id)
    : null;
  return (hit && hit.label) || def.name || '自定义形象';
}

function avColorValue(color) {
  if (/^#[0-9a-fA-F]{6}$/.test(color || '')) return color;
  const v = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
  return /^#[0-9a-fA-F]{3,8}$/.test(v) ? v : '#1976d2';
}

/** 眼睛色：没选过就返回 undefined，让引擎用自己的默认深色。 */
function avEyeValue(eyeColor) {
  return /^#[0-9a-fA-F]{6}$/.test(eyeColor || '') ? eyeColor : undefined;
}

function avSetGenMsg(text, isError) {
  const el = $('#av-gen-msg');
  if (!el) return;
  el.textContent = text || '';
  el.classList.toggle('error', !!isError);
}

function avDestroyPreview() {
  if (_avPreviewHandle) {
    try { _avPreviewHandle.destroy(); } catch (e) { /* 引擎内部异常不影响面板 */ }
    _avPreviewHandle = null;
  }
}

function avRenderPreview() {
  const box = $('#av-preview');
  if (!box) return;

  avDestroyPreview();
  // 草稿外观只下发到预览容器，覆盖 html 上的已保存值 —— 面板里改的还没点「应用」，
  // 不该把欢迎页和悬浮球一起改了。
  botAvatarApplyAppearanceTo(box, botAvatarAppearance(_avDraft));
  box.innerHTML = '';

  const host = document.createElement('div');
  // 材质类挂在 host 自己身上；预览用草稿，不用已保存的
  host.className = botAvatarHostClassName(_avDraft);
  box.appendChild(host);

  const def = _avDraft.definition || botAvatarDefinition();
  const name = $('#av-name');
  if (name) name.textContent = avDefinitionLabel(def);
  if (!def) return;

  try {
    _avPreviewHandle = window.OpenBotAvatar.mountAvatar(host, {
      definition: def,
      color: avColorValue(_avDraft.color),
      eyeColor: avEyeValue(_avDraft.eyeColor),
      followPointer: true,
      // 预览是面板里唯一的大尺寸实例，毛绒材质在这里才看得出效果。
      // 按草稿取，否则切到平涂时预览还是毛的。
      material: botAvatarMaterialFor(_avDraft),
      state: _avState,
      mood: avPreviewMood(),
      label: '形象预览',
    });
  } catch (e) {
    // 定义过不了引擎校验（越界、眼睛压到轮廓）：预览位退回内置，并说清原因
    box.innerHTML = '';
    avSetGenMsg('这个形状引擎无法渲染，换一个吧', true);
  }
}

function avRenderPresets() {
  const box = $('#av-presets');
  const api = window.OpenBotAvatar;
  if (!box || !api || typeof AV_SHAPE_LIB === 'undefined') return;

  const curId = _avDraft.definition ? _avDraft.definition.id : '';
  // 标题带上总数：格子区只露两行（14 个），不标数字的话剩下九个没人知道要滚。
  // 写法跟「来源 · N」一致，两处都是同一个意思：这里还有东西，数量是真的。
  const head = $('#av-presets-head');
  if (head) head.textContent = `形状 · ${AV_SHAPE_LIB.length}`;
  // 缩略图用 still：只画一帧，不订阅动画循环 —— 二十几个活着的 canvas 纯属浪费。
  // 同时一律 flat：材质是每实例一个 WebGL 上下文，二十几个会把配额吃光
  // （实测超配额后只有第一个画得出来，其余连 canvas 都没建）。52px 下也看不出效果。
  box.innerHTML = AV_SHAPE_LIB.map((s) => `
    <button type="button" class="av-preset${s.id === curId ? ' active' : ''}" data-preset="${escapeHtml(s.id)}">
      <span class="av-preset-thumb" data-thumb="${escapeHtml(s.id)}"></span>
      <span class="av-preset-name">${escapeHtml(s.label)}</span>
    </button>
  `).join('');

  const color = avColorValue(_avDraft.color);
  const eyeColor = avEyeValue(_avDraft.eyeColor);
  AV_SHAPE_LIB.forEach((s) => {
    const thumb = box.querySelector(`[data-thumb="${s.id}"]`);
    if (!thumb) return;
    try {
      api.mountAvatar(thumb, {
        definition: s.definition,
        color,
        eyeColor,
        still: true,
        material: 'flat',
        label: '',
      });
    } catch (e) { /* 某个形状渲染失败不影响其它 */ }
  });
}

/**
 * 颜色行。两行：身体色、眼睛色。
 *
 * 每行末尾是一颗自定义圆盘（官网编辑器同款）：点开系统取色器，任何颜色都能选。
 * 圆盘里塞一个 input[type=color]，用 label 包住 —— 点 label 等于点 input，
 * 这是各浏览器都认的打开方式（直接 .click() 在 Safari 上偶发被拦）。
 */
function avRenderColors() {
  const box = $('#av-colors');
  if (!box) return;

  const bodyPreset = AV_BODY_COLORS.some((c) => c.value === (_avDraft.color || ''));
  const eyePreset = AV_EYE_COLORS.some((c) => c.value === (_avDraft.eyeColor || ''));

  const swatch = (c, kind) => `
    <button type="button" class="av-color${c.value === '' ? ' auto' : ''}${c.value === ((kind === 'eye' ? _avDraft.eyeColor : _avDraft.color) || '') ? ' active' : ''}"
            data-color="${c.value}" data-kind="${kind}"
            title="${escapeHtml(c.label)}" aria-label="${escapeHtml(c.label)}"
            ${c.value ? `style="background:${c.value}"` : ''}></button>`;

  const custom = (kind, value, active) => `
    <label class="av-color av-color-custom${active ? ' active' : ''}" title="自定义颜色">
      <input type="color" data-color-input="${kind}" value="${value}" aria-label="自定义颜色">
    </label>`;

  box.innerHTML = `
    <div class="av-color-row">
      <span class="av-row-label">身体</span>
      ${AV_BODY_COLORS.map((c) => swatch(c, 'body')).join('')}
      ${custom('body', avColorValue(_avDraft.color), !bodyPreset)}
    </div>
    <div class="av-color-row">
      <span class="av-row-label">眼睛</span>
      ${AV_EYE_COLORS.map((c) => swatch(c, 'eye')).join('')}
      ${custom('eye', _avDraft.eyeColor || '#151515', !eyePreset)}
    </div>
  `;
}

/* ===== 外观：材质 / 大小 / 背景 ===== */

/** 底色色板。复用身体色那一组（跟随主题 + 常用色 + 自定义取色器）：
 *  背景色的「跟随主题」是主题色染一层的中性底（样式表 --av-bg-auto），身体色的
 *  落到 --accent，值不同但标签都说得通，没必要再维护第二份色表。 */
function avRenderBgColors() {
  const box = $('#av-bg-colors');
  if (!box) return;
  const cur = _avDraft.bgColor || '';
  const isPreset = AV_BODY_COLORS.some((c) => c.value === cur);
  box.innerHTML = AV_BODY_COLORS.map((c) => `
    <button type="button" class="av-color${c.value === '' ? ' auto' : ''}${c.value === cur ? ' active' : ''}"
            data-color="${c.value}" data-kind="bg"
            title="${escapeHtml(c.label)}" aria-label="${escapeHtml(c.label)}"
            ${c.value ? `style="background:${c.value}"` : ''}></button>
  `).join('') + `
    <label class="av-color av-color-custom${isPreset ? '' : ' active'}" title="自定义颜色">
      <input type="color" data-color-input="bg"
             value="${/^#[0-9a-fA-F]{6}$/.test(cur) ? cur : '#e8edf5'}"
             aria-label="自定义颜色">
    </label>`;
}

/** 只下发 CSS 变量，不重建画布。大小/底色/形状都属于这一类。 */
function avApplyDraftAppearance() {
  botAvatarApplyAppearanceTo($('#av-preview'), botAvatarAppearance(_avDraft));
}

function avRenderLook() {
  const mat = $('#av-materials');
  if (mat) {
    mat.innerHTML = AV_MATERIALS.map((m) => `
      <button type="button" class="av-state${m.value === _avDraft.material ? ' active' : ''}"
              data-material="${m.value}">${escapeHtml(m.label)}</button>
    `).join('');
  }

  // 滑块的范围只写在 HTML 里，这里不重复一份（两处写死了迟早会漂）
  const slider = $('#av-scale');
  const pct = Math.round(_avDraft.scale * 100);
  if (slider) slider.value = String(pct);
  const val = $('#av-scale-value');
  if (val) val.textContent = pct + '%';

  const shapes = $('#av-bg-shapes');
  if (shapes) {
    shapes.innerHTML = AV_BG_SHAPES.map((s) => `
      <button type="button" class="av-state${s.value === _avDraft.bgShape ? ' active' : ''}"
              data-bg-shape="${s.value}">${escapeHtml(s.label)}</button>
    `).join('');
  }
  const row = $('#av-bg-color-row');
  if (row) row.classList.toggle('off', !_avDraft.bgShape);
  avRenderBgColors();
  avApplyDraftAppearance();
}

/**
 * 姿态切换行。允许在面板里逐个试 —— 只影响预览，不写服务端：
 * 「长什么样」是形象的一部分（会保存），「正在干什么」由任务推进决定。
 */
function avRenderStates() {
  const box = $('#av-states');
  if (!box) return;
  box.innerHTML = AV_STATES.map((s) => `
    <button type="button" class="av-state${s.value === _avState ? ' active' : ''}"
            data-state="${escapeHtml(s.value)}">${escapeHtml(s.label)}</button>
  `).join('');
}

/** 表情行。'随姿态' 是默认项：不选就等于跟着姿态走，选了就固定住。 */
function avRenderMoods() {
  const box = $('#av-moods');
  if (!box) return;
  const cur = _avMood || '';
  box.innerHTML = AV_MOODS.map((m) => `
    <button type="button" class="av-state${m.value === cur ? ' active' : ''}"
            data-mood="${escapeHtml(m.value)}">${escapeHtml(m.label)}</button>
  `).join('');
}

function avRenderAll() {
  avRenderPreview();
  avRenderPresets();
  avRenderStates();
  avRenderMoods();
  avRenderColors();
  avRenderLook();
}

/** 打开面板。形象还没从服务端取回来时先取一次，否则面板里显示的是默认形象。 */
async function openAvatarPanel() {
  if (!window.OpenBotAvatar) {
    showToast('头像引擎没有加载成功，形象暂时改不了', 'error');
    return;
  }
  if (!botAvatarConfig().loaded) await botAvatarLoadConfig();

  const cfg = botAvatarConfig();
  _avDraft = {
    definition: cfg.definition || null,
    color: cfg.color || '',
    eyeColor: cfg.eyeColor || '',
    material: cfg.material || 'fluffy',
    scale: cfg.scale || 1,
    bgShape: cfg.bgShape || '',
    bgColor: cfg.bgColor || '',
  };
  // 姿态每次打开都回到待命（它表示「正在干什么」，不是形象的一部分）；
  // 表情要读已保存的值 —— 它是形象的一部分，打开时显示的和聊天里必须是同一个，
  // 否则「我明明存了中性，进来又是开心」。
  _avState = 'idle';
  _avMood = cfg.mood || null;
  avSetGenMsg('');
  const ta = $('#av-prompt');
  if (ta) ta.value = '';
  // 先开弹窗再渲染：.modal.hidden 是 display:none，此时 host 宽 0。引擎会监听
  // 宿主尺寸、拿到尺寸后自己重画，所以顺序不是正确性问题 —— 只是别让首帧必然
  // 画在 0 尺寸上再补一次。缩略图真正的坑在 CSS：宿主没给宽高会收缩成 0 宽。
  openModal('modal-avatar');
  avRenderAll();
}

async function avGenerate() {
  if (_avBusy) return;
  const ta = $('#av-prompt');
  const prompt = (ta ? ta.value : '').trim();
  if (prompt.length < 2) {
    avSetGenMsg('先写一句描述，比如「一只抱着键盘的小熊」', true);
    return;
  }

  const btn = $('#btn-av-generate');
  _avBusy = true;
  if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
  avSetGenMsg('正在生成…');

  try {
    const api = window.OpenBotAvatar;
    // 几何合不合法以引擎为准：服务端只查结构与越界，眼睛压到挖空的孔洞里它看不出来。
    // 被拒时把原因带回服务端再改一次 —— 直接报「引擎不接受」等于让用户重新掷骰子。
    let fix = [];
    let lastErrors = [];
    for (let round = 0; round < 2; round += 1) {
      const r = await API.post('/api/avatar/generate', fix.length ? { prompt, fix } : { prompt });
      /** @type {{ ok: boolean, value?: any, errors?: string[] }} */
      const v = (api && typeof api.validateAvatar === 'function')
        ? api.validateAvatar(r.definition)
        : { ok: true, value: r.definition };
      if (v.ok) {
        _avDraft.definition = v.value;
        avRenderAll();
        avSetGenMsg('已生成「' + avDefinitionLabel(v.value) + '」，看中了点应用');
        return;
      }
      lastErrors = v.errors || [];
      fix = lastErrors;
      if (round === 0) avSetGenMsg('形状没过引擎校验，正在按原因改一次…');
    }
    avSetGenMsg('生成的形状引擎不接受：' + lastErrors.slice(0, 2).join('；'), true);
  } catch (e) {
    avSetGenMsg(e.message || '生成失败', true);
  } finally {
    _avBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = '生成'; }
  }
}

async function avSave() {
  const btn = $('#btn-av-save');
  if (btn) btn.disabled = true;
  try {
    const r = await API.put('/api/avatar', {
      definition: _avDraft.definition || botAvatarDefinition(),
      color: _avDraft.color || '',
      // 请求体字段是 snake_case，跟响应一致（后端 Pydantic 模型就叫 eye_color）。
      // 写成 eyeColor 不会报错 —— 多余字段被静默忽略，表现为「保存成功但眼睛又变回黑的」。
      eye_color: _avDraft.eyeColor || '',
      // '' = 随姿态。「选中性 → 应用」以前只改了预览，回到聊天还是笑眼，
      // 就是因为这个字段根本没发给服务端。表情跟形状/颜色一样是形象的一部分。
      mood: _avMood || '',
      // 外观四项与形状一次写完整行。响应是 snake_case，别写成 camelCase ——
      // Pydantic 会静默忽略多余字段，表现为「保存成功但材质没变」。
      material: _avDraft.material,
      scale: _avDraft.scale,
      bg_shape: _avDraft.bgShape,
      bg_color: _avDraft.bgColor,
    });
    // 响应里必须带齐外观四项。带不齐基本只有一种情况：在跑的后端还是旧版本 ——
    // 它不认识这四个字段，请求照常 200，但什么都没存。以前这里不查，拿
    // undefined 当默认值把页面刷回毛绒/100%/无背景，再弹一句「形象已更新」，
    // 用户看到的就是「保存不生效」。
    if (!r || typeof r.material !== 'string' || typeof r.scale !== 'number'
        || typeof r.bg_shape !== 'string' || typeof r.bg_color !== 'string') {
      showToast('没有保存成功：服务端没返回外观设置，重启服务后再试', 'error');
      return;
    }
    botAvatarSetConfig(r.definition, r.color, r.eye_color, r.mood, {
      material: r.material, scale: r.scale,
      bgShape: r.bg_shape, bgColor: r.bg_color,
    });
    $('#modal-avatar').classList.add('hidden');
    avDestroyPreview();
    showToast('形象已更新');
  } catch (e) {
    showToast('保存形象失败：' + e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function avReset() {
  try {
    await API.del('/api/avatar');
  } catch (e) {
    showToast('恢复默认失败：' + e.message, 'error');
    return;
  }
  // 不传第 5 个参数 = 外观回默认，跟形状/颜色一起清干净
  botAvatarSetConfig(null, '', '', '');
  _avDraft = { definition: null, color: '', eyeColor: '', ...AV_DEFAULT_APPEARANCE };
  _avMood = null;
  avRenderAll();
  avSetGenMsg('已恢复默认形象');
}

function initAvatarPanel() {
  if (!window.OpenBotAvatar) return;

  const presets = $('#av-presets');
  if (presets) {
    presets.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-preset]');
      if (!btn) return;
      const ex = (typeof AV_SHAPE_LIB !== 'undefined')
        ? AV_SHAPE_LIB.find((x) => x.id === btn.dataset.preset)
        : null;
      if (!ex) return;
      _avDraft.definition = ex.definition;
      avRenderPreview();
      avRenderPresets();
    });
  }

  const states = $('#av-states');
  if (states) {
    states.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-state]');
      if (!btn) return;
      _avState = btn.dataset.state || 'idle';
      avRenderStates();
      // 姿态走引擎内部状态机，update 即可，别重建画布（重建会丢掉过渡帧）。
      // mood 一起传：表情默认跟着姿态走，只传 state 会让上一姿态的表情留在脸上。
      if (_avPreviewHandle) {
        try { _avPreviewHandle.update({ state: _avState, mood: avPreviewMood() }); } catch (err) { /* 同上 */ }
      }
    });
  }

  const moods = $('#av-moods');
  if (moods) {
    moods.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-mood]');
      if (!btn) return;
      _avMood = btn.dataset.mood || null;
      avRenderMoods();
      if (_avPreviewHandle) {
        try { _avPreviewHandle.update({ state: _avState, mood: avPreviewMood() }); } catch (err) { /* 同上 */ }
      }
    });
  }

  const colors = $('#av-colors');
  if (colors) {
    // 色板：写进草稿后立刻重绘色板（选中态）并让预览跟着变。
    // 只改颜色值不用重建画布 —— 引擎的 update 只重绘变化的部分。
    colors.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-color]');
      if (!btn) return;
      const value = btn.dataset.color || '';
      if (btn.dataset.kind === 'eye') _avDraft.eyeColor = value;
      else _avDraft.color = value;
      avRenderColors();
      if (_avPreviewHandle) {
        try {
          _avPreviewHandle.update({
            color: avColorValue(_avDraft.color),
            eyeColor: avEyeValue(_avDraft.eyeColor),
          });
        } catch (err) { /* 同上 */ }
      }
    });

    // 自定义取色器。用 input 事件而不是 change：系统取色器拖动的过程中
    // 就要看到颜色变化，不然得先关掉取色器才知道选成了什么。
    colors.addEventListener('input', (e) => {
      const input = e.target.closest('[data-color-input]');
      if (!input) return;
      if (input.dataset.colorInput === 'eye') _avDraft.eyeColor = input.value;
      else _avDraft.color = input.value;
      if (_avPreviewHandle) {
        try {
          _avPreviewHandle.update({
            color: avColorValue(_avDraft.color),
            eyeColor: avEyeValue(_avDraft.eyeColor),
          });
        } catch (err) { /* 同上 */ }
      }
    });
    // 松手再重绘色板：拖动过程中每帧重建 DOM 会把正在拖的 input 一起换掉
    colors.addEventListener('change', (e) => {
      if (e.target.closest('[data-color-input]')) avRenderColors();
    });
  }

  /* 外观区。材质要重建画布（它是 mount 参数，update 改不了）。
   * 大小 / 底色 / 形状都只是 CSS 变量：大小是对预览整体做 transform 缩放，
   * 画布恒按最大档出图，所以拖动全程不重建、不拉伸 —— 松手也没有后续动作
   * （以前松手要重建一次，是因为拖动中画布被 CSS 拉伸糊了，得重画才恢复）。 */
  const look = $('#av-look');
  if (look) {
    look.addEventListener('click', (e) => {
      const m = e.target.closest && e.target.closest('[data-material]');
      if (m) {
        _avDraft.material = m.dataset.material || 'fluffy';
        avRenderLook();
        avRenderPreview();
        return;
      }
      const s = e.target.closest && e.target.closest('[data-bg-shape]');
      if (s) {
        _avDraft.bgShape = s.dataset.bgShape || '';
        avRenderLook();
        return;
      }
      const c = e.target.closest && e.target.closest('[data-color][data-kind="bg"]');
      if (c) {
        _avDraft.bgColor = c.dataset.color || '';
        avRenderBgColors();
        avApplyDraftAppearance();
      }
    });

    look.addEventListener('input', (e) => {
      const t = /** @type {HTMLInputElement} */ (e.target);
      if (t && t.id === 'av-scale') {
        const pct = Number(t.value);
        _avDraft.scale = pct / 100;
        const val = $('#av-scale-value');
        if (val) val.textContent = pct + '%';
        avApplyDraftAppearance();
      } else if (t && t.dataset && t.dataset.colorInput === 'bg') {
        // 拖动系统取色器的过程中就要看到底色变化，不重绘色板（会把 input 换掉）
        _avDraft.bgColor = t.value;
        avApplyDraftAppearance();
      }
    });

    look.addEventListener('change', (e) => {
      const t = /** @type {HTMLInputElement} */ (e.target);
      // 大小松手后没有后续动作：缩放是纯 CSS，画布没变。底色则是松手再重绘色板
      if (t && t.dataset && t.dataset.colorInput === 'bg') {
        avRenderBgColors();
      }
    });
  }

  const gen = $('#btn-av-generate');
  if (gen) gen.addEventListener('click', avGenerate);
  const save = $('#btn-av-save');
  if (save) save.addEventListener('click', avSave);
  const reset = $('#btn-av-reset');
  if (reset) reset.addEventListener('click', avReset);

  // 关面板就销毁预览，别留一个看不见还在跑的动画循环
  const modal = $('#modal-avatar');
  if (modal) {
    modal.querySelectorAll('.modal-close, .modal-overlay').forEach((el) => {
      el.addEventListener('click', avDestroyPreview);
    });
  }

  // 欢迎页头像就是「设置形象」的入口。用委托：会话容器是整块 innerHTML 重建的
  document.addEventListener('click', (e) => {
    const logo = e.target.closest && e.target.closest('.welcome-logo.has-bot-avatar');
    if (logo) openAvatarPanel();
  });
}

document.addEventListener('DOMContentLoaded', initAvatarPanel);
