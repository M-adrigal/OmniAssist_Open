/* 11c-bot-avatar.js
 * 形象引擎接线：open-bot-avatar（MIT）画在 canvas 上，眼睛会跟着指针走。
 *
 * 引擎产物在 static/vendor/open-bot-avatar/（IIFE，全局 OpenBotAvatar），
 * 不引 npm 依赖的原因与重建命令见同目录 NOTICE.md。
 *
 * 两个落点，生命周期都交给 MutationObserver / 显式调用，不在 5 处
 * welcome.remove() 里手写 destroy —— 漏一个就是一个每帧都在跑的僵尸 canvas
 * （引擎是全页共享一个动画循环，不报错、只是慢慢变慢）：
 *   1. 欢迎页 logo 位（56px）：空白会话里「这是谁」的焦点。
 *   2. 标题栏下沿（34px）：只在任务执行时浮出来，用姿态表示在思考 / 在跑工具 /
 *      在等审批，不占正文空间，也不在空闲时抢注意力。
 *
 * 形象本身（形状 + 颜色）存在服务端 user_avatar 表，见 server/avatar_store.py；
 * 这里只负责取、套用、以及在拿不到时回退内置形象。
 */

const BOT_AVATAR_HOST_CLASS = 'bot-avatar-host';

/* 材质要不要开，先探一次 WebGL2。
 *
 * 引擎从 0.5 起把 fluffy / glass 做成了**可选的材质值**（`OpenBotAvatar.fluffy` /
 * `OpenBotAvatar.glass`），不是字符串。传字符串只会被当成一个未知值，静默画成平涂，
 * 控制台 warn 一次 —— 页面看着就是「选了玻璃没反应」。
 *
 * 两种材质都是真的 WebGL 绘制：fluffy 是每根毛发一个 instanced 四边形；glass 是
 * 体内折射 + 高光 + 边缘反光，就是官方编辑器演示里那种。拿不到 WebGL2 时引擎会
 * 静默降级成平面，所以这里先判能力，没能力就明确传 flat，不浪费一次 warn。
 *
 * 这个坑踩过两次：一次是在无 GPU 环境里对比 flat / fluffy 完全一样，把真毛发误删
 * 换成 SVG 噪声；一次是 0.4 没有 glass，用 CSS 滤镜凑，结果与官方演示差很远。
 * 所以探到的结果要同时决定两件事：
 *   1. 传哪个材质值；
 *   2. 毛绒降级时挂不挂 SVG 噪声滤镜（真毛发上再叠一层位移会糊成锯齿）。
 */
const BOT_HAS_WEBGL2 = (() => {
  try {
    return !!document.createElement('canvas').getContext('webgl2');
  } catch (e) {
    return false;
  }
})();

/* 毛绒但拿不到 WebGL2 → 引擎会降级成平面，挂这个类让 CSS 补一层噪声绒边。
 * 玻璃降级就让它平着，不再用 CSS 凑一层假玻璃（凑不出来，还会在轮廓外露灰雾）。 */
const BOT_AVATAR_FUZZ_CLASS = 'bot-av-fuzz';

/** 引擎参数：0.5 起传材质**值**，不传名字。
 *  可传 appearance：面板预览要按「草稿」渲染，而不是按已保存的全站配置。 */
function botAvatarMaterialFor(appearance) {
  if (!BOT_HAS_WEBGL2) return 'flat';
  const a = botAvatarAppearance(appearance || _avatarCfg);
  const api = botAvatarApi();
  if (a.material === 'fluffy') return (api && api.fluffy) || 'flat';
  if (a.material === 'glass') return (api && api.glass) || 'flat';
  return 'flat';
}

function botAvatarMaterial() {
  return botAvatarMaterialFor(_avatarCfg);
}

/** host 类名。材质类挂在 host 自己身上，不挂在 html —— 面板预览用的是「草稿」，
 *  全站用的是「已保存」，两者可能同时存在于一页；挂在祖先会让两套规则互相命中。
 *  传 appearance 可覆盖（面板预览传草稿）。 */
function botAvatarHostClassName(appearance) {
  const a = botAvatarAppearance(appearance || _avatarCfg);
  let c = BOT_AVATAR_HOST_CLASS + ' bot-av-mat-' + a.material;
  // 毛绒但没 WebGL2：引擎静默降级成平面，用噪声位移补一层绒边
  if (a.material === 'fluffy' && !BOT_HAS_WEBGL2) c += ' ' + BOT_AVATAR_FUZZ_CLASS;
  return c;
}

// host 元素 → mountAvatar 返回的 handle，用于换色、换形状与销毁
const _botAvatars = new Map();

/* 当前形象。definition 为 null 表示没自定义过（用内置 chat），
 * color 为空表示跟主题强调色走，eyeColor 为空表示跟引擎默认的深色眼，
 * mood 为空表示表情随姿态（待命/完成笑眼，其余圆眼）。
 * 外观四项：material（flat/glass/fluffy）、scale（0.6~1.5）、
 * bgShape（''/circle/rounded，'' = 纯透明）、bgColor（hex）。
 * 都只存「用户明确选过的值」，空串一律由下面的 helper 翻译成默认行为。 */
const AV_DEFAULT_APPEARANCE = { material: 'fluffy', scale: 1, bgShape: '', bgColor: '' };
const _avatarCfg = {
  definition: null, color: '', eyeColor: '', mood: '', ...AV_DEFAULT_APPEARANCE,
};
let _avatarCfgLoaded = false;
/* 上一次下发到页面的外观签名。初值 = 「页面按默认配置已挂载」这一状态：
 * 异步取回自定义形象后若与它不同，才需要重建（否则只 update 形状/颜色即可）。 */
let _avatarAppliedSignature = botAvatarAppearanceSignature(AV_DEFAULT_APPEARANCE);

/* host/handle 懒挂载：只有真的开始跑任务才建，空闲时不占一个动画订阅。
 * state 记住当前姿态，避免同一姿态重复 update。 */
const _botFloat = {
  host: null, handle: null, state: null, settleTimer: 0, destroyTimer: 0,
  playTimer: 0, playToken: 0, playIndex: 0,
};

const FLOAT_LABELS = {
  idle: '待命',
  thinking: '思考中',
  working: '执行中',
  waiting: '等待批准',
  blocked: '出错了',
  done: '完成',
};

/* 拖动位置存在浏览器本地：这是「这台机器上把头像摆哪」的偏好，不是形象本身，
 * 不进 user_avatar（那要多两个字段、还要重启后端）。存的是聊天区的比例，
 * 换窗口大小或收放侧栏后还停在原来的相对位置。 */
const BOT_FLOAT_POS_KEY = 'omni.botAvatarFloatPos';

/* 点一下轮着播的互动。用引擎自定义 state，不是给画布套 CSS transform ——
 * 引擎会连身体转向、挤压、笑眼一起算，换玻璃/毛绒也照样成立；硬转画布只会
 * 把整张图转过去，眼睛和光影都不跟着动。stateAge 不传，所以动作是循环的，
 * 由下面的定时器播完一段就切回原来的姿态。 */
const BOT_FLOAT_PLAYS = [
  {
    id: 'bot-wave', label: '打招呼', ms: 1800,
    state: {
      id: 'bot-wave',
      pose(ctx) {
        const w = ctx.wave(0.38);
        return { roll: 18 * w, lift: -7 * Math.abs(w), yaw: 0.22 * w,
                 eyes: { arc: 1, slit: 0 } };
      },
    },
  },
  {
    id: 'bot-dance', label: '跳舞', ms: 2200,
    state: {
      id: 'bot-dance',
      pose(ctx) {
        const w = ctx.wave(0.46);
        const hop = Math.abs(ctx.wave(0.23));
        return { roll: 10 * w, yaw: 0.30 * w, lift: -12 * hop,
                 sx: 1 + 0.05 * w, sy: 1 - 0.05 * w,
                 eyes: { arc: 1, slit: 0 } };
      },
    },
  },
  {
    id: 'bot-spin', label: '转圈', ms: 1600,
    state: {
      id: 'bot-spin',
      pose(ctx) {
        const w = ctx.wave(0.75);
        return { yaw: 1.1 * w, roll: 8 * w, lift: -5 * Math.abs(w),
                 eyes: { arc: 1, slit: 0 } };
      },
    },
  },
];

/* 表情（引擎的 `mood`，只有 neutral / happy 两个）。
 *
 * 它不是第三个要用户配的开关，而是「它现在的心情」：待命和完成时笑眼（^ ^），
 * 干活时回到中性。笑眼在引擎里只是一个 `eyes.arc = 1`，但配上 idle 会额外带出
 * 一个 0.92 秒周期的呼吸弹跳（lift / sx 挤压 / sy 回弹 / roll 摆动），
 * 这就是上游演示里那个活泼的待机动作。之前一直没传 mood，所以永远停在
 * neutral 的「站桩」姿势，只有一点微弱的呼吸。
 *
 * waiting 必须是 neutral：那条分支里写着 `eyes.slit = 1 - eyes.arc`，
 * 传 happy 会把「眯着眼等你批准」算成 0，看起来像在笑。
 */
const BOT_MOOD_BY_STATE = {
  idle: 'happy',
  thinking: 'neutral',
  working: 'neutral',
  waiting: 'neutral',
  blocked: 'neutral',
  done: 'happy',
};

/**
 * 某个姿态该用什么表情。
 *
 * 用户在面板里固定过表情（`_avatarCfg.mood` 非空）就用它，覆盖整张表 ——
 * 「我选中性」的意思就是「它别笑」，那待命和完成也不该笑，否则保存了等于没保存。
 * 没固定过才按上面的映射走。
 */
function botAvatarMoodFor(name) {
  if (_avatarCfg.mood === 'neutral' || _avatarCfg.mood === 'happy') return _avatarCfg.mood;
  return BOT_MOOD_BY_STATE[name] || 'neutral';
}

function botAvatarApi() {
  const api = window.OpenBotAvatar;
  return api && typeof api.mountAvatar === 'function' ? api : null;
}

/** 主题强调色（浅色 #1976d2 / 深色 #3b82f6），自定义颜色优先。 */
function botAvatarColor() {
  if (/^#[0-9a-fA-F]{6}$/.test(_avatarCfg.color)) return _avatarCfg.color;
  const v = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
  return /^#[0-9a-fA-F]{3,8}$/.test(v) ? v : '#1976d2';
}

/**
 * 眼睛颜色。没设过时返回 undefined —— 引擎里写的是
 * `qt(opts.eyeColor) ?? qt(默认)`，传 undefined 就等于「用默认」。
 *
 * 不要返回空串：空串虽然也会被 `??` 兜成默认，但 `update({eyeColor: ''})`
 * 在部分版本里会被当成一个合法值参与比较，表现为「点了默认但眼睛没变回去」。
 */
function botAvatarEyeColor() {
  return /^#[0-9a-fA-F]{6}$/.test(_avatarCfg.eyeColor) ? _avatarCfg.eyeColor : undefined;
}

/** 当前生效的形状：自定义过就用它，否则内置 chat（对话气泡，和产品语义一致）。 */
function botAvatarDefinition() {
  if (_avatarCfg.definition) return _avatarCfg.definition;
  const api = botAvatarApi();
  return api && typeof api.getExample === 'function' ? api.getExample('chat') : null;
}

function botAvatarConfig() {
  return {
    definition: _avatarCfg.definition,
    color: _avatarCfg.color,
    eyeColor: _avatarCfg.eyeColor,
    mood: _avatarCfg.mood,
    material: _avatarCfg.material,
    scale: _avatarCfg.scale,
    bgShape: _avatarCfg.bgShape,
    bgColor: _avatarCfg.bgColor,
    loaded: _avatarCfgLoaded,
  };
}

/* ===== 外观：材质 / 大小 / 背景 =====
 *
 * 为什么走 html 上的属性 + CSS 变量，而不是给每个 host 挂类：页面里同时存在
 * 欢迎页、悬浮球、面板预览、二十几个缩略图，改一次设置要逐个重建太容易漏；
 * 一处下发，所有 host 靠继承生效。面板预览要显示「还没保存的草稿」，把同样的
 * 属性设在 #av-preview 上覆盖继承值即可，互不污染。
 */
function botAvatarAppearance(cfg) {
  return {
    material: cfg.material || 'fluffy',
    scale: cfg.scale || 1,
    bgShape: cfg.bgShape || '',
    bgColor: cfg.bgColor || '',
  };
}

function botAvatarAppearanceSignature(a) {
  return [a.material, a.scale, a.bgShape, a.bgColor].join('|');
}

/** 把外观下发到某个祖先（html = 全站，#av-preview = 面板草稿）。
 *  只下发放得进 CSS 变量的部分：尺寸倍率、背景色、背景形状。材质不在这里 ——
 *  它是 host 自己的类，由创建 host 的那一刻按当前/草稿配置决定。 */
function botAvatarApplyAppearanceTo(el, a) {
  if (!el) return;
  el.style.setProperty('--av-scale', String(a.scale));
  // 没选颜色时指向「跟随主题」那一个变量（定义在样式表 :root 的 --av-bg-auto，
  // 这里不重复写色值）。必须显式写：预览容器是从 html 继承的，不写就会把
  // 「已保存的底色」当成草稿显示出来。也不能写成 transparent —— 那样背景框消失。
  el.style.setProperty('--av-bg-color', a.bgColor || 'var(--av-bg-auto)');
  el.style.setProperty('--av-bg-radius',
    a.bgShape === 'circle' ? '50%' : a.bgShape === 'rounded' ? '22%' : '0');
  el.style.setProperty('--av-bg-display', a.bgShape ? 'block' : 'none');
}

/**
 * 同步全站外观。返回 true 表示材质/尺寸变了、需要重建画布。
 * 材质是 mountAvatar 的参数，update() 改不了；尺寸虽然引擎会监听宿主自己重画，
 * 但一并重建更省事，也避免某个实例漏掉 resize。
 */
function botAvatarSyncAppearance() {
  const a = botAvatarAppearance(_avatarCfg);
  botAvatarApplyAppearanceTo(document.documentElement, a);
  const sig = botAvatarAppearanceSignature(a);
  if (sig === _avatarAppliedSignature) return false;
  _avatarAppliedSignature = sig;
  return true;
}

/** 拆掉所有已挂载实例重新挂一遍。保存形象后调用，不改任何布局结构。 */
function botAvatarRebuild() {
  _botAvatars.forEach((handle, host) => {
    try { handle.destroy(); } catch (e) { /* 引擎内部异常不影响页面 */ }
    // closest 必须先于 remove，remove 之后就找不到 logo 了
    const logo = host.closest('.welcome-logo');
    if (host.parentNode) host.remove();
    if (logo) {
      logo.classList.remove('has-bot-avatar');
      logo.querySelectorAll('svg').forEach((svg) => { svg.style.display = ''; });
    }
  });
  _botAvatars.clear();
  botAvatarScan(document.body);

  // 悬浮球记下当前姿态再重建，别把「正在思考」打回待命
  const prevState = _botFloat.state;
  const el = botAvatarFloatEl();
  const wasOn = !!(el && el.classList.contains('on'));
  botAvatarFloatDestroy();
  if (wasOn && prevState) botAvatarFloatShow(prevState);
}

/* ===== 欢迎页头像 ===== */

/**
 * 在欢迎页的 logo 容器里挂一个头像。已挂过、引擎缺失或定义取不到时直接跳过。
 *
 * @param {Element} logo .welcome-logo 容器
 * @returns {object|null} mountAvatar 的 handle
 */
function botAvatarMount(logo) {
  const api = botAvatarApi();
  if (!api || !logo || logo.querySelector('.' + BOT_AVATAR_HOST_CLASS)) return null;

  const def = botAvatarDefinition();
  if (!def) return null;

  const host = document.createElement('div');
  host.className = botAvatarHostClassName();
  // 先入文档再 mount：不在文档里时 clientWidth 是 0，canvas 会按 0 尺寸建
  logo.appendChild(host);

  // 静态 SVG 在 host 入文档时就藏掉，不等 mount 成功。
  // mount 要建 WebGL 上下文再画首帧，慢的机器上能拖出几百毫秒，这段时间
  // 它是和空占位框**并排**显示的（flex 居中）——用户看到的「加载时有个方块闪一下」。
  // 失败（catch）再把它放回来，不能把「引擎不可用」的兜底一起藏掉。
  const staticSvgs = Array.from(logo.querySelectorAll('svg'));
  staticSvgs.forEach((svg) => { svg.style.display = 'none'; });

  const mount = (definition) => api.mountAvatar(host, {
    definition,
    color: botAvatarColor(),
    eyeColor: botAvatarEyeColor(),
    followPointer: true,
    material: botAvatarMaterial(),
    // 欢迎页恒为待命：笑眼 + 呼吸弹跳，让它在那儿「活着」，不是一张静态贴图
    state: 'idle',
    mood: botAvatarMoodFor('idle'),
    label: 'OmniAssist',
  });

  try {
    let handle;
    try {
      handle = mount(def);
    } catch (e) {
      // 自定义形状可能过不了引擎的几何校验（越界、眼睛压到轮廓）：退回内置，
      // 页面上宁可看到默认头像，也不要留一个空框
      handle = mount(api.getExample('chat'));
    }
    _botAvatars.set(host, handle);
    logo.classList.add('has-bot-avatar');
    return handle;
  } catch (e) {
    staticSvgs.forEach((svg) => { svg.style.display = ''; });
    host.remove();
    return null;
  }
}

/** 销毁某个子树下的头像。欢迎页被移除时调用，避免动画循环里留下死元素。 */
function botAvatarDestroy(root) {
  if (!root) return;
  root.querySelectorAll('.' + BOT_AVATAR_HOST_CLASS).forEach((host) => {
    const handle = _botAvatars.get(host);
    if (handle) {
      try { handle.destroy(); } catch (e) { /* 引擎内部异常不影响页面 */ }
    }
    _botAvatars.delete(host);
  });
}

/**
 * 销毁「已经看不见」的欢迎页头像。
 *
 * 会话容器是隐藏保留的（`showSessionContainer` 只把 display 设成 none），不是删掉。
 * 于是每访问过一个空会话，就多一颗挂在 `display:none` 里的头像 —— 它不上屏，
 * 但 fluffdy 材质是**按实例**各开一个 WebGL 上下文，隐藏了也照样占着。会话开多了
 * 会把配额吃光，之后新挂的实例全部静默降级成平面，表现为「突然不毛了」。
 *
 * 切会话时清一次即可：切回来时容器重新可见，`botAvatarScan` 会补挂。
 * 判据用 `getClientRects().length` 而不是 `offsetParent`：后者在 position:fixed
 * 的祖先下恒为 null，会误杀。
 */
function botAvatarPrune() {
  _botAvatars.forEach((handle, host) => {
    if (host.getClientRects().length) return;
    try { handle.destroy(); } catch (e) { /* 引擎内部异常不影响页面 */ }
    _botAvatars.delete(host);
    // closest 必须先于 remove：remove 之后 host.parentNode 是 null，就再也找不到 logo 了
    const logo = host.closest('.welcome-logo');
    if (host.parentNode) host.remove();
    if (logo) {
      logo.classList.remove('has-bot-avatar');
      // 静态 SVG 在挂载时就被藏了，回收后要还给「引擎不可用」那条兜底路
      logo.querySelectorAll('svg').forEach((svg) => { svg.style.display = ''; });
    }
  });
}

/** 扫描子树里新增的欢迎页（会话容器是整块 innerHTML 生成的，要深度找）。 */
function botAvatarScan(root) {
  if (!root || root.nodeType !== 1) return;
  if (root.matches('.welcome-logo')) botAvatarMount(root);
  root.querySelectorAll('.welcome-logo').forEach(botAvatarMount);
}

/** 把当前形象套到所有已挂载的头像上（换形状 / 换色 / 换主题都走这里）。 */
function botAvatarApplyConfig() {
  const def = botAvatarDefinition();
  const color = botAvatarColor();
  const eyeColor = botAvatarEyeColor();
  // 欢迎页那几颗恒为待命，表情按 idle 取；浮标按它当前停在哪个姿态取 ——
  // 统一传 idle 会把「正在思考」的圆眼改回笑眼。
  _botAvatars.forEach((handle) => {
    try { handle.update({ definition: def, color, eyeColor, mood: botAvatarMoodFor('idle') }); } catch (e) { /* 同上 */ }
  });
  const f = _botFloat;
  if (f && f.handle) {
    try {
      f.handle.update({
        definition: def, color, eyeColor, mood: botAvatarMoodFor(f.state || 'idle'),
      });
    } catch (e) { /* 同上 */ }
  }
}

// 兼容旧调用名（主题切换时只改色）
function botAvatarApplyTheme() {
  botAvatarApplyConfig();
}

/** 改形象后立刻生效（面板保存后调用）。
 *
 * 第 5 个参数传外观对象；不传 = 恢复默认（面板的「恢复默认」走这条路）。
 * 材质/尺寸变了要重建画布，只改颜色/形状则 update 就够。
 */
function botAvatarSetConfig(definition, color, eyeColor, mood, appearance) {
  _avatarCfg.definition = definition || null;
  _avatarCfg.color = color || '';
  _avatarCfg.eyeColor = eyeColor || '';
  _avatarCfg.mood = (mood === 'neutral' || mood === 'happy') ? mood : '';
  const a = botAvatarAppearance(appearance || AV_DEFAULT_APPEARANCE);
  _avatarCfg.material = a.material;
  _avatarCfg.scale = a.scale;
  _avatarCfg.bgShape = a.bgShape;
  _avatarCfg.bgColor = a.bgColor;
  if (botAvatarSyncAppearance()) botAvatarRebuild();
  else botAvatarApplyConfig();
}

/**
 * 从服务端取当前形象。失败就用默认形象继续 —— 形象是装饰性功能，
 * 不该因为它没取到就让欢迎页空着。
 */
async function botAvatarLoadConfig() {
  try {
    const r = await API.get('/api/avatar');
    _avatarCfg.definition = r && r.definition ? r.definition : null;
    _avatarCfg.color = (r && r.color) || '';
    _avatarCfg.eyeColor = (r && r.eye_color) || '';
    // 字段名是 snake_case：服务端 Pydantic 会静默忽略多余字段（上次 eyeColor 就这么丢的）
    _avatarCfg.mood = (r && r.mood) || '';
    _avatarCfg.material = (r && r.material) || 'fluffy';
    _avatarCfg.scale = (r && r.scale) || 1;
    _avatarCfg.bgShape = (r && r.bg_shape) || '';
    _avatarCfg.bgColor = (r && r.bg_color) || '';
    _avatarCfgLoaded = true;
    // 页面启动时已经按默认配置挂过一轮；取回的外观若不同，必须重建而不是 update
    if (botAvatarSyncAppearance()) botAvatarRebuild();
    else botAvatarApplyConfig();
  } catch (e) {
    // 未登录 / 接口不可用：用默认形象，不影响页面
    _avatarCfgLoaded = true;
  }
}

/* ===== 执行态悬浮头像 ===== */

const BOT_SESSION_AVATAR_KEY = 'sessionAvatarEnabled';

/** 会话内形象开关：默认开；主页欢迎页的大形象不受它控制。 */
function botAvatarSessionEnabled() {
  try { return localStorage.getItem(BOT_SESSION_AVATAR_KEY) !== '0'; } catch (e) { return true; }
}

function botAvatarSetSessionEnabled(on) {
  try { localStorage.setItem(BOT_SESSION_AVATAR_KEY, on ? '1' : '0'); } catch (e) { /* 隐私模式 */ }
  if (on) {
    botAvatarFloatSync();
  } else {
    botAvatarFloatHide();
  }
}

function botAvatarFloatEl() {
  return document.getElementById('chat-bot-float');
}

/** 可放置范围：只看消息区，不放进标题栏和输入区，也不许半个身子露出边界。 */
function botAvatarFloatBounds() {
  const el = botAvatarFloatEl();
  const area = document.getElementById('chat-area');
  const msgs = document.getElementById('chat-messages');
  if (!el || !area || !msgs) return null;
  const ar = area.getBoundingClientRect();
  const mr = msgs.getBoundingClientRect();
  const half = el.offsetWidth / 2;
  const top = Math.max(0, mr.top - ar.top) + half + 6;
  const bottom = Math.max(top, mr.bottom - ar.top - half - 8);
  return {
    area: ar,
    minX: half + 8,
    maxX: Math.max(half + 8, ar.width - half - 8),
    minY: top,
    maxY: bottom,
  };
}

function botAvatarFloatStoredPos() {
  try {
    const v = JSON.parse(localStorage.getItem(BOT_FLOAT_POS_KEY) || 'null');
    if (v && Number.isFinite(v.x) && Number.isFinite(v.y)) {
      return { x: Math.max(0, Math.min(1, v.x)), y: Math.max(0, Math.min(1, v.y)) };
    }
  } catch (e) { /* 坏数据当没设过 */ }
  return null;
}

/** 按当前聊天区尺寸换算成像素。没设过就清掉内联样式，回到 CSS 的默认位置。 */
function botAvatarFloatApplyPosition() {
  const el = botAvatarFloatEl();
  const b = botAvatarFloatBounds();
  if (!el || !b) return;
  const p = botAvatarFloatStoredPos();
  if (!p) {
    el.style.left = '';
    el.style.top = '';
    el.style.bottom = '';
    el.style.transform = '';
    return;
  }
  const x = Math.max(b.minX, Math.min(b.maxX, p.x * b.area.width));
  const y = Math.max(b.minY, Math.min(b.maxY, p.y * b.area.height));
  el.style.left = x + 'px';
  el.style.top = y + 'px';
  el.style.bottom = 'auto';
  el.style.transform = 'translate(-50%, -50%)';
}

/** 指针坐标 → 聊天区比例，存下来并立刻套用（套用时再夹一次边界）。 */
function botAvatarFloatSetPosition(clientX, clientY) {
  const el = botAvatarFloatEl();
  const b = botAvatarFloatBounds();
  if (!el || !b) return;
  const h = el.parentElement.getBoundingClientRect();
  const x = Math.max(b.minX, Math.min(b.maxX, clientX - h.left));
  const y = Math.max(b.minY, Math.min(b.maxY, clientY - h.top));
  try {
    localStorage.setItem(BOT_FLOAT_POS_KEY, JSON.stringify({ x: x / b.area.width, y: y / b.area.height }));
  } catch (e) { /* 隐私模式下写不了也能拖，只是刷新后不记得 */ }
  botAvatarFloatApplyPosition();
}

/** 播一段互动，然后回到原来那条姿态（不要打断正在进行的任务状态）。 */
function botAvatarFloatPlay() {
  const f = _botFloat;
  const el = botAvatarFloatEl();
  if (!f.handle || !el || !el.classList.contains('on')) return;
  const act = BOT_FLOAT_PLAYS[f.playIndex % BOT_FLOAT_PLAYS.length];
  f.playIndex += 1;
  const token = ++f.playToken;
  clearTimeout(f.playTimer);
  try {
    f.handle.update({ state: act.state, mood: 'happy' });
  } catch (e) { return; }
  f.playTimer = setTimeout(() => {
    if (token !== f.playToken) return;
    f.playTimer = 0;
    const name = f.state || 'idle';
    try {
      f.handle.update({ state: name, mood: botAvatarMoodFor(name) });
    } catch (e) { /* 状态已经销毁 */ }
  }, act.ms);
}

/** 按住拖位置、轻点播互动、连点两下回默认位置。只装一次，头像重建不重装。 */
function botAvatarFloatInstallInteractions() {
  const el = botAvatarFloatEl();
  if (!el || el.dataset.avInteractive) return;
  el.dataset.avInteractive = '1';
  let drag = null;
  let clickTimer = 0;
  let lastTap = 0;

  el.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !el.classList.contains('on')) return;
    e.preventDefault();
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
    el.classList.add('dragging');
    try { el.setPointerCapture(e.pointerId); } catch (err) { /* 老浏览器 */ }
  });

  el.addEventListener('pointermove', (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    if (!drag.moved && Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5) return;
    drag.moved = true;
    botAvatarFloatSetPosition(e.clientX, e.clientY);
  });

  const finish = (e, cancelled) => {
    if (!drag || e.pointerId !== drag.id) return;
    const moved = drag.moved;
    drag = null;
    el.classList.remove('dragging');
    try { el.releasePointerCapture(e.pointerId); } catch (err) { /* 已释放 */ }
    if (!moved && !cancelled) {
      // 连点两下复位。这里自己认两次 pointerup，不监听 dblclick —— pointerdown
      // 上的 preventDefault 会压掉兼容鼠标事件，dblclick 不一定还发得出来。
      const now = Date.now();
      if (now - lastTap < 320) {
        lastTap = 0;
        clearTimeout(clickTimer);
        clickTimer = 0;
        try { localStorage.removeItem(BOT_FLOAT_POS_KEY); } catch (err) { /* 同上 */ }
        botAvatarFloatApplyPosition();
        return;
      }
      lastTap = now;
      // 等一下再播；直接播的话第一下已经把动作换掉了
      clearTimeout(clickTimer);
      clickTimer = setTimeout(() => { clickTimer = 0; botAvatarFloatPlay(); }, 220);
    }
  };
  el.addEventListener('pointerup', (e) => finish(e, false));
  el.addEventListener('pointercancel', (e) => finish(e, true));
}

/**
 * 当前会话是否正在跑。
 *
 * ⚠️ 不能只判 `state.isStreaming`：切走再切回来时它可能已经是 false，
 * 而流对象还在（重连订阅）。也**不能**用「两个字段都为 null」来判断
 * 「是不是同一个会话」—— 没有当前会话时 isStreaming / streamingSessionId
 * 同时为 null，会得到「一直在跑」的错误结论。所以先要求 sid 非空。
 */
function botAvatarFloatBusy() {
  const sid = state.currentSessionId;
  if (!sid) return false;
  if (state.isStreaming && state.streamingSessionId === sid) return true;
  const c = state.sessionContainers && state.sessionContainers[sid];
  return !!(c && c.stream);
}

function botAvatarFloatShow(name) {
  if (!botAvatarSessionEnabled()) { botAvatarFloatHide(); return; }
  const el = botAvatarFloatEl();
  const api = botAvatarApi();
  if (!el || !api) return;

  clearTimeout(_botFloat.settleTimer);
  clearTimeout(_botFloat.destroyTimer);

  if (!_botFloat.handle) {
    const host = document.createElement('div');
    host.className = botAvatarHostClassName();
    el.appendChild(host);
    try {
      _botFloat.handle = api.mountAvatar(host, {
        definition: botAvatarDefinition(),
        color: botAvatarColor(),
        eyeColor: botAvatarEyeColor(),
        // 跟随指针是用户明确要的（原话「眼睛盯着鼠标的动态效果没有了」）：
        // 常驻之后它一直在，眼睛跟着走才像个活的。引擎用 window 级的 pointermove，
        // 容器上的 pointer-events:none 不影响。
        followPointer: true,
        // 这是全局唯一的一个常驻实例，值得花一个 WebGL 上下文换真毛发
        material: botAvatarMaterial(),
        state: name,
        mood: botAvatarMoodFor(name),
        label: '助手' + (FLOAT_LABELS[name] || ''),
      });
      _botFloat.host = host;
      _botFloat.state = name;
    } catch (e) {
      botAvatarFloatDestroy();
      return;
    }
  } else if (_botFloat.state !== name) {
    // 任务状态变了就停止互动动作，别让定时器把新姿态又改回旧表情
    _botFloat.playToken += 1;
    clearTimeout(_botFloat.playTimer);
    _botFloat.playTimer = 0;
    try {
      _botFloat.handle.update({
        state: name,
        // mood 必须和 state 一起传：引擎的 update 是浅合并，但表情是跟着姿态走的，
        // 分开传迟早会出现「状态切了、眼睛还停在笑」
        mood: botAvatarMoodFor(name),
        label: '助手' + (FLOAT_LABELS[name] || ''),
      });
      _botFloat.state = name;
    } catch (e) { /* 姿态切换失败就让它停在上一帧，不影响任务 */ }
  }

  el.classList.add('on');
  botAvatarFloatApplyPosition();
  el.title = FLOAT_LABELS[name] || '';

  // 完成 / 出错：给一眼看清的时间再回到待命，不是一闪而过。
  // 收的是「姿态」不是「头像本身」—— 它要一直浮在那儿（见 botAvatarFloatRest）。
  if (name === 'done' || name === 'blocked') {
    _botFloat.settleTimer = setTimeout(
      () => botAvatarFloatRest(),
      name === 'done' ? 1400 : 2600,
    );
  }
}

function botAvatarFloatDestroy() {
  clearTimeout(_botFloat.destroyTimer);
  clearTimeout(_botFloat.playTimer);
  _botFloat.playTimer = 0;
  _botFloat.playToken += 1;
  if (_botFloat.handle) {
    try { _botFloat.handle.destroy(); } catch (e) { /* 引擎内部异常不影响页面 */ }
  }
  if (_botFloat.host) _botFloat.host.remove();
  _botFloat.handle = null;
  _botFloat.host = null;
  _botFloat.state = null;
}

function botAvatarFloatHide() {
  const el = botAvatarFloatEl();
  if (!el) return;
  // 归零而不是只 clear：sync 用「settleTimer 非 0」判断"完成态还在演示"，
  // 只 clear 会让它以为演示永不结束，于是再也不收
  clearTimeout(_botFloat.settleTimer);
  _botFloat.settleTimer = 0;
  clearTimeout(_botFloat.playTimer);
  _botFloat.playTimer = 0;
  _botFloat.playToken += 1;
  el.classList.remove('on');
  el.removeAttribute('title');
  // 等淡出过渡走完再销毁画布；这期间又开了一轮就别销毁了
  clearTimeout(_botFloat.destroyTimer);
  _botFloat.destroyTimer = setTimeout(() => {
    if (!el.classList.contains('on')) botAvatarFloatDestroy();
  }, 320);
}

/**
 * 该不该常驻：已经有对话内容才常驻。
 *
 * 判据是「欢迎页在不在」而不是「有没有 sessionId」—— 草稿态（点了「新建对话」
 * 但还没说话）没有 sessionId，删掉会话后 currentSessionId 也是空的，两种情况下
 * 消息区都是欢迎页，那里已经有一颗大 logo，两颗并存是重复。
 */
function botAvatarFloatResident() {
  const sid = state.currentSessionId;
  if (!sid) return false;
  // 只看当前会话自己的容器，不能全文档查询：删除会话时 clearMessages() 会往
  // `__default__` 容器里塞一个欢迎页留着（那个容器 display:none 但仍在 DOM 里），
  // 全文档 querySelector 会命中它 → 判成「还在欢迎页」→ 切回原对话头像不出现。
  const c = state.sessionContainers && state.sessionContainers[sid];
  if (!c || !c.element) return false;
  return !c.element.querySelector('.welcome-message');
}

/**
 * 回到常驻态：有内容就停在「待命」，还在欢迎页才真正收起。
 *
 * 常驻是用户的明确要求（原话「能一直浮在对话框上面吗，我问完一句话加载完就没了」）：
 * 一轮结束后只把姿态降回 idle，不做淡出。
 */
function botAvatarFloatRest() {
  _botFloat.settleTimer = 0;
  if (botAvatarFloatResident()) botAvatarFloatShow('idle');
  else botAvatarFloatHide();
}

/**
 * 把一条 SSE 事件翻译成姿态。只关心「现在在干什么」这一层，
 * 不碰正文渲染 —— 那部分仍在 04-stream.js 里。
 */
function botAvatarFloatFromEvent(parsed) {
  // 后台会话的事件也走这里：先判「当前会话是不是在跑」，不是就当没发生
  if (!botAvatarSessionEnabled() || !parsed || !botAvatarFloatBusy()) return;

  const t = parsed.type;
  if (t === 'thought') return botAvatarFloatShow('thinking');
  if (t === 'tool_call' || t === 'tool_result' || t === 'tool_summary') {
    return botAvatarFloatShow('working');
  }
  if (t === 'approval_required') return botAvatarFloatShow('waiting');
  if (t === 'approval_resolved' || t === 'approval_skipped') {
    return botAvatarFloatShow('working');
  }
  if (t === 'status') {
    const text = parsed.content || '';
    if (/审批|批准/.test(text)) return botAvatarFloatShow('waiting');
    if (/工具|执行|调用/.test(text)) return botAvatarFloatShow('working');
    return botAvatarFloatShow('thinking');
  }
  if (t === 'error') return botAvatarFloatShow('blocked');
  if (t === 'done') return botAvatarFloatShow('done');
}

/** 一轮结束：'done' 庆祝一下再回待命，'error' 停在告警姿态，'abort' 立刻回待命。 */
function botAvatarFloatSettle(kind) {
  if (kind === 'abort') {
    botAvatarFloatRest();
    return;
  }
  botAvatarFloatShow(kind === 'error' ? 'blocked' : 'done');
}

/** 按会话当前状态对齐悬浮头像（切换会话、回到欢迎页时调用）。 */
function botAvatarFloatSync() {
  if (!botAvatarSessionEnabled()) { botAvatarFloatHide(); return; }
  if (botAvatarFloatBusy()) {
    // 判「可见」而不是判「有没有 handle」：收起时画布要 320ms 后才销毁，
    // 这期间 handle 还在、元素已经淡出，只看 handle 会把头像留在收起态。
    const el = botAvatarFloatEl();
    if (!_botFloat.handle || !el || !el.classList.contains('on')) {
      botAvatarFloatShow('thinking');
    }
    return;
  }
  // 完成态还在演示中就别打断它
  if (_botFloat.settleTimer) return;
  botAvatarFloatRest();
}

/* ===== 初始化 ===== */

function initBotAvatar() {
  // 引擎没加载成功（文件缺失、被拦）→ 整块降级，静态 logo 照旧显示
  if (!botAvatarApi()) return;

  // 首屏挂载前先下发外观属性，否则最初那几帧会按「没有 data-av-material」渲染
  botAvatarSyncAppearance();
  botAvatarFloatInstallInteractions();
  botAvatarFloatApplyPosition();
  // 窗口或侧栏宽度变了，按比例重新定位；不然拖过之后会粘在旧像素上
  window.addEventListener('resize', botAvatarFloatApplyPosition);
  const area = document.getElementById('chat-area');
  if (area && window.ResizeObserver) new ResizeObserver(botAvatarFloatApplyPosition).observe(area);
  botAvatarScan(document.body);
  // 形象存在服务端：先按默认形象上屏，取到自定义后再换一次，欢迎页不会空等
  botAvatarLoadConfig();
  // 刷新页面时可能已经恢复着某个会话，直接把悬浮头像对齐过去（待命）
  botAvatarFloatSync();

  new MutationObserver((records) => {
    records.forEach((m) => {
      m.addedNodes.forEach((n) => {
        if (n.nodeType !== 1) return;
        botAvatarScan(n);
        // 欢迎页重新出现 = 回到「还没开始聊」，此时不该有常驻头像
        if (n.classList.contains('welcome-message')) setTimeout(botAvatarFloatSync, 0);
      });
      m.removedNodes.forEach((n) => {
        if (!(n instanceof Element)) return;
        // 只认两类被移除的节点：整个欢迎页，或带着头像的容器
        if (n.classList.contains('welcome-message') || n.querySelector('.' + BOT_AVATAR_HOST_CLASS)) {
          botAvatarDestroy(n);
        }
        // 欢迎页被第一条消息顶掉 = 这个会话有内容了 → 该常驻了。
        // 刷新页面恢复历史时正是这个时刻，此处不捞就得到下一次发消息才出现。
        if (n.classList.contains('welcome-message')) setTimeout(botAvatarFloatSync, 0);
      });
    });
  }).observe(document.body, { childList: true, subtree: true });

  // 浅色/深色/跟随系统都会改 <html class>，头像要跟着换色
  let lastDark = document.documentElement.classList.contains('dark');
  new MutationObserver(() => {
    const dark = document.documentElement.classList.contains('dark');
    if (dark === lastDark) return;
    lastDark = dark;
    botAvatarApplyConfig();
  }).observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
}

document.addEventListener('DOMContentLoaded', initBotAvatar);
