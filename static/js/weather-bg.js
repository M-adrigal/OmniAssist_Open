/* weather-bg.js
 * 登录页天气背景：把 /api/weather/current 的结果翻译成几层叠加的色罩与星光。
 *
 * 为什么是「几层固定色 + 透明度」而不是直接换渐变：
 *   CSS 无法在两个不同的 linear-gradient 之间插值，换过去就是硬切。
 *   而纯色的 opacity 可以过渡，所以时段与天气的全部影响都收敛成
 *   暖 / 冷 / 压暗 / 去饱和 四个标量，各层只改 opacity。
 *
 * 首帧不等网络：start() 先用本地时间渲染一次，JSON 回来后再叠加天气。
 * 接口挂掉时用户看到的仍然是「这个时段应有的颜色」，只是没有天气修正。
 *
 * 依赖：无。导出到 window.WeatherBackground，同时兼容 CommonJS 供 node 单测。
 */
(function (global) {
  'use strict';

  var ENDPOINT = '/api/weather/current';
  var REFRESH_MS = 5 * 60 * 1000;
  var TRANSITION_MS = 1400;

  // 时段基础色：全部是 0~1 的强度，由 applyScene 写进对应层的 opacity。
  // 数值来自实测：底层照片平均亮度约 161，叠完这几层后
  // 正午≈160 / 傍晚≈144 / 夜间≈53（0~255）。夜间压到 50 上下才像夜，
  // 压到 78 时看起来仍是傍晚阴天——这是第一版截图暴露的问题。
  // 时段的明暗不再靠「叠黑色块」，而是靠底图的 brightness：
  // 半透明黑块会把暗部一起提亮（80 灰叠 55% 黑的算式里暗部反而变亮了 20），
  // 局部对比被压平，画面就成了「蒙了层纱」；brightness 只乘系数，明暗关系原样保留。
  // bri/sat/con 三个数乘在底图滤镜上，warm/cool 只负责「光是什么颜色」。
  var PERIOD_EFFECT = {
    dawn:      { warm: 0.18, cool: 0.00, dim: 0.00, bri: 0.92, sat: 0.90, con: 1.00 },
    morning:   { warm: 0.06, cool: 0.00, dim: 0.00, bri: 1.00, sat: 1.00, con: 1.00 },
    noon:      { warm: 0.00, cool: 0.02, dim: 0.00, bri: 1.00, sat: 1.00, con: 1.00 },
    afternoon: { warm: 0.03, cool: 0.04, dim: 0.00, bri: 0.99, sat: 0.98, con: 1.00 },
    dusk:      { warm: 0.28, cool: 0.02, dim: 0.04, bri: 0.78, sat: 0.94, con: 1.02 },
    night:     { warm: 0.00, cool: 0.26, dim: 0.00, bri: 0.34, sat: 0.58, con: 1.04 }
  };

  // 天气修正。dim/gray/cool 三层色块的总量刻意压在 0.16 以内——
  // 之前大雨叠到 0.64（底图只剩 36% 可见度）、雷雨 0.90（剩 10%），
  // 那不是「背景随天气变」，是「背景被灰泥盖死」。
  // 现在「阴」的感觉由 sat/bri 承担：去饱和 + 压亮度，对比度还在，所以是通透的阴天而不是雾。
  var SKY_EFFECT = {
    clear:      { dim: 0.00, gray: 0.00, cool: 0.00, bri: 1.00, sat: 1.00, con: 1.00, rain: 0,    snow: 0   },
    partly:     { dim: 0.00, gray: 0.03, cool: 0.00, bri: 0.98, sat: 0.90, con: 1.02, rain: 0,    snow: 0   },
    overcast:   { dim: 0.02, gray: 0.06, cool: 0.02, bri: 0.86, sat: 0.58, con: 1.05, rain: 0,    snow: 0   },
    // 雾是唯一该「糊」的天象，靠 gray 0.12 加低对比 con 0.92 表达，其余天象一律不许糊
    fog:        { dim: 0.00, gray: 0.12, cool: 0.00, bri: 1.00, sat: 0.52, con: 0.92, rain: 0,    snow: 0   },
    drizzle:    { dim: 0.02, gray: 0.05, cool: 0.04, bri: 0.93, sat: 0.76, con: 1.04, rain: 0.35, snow: 0   },
    rain:       { dim: 0.04, gray: 0.07, cool: 0.05, bri: 0.84, sat: 0.70, con: 1.06, rain: 0.70, snow: 0   },
    heavy_rain: { dim: 0.06, gray: 0.09, cool: 0.06, bri: 0.76, sat: 0.62, con: 1.08, rain: 1.00, snow: 0   },
    // 雪天靠 bri 压暗（不是叠黑块）：白雪花画在亮底上等于没画，
    // 但用色块压暗会把底图一起压成雾，所以只改亮度
    snow:       { dim: 0.02, gray: 0.05, cool: 0.02, bri: 0.80, sat: 0.44, con: 1.02, rain: 0,    snow: 0.7 },
    thunder:    { dim: 0.08, gray: 0.09, cool: 0.08, bri: 0.76, sat: 0.56, con: 1.10, rain: 0.90, snow: 0   }
  };

  var PERIODS = ['dawn', 'morning', 'noon', 'afternoon', 'dusk', 'night'];
  var SKIES = Object.keys(SKY_EFFECT);

  /* 天象中文名。左上角那行要写「晴 / 多云 / 阴」，就在这里映射——
     九档已经是本文件的产物，页面不该再维护一份自己的说法，
     否则加一档天象时背景变了、文字还停在「阴」。
     名字带不带「天」字按口语来：说「多云」不说「多云天」，说「小雨」不说「雨」。 */
  var SKY_LABEL = {
    clear: '晴', partly: '多云', overcast: '阴', fog: '雾',
    drizzle: '毛毛雨', rain: '小雨', heavy_rain: '大雨',
    snow: '雪', thunder: '雷阵雨'
  };

  function skyLabel(sky) {
    return SKY_LABEL[sky] || '';
  }

  /* 天象图标。内容是 24×24 viewBox 里的描边路径，描边色由外层 currentColor 给，
     所以深浅色模式不用各备一套。九档必须一一对应——
     缺一档时不显示图标（不是退化成「阴」的云），测试按 SKIES 反查会红。 */
  var CLOUD = '<path d="M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z"/>';
  /* 降水类要把云缩到上半区，给下面的雨雪腾位置。
     缩放会让描边一起变细，所以 g 上补一个反比宽度（1.6 / 0.82 ≈ 1.95），
     否则同一组图形里云比雨丝细一圈，看着像两个图标拼起来的。 */
  var CLOUD_UP = '<g transform="translate(2.2,-0.6) scale(0.82)" stroke-width="1.95">'
    + CLOUD + '</g>';
  var SKY_ICON = {
    clear:
      '<circle cx="12" cy="12" r="4.1"/>' +
      '<path d="M12 2.6v2.2M12 19.2v2.2M2.6 12h2.2M19.2 12h2.2' +
      'M5.4 5.4l1.6 1.6M17 17l1.6 1.6M18.6 5.4L17 7M7 17l-1.6 1.6"/>',
    // 太阳右上、云在左下：云压住太阳的左下角，读起来才是「云后面有太阳」
    partly:
      '<circle cx="16.8" cy="6.4" r="3"/>' +
      '<path d="M16.8 1.4v1.5M22.1 6.4h-1.5M20.6 2.6l-1 1.1M20.6 10.2l-1-1.1"/>' +
      '<g transform="translate(-0.4,3) scale(0.86)" stroke-width="1.86">' + CLOUD + '</g>',
    overcast: CLOUD,
    // 雾没有云滴，用两道横线：长度不一才不会读成「等号」
    fog: CLOUD_UP + '<path d="M4.4 18.4h13.2M7.4 21.4h10"/>',
    drizzle: CLOUD_UP + '<path d="M8.4 18.6v1.6M12 20.2v1.6M15.6 18.6v1.6"/>',
    rain: CLOUD_UP + '<path d="M9 18.2l-1.2 2.8M13.2 18.2l-1.2 2.8M17.4 18.2l-1.2 2.8"/>',
    heavy_rain: CLOUD_UP + '<path d="M8.2 17.8l-1.8 3.6M13 17.8l-1.8 3.6M17.8 17.8l-1.8 3.6"/>',
    // 雪花是三笔交叉（竖 + 两条斜），成六向。四笔「加号」在 16px 下会读成两颗星光
    snow: CLOUD_UP
      + '<path d="M7.8 18.2v3.6M6.9 18.4l1.8 3.2M8.7 18.4l-1.8 3.2"/>'
      + '<path d="M15.2 18.2v3.6M14.3 18.4l1.8 3.2M16.1 18.4l-1.8 3.2"/>',
    // 闪电从云里落下来：起点压在云身下沿、终点伸到云下
    thunder: CLOUD_UP + '<path d="M13 13.8l-2.9 4.2h3.2l-1.3 3.8"/>'
  };

  function skyIcon(sky) {
    return SKY_ICON[sky] || '';
  }

  var WEEK_LABEL = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

  /* 观测地此刻的日历分量。utc_offset 是天气接口按经纬度算的真实偏移，
     比访客本机时区更贴近「这个地方」；拿不到（接口 offline 时是 0）就用本机时间。
     把 0 当偏移用会显示 UTC，那比用访客本机时间更错，所以要显式判空。
     时间和日期共用这一段，否则两个函数各算一次，跨零点时会一个显示今天、一个显示昨天。 */
  function localParts(utcOffsetSec, now) {
    var d = now || new Date();
    if (typeof utcOffsetSec === 'number' && isFinite(utcOffsetSec)) {
      var s = new Date(d.getTime() + utcOffsetSec * 1000);
      return { y: s.getUTCFullYear(), mo: s.getUTCMonth() + 1, dd: s.getUTCDate(),
               wd: s.getUTCDay(), h: s.getUTCHours(), mi: s.getUTCMinutes() };
    }
    return { y: d.getFullYear(), mo: d.getMonth() + 1, dd: d.getDate(),
             wd: d.getDay(), h: d.getHours(), mi: d.getMinutes() };
  }

  function clockText(utcOffsetSec, now) {
    var p = localParts(utcOffsetSec, now);
    return (p.h < 10 ? '0' : '') + p.h + ':' + (p.mi < 10 ? '0' : '') + p.mi;
  }

  /* 「2026年11月20日 周五」。月日不补零：中文里写成「2026年11月05日」反而像编号 */
  function dateText(utcOffsetSec, now) {
    var p = localParts(utcOffsetSec, now);
    return p.y + '年' + p.mo + '月' + p.dd + '日 ' + WEEK_LABEL[p.wd];
  }

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  /* 时段判定。is_day 来自天气接口（按所在地太阳高度算），比纯本地时钟准；
     但两者会打架（比如接口返回 is_day=1 而此刻本地已 21 点），此时以「已入夜」为准，
     因为压暗一个本该亮的画面，比照亮一个本该暗的画面更不刺眼。 */
  function resolvePeriod(isDay, hour) {
    var nightByClock = (hour >= 19 || hour < 5);
    if (!isDay || nightByClock) {
      // 17~21 点之间即便太阳已落，仍给一段暖色余晖
      return (hour >= 17 && hour < 21) ? 'dusk' : 'night';
    }
    if (hour >= 5 && hour < 8) return 'dawn';
    if (hour >= 8 && hour < 11) return 'morning';
    if (hour >= 11 && hour < 14) return 'noon';
    if (hour >= 14 && hour < 17) return 'afternoon';
    return 'dusk';
  }

  /* 星光密度：云量 85% 以上完全看不到星，20% 以下算「满天」。
     用 0.7 次幂让「少云」这一档掉得慢一些——真实夜空的星星不是线性消失的。
     归零点从 70% 改到 85%：60% 云的「多云」按 70% 算只剩 14% 密度，
     落到画面上是「一颗都看不见」，而需求是「零星的星光」。 */
  function starDensity(period, cloud) {
    if (period !== 'night' && period !== 'dusk') return 0;
    var base = clamp((85 - cloud) / 85, 0, 1);
    var shaped = Math.pow(base, 0.7);
    // 黄昏天还没全黑，只透出最亮的那几颗
    return period === 'dusk' ? shaped * 0.35 : shaped;
  }

  /* 云影强度。只在夜里和黄昏叠加：白天底图是散景光斑，
     再糊一层云团只会脏，而夜里没有细节，要靠它把「多云」和「无云」分开。
     第二期这里算了两遍（cloudShadow 和 clouds），只有后一个被写进 CSS，
     前一个是死字段；第三期合并成一个，云的因果只剩一条线。 */
  function cloudLayer(period, sky, cloud) {
    if (period !== 'night' && period !== 'dusk') return 0;
    var base = clamp(cloud / 100, 0, 1) * 0.55;
    // 雾比云更贴地、更白。夜里只靠 gray 层会把画面压成一个平面的灰，
    // 补一层云影才有「有东西挡在前面」的体积感。
    if (sky === 'fog') base = Math.min(0.72, base + 0.18);
    return base;
  }

  /* 纯函数：天气 + 小时 → 视觉参数。所有渲染都只读这个结果，
     所以视觉规则可以脱离 DOM 测试。 */
  function computeScene(weather, hour) {
    var w = weather || {};
    var sky = SKY_EFFECT[w.sky] ? w.sky : 'clear';
    var cloud = (typeof w.cloud === 'number') ? clamp(w.cloud, 0, 100) : 0;
    var isDay = (w.is_day === 0 || w.is_day === false) ? 0 : 1;

    var period = resolvePeriod(isDay, hour);
    var p = PERIOD_EFFECT[period];
    var s = SKY_EFFECT[sky];

    return {
      period: period,
      sky: sky,
      warm: clamp(p.warm + (sky === 'clear' ? 0.01 : 0), 0, 0.6),
      cool: clamp(p.cool + s.cool, 0, 0.6),
      dim: clamp(p.dim + s.dim, 0, 0.65),
      gray: clamp(s.gray, 0, 0.6),
      // 滤镜三个数是乘法关系：时段压暗 × 天气压暗。夹在合理区间，
      // 免得「深夜 + 雷雨」乘出 0.2 倍亮度，画面直接黑掉。
      bri: clamp(p.bri * s.bri, 0.26, 1.25),
      sat: clamp(p.sat * s.sat, 0.30, 1.20),
      con: clamp(p.con * s.con, 0.85, 1.20),
      star: starDensity(period, cloud),
      clouds: cloudLayer(period, sky, cloud),
      precip: s.snow > 0 ? 'snow' : (s.rain > 0 ? 'rain' : 'none'),
      precipLevel: Math.max(s.rain, s.snow)
    };
  }

  /* 确定性伪随机：星空点位必须每 5 分钟刷新后仍是同一片，
     否则用户会觉得「星星在闪」。种子固定，点位就固定。 */
  function makeRandom(seed) {
    var s = seed >>> 0 || 1;
    return function () {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    };
  }

  // 星空：半径 0.8~2.6px、透明度 0.35~0.95。
  // 第一版是 0.7~2.2px / 0.30~0.85，1280 宽下大多数只有 1px，
  // 截出来几乎看不到——「星光点缀」变成了「几乎没星」。
  function starField(count) {
    if (count <= 0) return 'none';
    var rnd = makeRandom(20261120);
    var layers = [];
    for (var i = 0; i < count; i++) {
      var x = (rnd() * 100).toFixed(2);
      var y = (rnd() * 100).toFixed(2);
      var r = (0.8 + rnd() * 1.8).toFixed(2);
      var a = (0.35 + rnd() * 0.60).toFixed(2);
      layers.push('radial-gradient(' + r + 'px ' + r + 'px at ' + x + '% ' + y +
                  '%, rgba(255,255,255,' + a + ') 0%, rgba(255,255,255,0) 100%)');
    }
    return layers.join(', ');
  }

  // 满星时的点数。90 点在 1280×820 上每 1.2 万像素才一颗，太稀；
  // 220 点约每 4800 像素一颗，才是「点缀」的密度。
  var STAR_MAX = 220;

  /* 背景暗到什么时候把面板翻成深色。
     判据是「素材亮度 × 最终滤镜增益」，不是主题偏好：
     浅色主题的白面板叠在夜景上，52% 白透出来的是一块脏灰（#c9ccd1），
     背后又是均匀的夜空，backdrop-filter 连一个像素都不会变。 */
  var PANEL_DARK_LUMA = 95;

  /* 密度 → 整层透明度。密度低不代表整层要淡：
     0.26 的密度如果直接当透明度用，就是「又少又淡」，
     画面上等于没有星。这里做下限压缩，少的星星仍然看得见。 */
  function starOpacity(star) {
    return star <= 0 ? 0 : (0.70 + 0.30 * star);
  }

  /* ---------- 底景视频 ----------
   * 背景本身是一段循环视频（晴 / 多云 / 阴 / 雾 / 雪 / 夜），色罩与降水照旧叠在上面。
   * 六段素材只有六种「世界」，而天象有九档：降水不分底景，雨、毛毛雨、雷雨
   * 都用「阴」那段，雨丝由 canvas 画。素材站没有「天空 + 雨丝」这种东西——
   * 所有雨景素材都是街面或车内，叠到登录页上会抢掉卡片。
   */
  var SKY_TO_BG = {
    clear: 'clear',
    partly: 'partly',
    overcast: 'overcast',
    fog: 'fog',
    drizzle: 'overcast',
    rain: 'overcast',
    heavy_rain: 'overcast',
    thunder: 'overcast',
    snow: 'snow'
  };

  /* 底景选择：夜间优先——夜里要看的是「夜」，不是「阴」。
     所以夜间的雷雨也是夜景 + 雨丝，而不是白天那段阴天再压暗。 */
  function bgKeyFor(sky, period) {
    if (period === 'night') return 'night';
    return SKY_TO_BG[sky] || 'clear';
  }

  function manifest() {
    // 清单是另一个文件挂到 window 上的，不在标准类型里；
    // 与 weather-fx.js 取 navigator.connection 用的是同一种写法。
    var g = /** @type {any} */ (global);
    return g.WEATHER_VIDEO_MANIFEST || null;
  }

  /* 素材亮度归一。六段视频的原生亮度差得很远（雪 172 / 多云 111 / 夜 29），
     不归一就会出现「天气一变，整页亮度跳一截」。gain 把每段拉到 baseLuma，
     再交给时段与天气的两级乘法去定最终明暗。
     夜间素材 gain 会算到 5 左右，看着离谱但结果是对的：
     它先被拉到 145，再被夜间那档 bri 0.34 压回去。 */
  function clipGain(key, opts) {
    var m = manifest();
    if (!m || !m.clips || !m.clips[key]) return null;
    var luma = m.clips[key].luma;
    if (!(luma > 0)) return null;
    var gain = (m.baseLuma || 145) / luma;
    // 深色主题下整层底景要更暗，否则浅色主题的照片铺在深色界面上会很刺眼
    var o = opts || {};
    if (o.dark) gain *= 0.42;
    return clamp(gain, 0.2, 8);
  }

  /* 视频层是懒创建的：node 单测里没有 DOM，applyScene 会走到这里，
     必须返回 null 而不是报错。 */
  var videoEl = null;
  var videoKey = '';
  // 最近一次渲染用的场景。系统深浅色切换时要按同一份数据重算，不必重拉接口。
  var lastScene = null;

  function videoAllowed() {
    if (typeof document === 'undefined') return false;
    if (!manifest()) return false;
    // 减少动态效果：装饰性的运动不值得违背系统设置，此时退回渐变底
    if (global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches) return false;
    var nav = /** @type {any} */ (global.navigator);
    if (nav && nav.connection && nav.connection.saveData) return false;
    return true;
  }

  function ensureVideo() {
    if (videoEl) return videoEl;
    if (typeof document === 'undefined') return null;
    videoEl = document.getElementById('scene-video');
    return videoEl;
  }

  function syncVideo(scene) {
    if (!videoAllowed()) return null;
    var v = ensureVideo();
    if (!v) return null;

    var key = bgKeyFor(scene.sky, scene.period);
    var m = manifest();
    var clip = m.clips[key];
    if (!clip) return null;

    if (key !== videoKey) {
      videoKey = key;
      v.dataset.bg = key;
      v.poster = clip.poster;
      // preload="none" 只管「首屏别抢带宽」：真决定要放这一段时，必须把
      // preload 抬回 auto 并 load()，否则浏览器一直不发起请求——
      // 而下面的「解码出第一帧才淡入」又在等这个请求，两边互相等，画面永远停在渐变底。
      v.preload = 'auto';
      v.src = clip.src;
      try { v.load(); } catch (e) { /* 老浏览器没有 load 也不影响播放 */ }
      var p0 = v.play();
      if (p0 && p0['catch']) p0['catch'](function () { /* 被拦就等用户交互 */ });
    }

    // 首帧解码完就显示：不等 play() 的成功回调，否则自动播放被拦时
    // 页面会永远停在渐变底上，而用户其实已经能拿到海报帧。
    if (v.readyState >= 2) {
      markVideoReady(v);
    } else if (!v.__wxReadyHooked) {
      v.__wxReadyHooked = true;
      v.addEventListener('loadeddata', function () { markVideoReady(v); });
      v.addEventListener('canplay', function () { markVideoReady(v); });
      v.addEventListener('error', function () { v.classList.remove('is-ready'); });
    }
    return key;
  }

  function markVideoReady(v) {
    v.classList.add('is-ready');
    var p = v.play();
    if (p && p['catch']) p['catch'](function () { /* 自动播放被拦：留着海报帧 */ });
  }

  function pauseVideo(paused) {
    var v = ensureVideo();
    if (!v) return;
    if (paused) { try { v.pause(); } catch (e) {} }
    else if (v.classList.contains('is-ready')) {
      var p = v.play();
      if (p && p['catch']) p['catch'](function () {});
    }
  }

  /* 降水层是懒创建的：node 单测里没有 DOM，applyScene 会走到这里，
     必须返回 null 而不是报错。真正建 canvas 只在浏览器里发生一次。 */
  var fxLayer = null;
  function ensureFx() {
    if (fxLayer) return fxLayer;
    if (typeof document === 'undefined' || !global.WeatherFX) return null;
    var canvas = document.getElementById('scene-precip');
    if (!canvas) return null;
    fxLayer = global.WeatherFX.create(canvas);
    return fxLayer;
  }

  function isDarkTheme() {
    return !!(global.matchMedia && global.matchMedia('(prefers-color-scheme: dark)').matches);
  }

  function applyScene(scene, root) {
    var el = root || (typeof document !== 'undefined' ? document.documentElement : null);
    if (!el || !el.style) return;
    lastScene = scene;
    el.style.setProperty('--scene-warm', scene.warm.toFixed(3));
    el.style.setProperty('--scene-cool', scene.cool.toFixed(3));
    el.style.setProperty('--scene-dim', scene.dim.toFixed(3));
    el.style.setProperty('--scene-gray', scene.gray.toFixed(3));
    el.style.setProperty('--scene-star', scene.star.toFixed(3));
    el.style.setProperty('--scene-star-opacity', starOpacity(scene.star).toFixed(3));
    el.style.setProperty('--scene-clouds', (scene.clouds || 0).toFixed(3));

    // 底景滤镜：主题基础值（明/暗两套）后面接场景的三个乘数。
    // CSS 变量可以替换成函数序列，所以滤镜能拼起来，且 brightness/saturate/contrast
    // 都是可插值的——换天象时是平滑过渡，不是硬切。
    var bri = (scene.bri === undefined ? 1 : scene.bri);

    // 视频底景在场时再乘一个「素材亮度归一」增益。渐变底不需要：
    // 它本来就按同一套参数调的，乘了反而会亮过头。
    var bgKey = syncVideo(scene);
    if (bgKey) {
      var gain = clipGain(bgKey, { dark: isDarkTheme() });
      if (gain) bri = clamp(bri * gain, 0.18, 3.4);
    }

    el.style.setProperty('--scene-bri', bri.toFixed(3));
    el.style.setProperty('--scene-sat', (scene.sat === undefined ? 1 : scene.sat).toFixed(3));
    el.style.setProperty('--scene-con', (scene.con === undefined ? 1 : scene.con).toFixed(3));

    /* 面板明暗跟背景走，不跟主题走。
       夜间素材原生亮度只有 29，就算乘完增益也远低于白天那几段；
       这种底色上放浅色玻璃，卡片会变成一块没有材质的灰板。
       翻成深色玻璃后：白字有对比，背后透出来的是城市灯光而不是一片黑，
       模糊才看得出是玻璃。渐变兜底（没有视频）按基准亮度 145 算。 */
    var sceneLuma = 145;
    var mm = manifest();
    if (bgKey && mm && mm.clips && mm.clips[bgKey]) sceneLuma = mm.clips[bgKey].luma;
    if (el.classList) {
      el.classList.toggle('scene-dark', sceneLuma * bri < PANEL_DARK_LUMA);
    }

    if (typeof document !== 'undefined') {
      var stars = document.getElementById('scene-stars');
      if (stars) {
        var count = Math.round(scene.star * STAR_MAX);
        var img = starField(count);
        if (stars.style.backgroundImage !== img) stars.style.backgroundImage = img;
      }

      var fx = ensureFx();
      if (fx) fx.setScene(scene);
    }
  }

  function currentHour() {
    return new Date().getHours();
  }

  function requestJSON(url) {
    if (typeof fetch === 'function') {
      return fetch(url, { credentials: 'same-origin' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      });
    }
    return Promise.reject(new Error('fetch unavailable'));
  }

  function start(options) {
    var opts = options || {};
    var pollMs = opts.pollMs || REFRESH_MS;
    var timer = null;
    var stopped = false;

    // 首帧：不等网络，先按本地时间上色
    applyScene(computeScene({ sky: 'clear', cloud: 0, is_day: 1 }, currentHour()));

    function refresh() {
      if (stopped) return;
      requestJSON(opts.endpoint || ENDPOINT).then(function (data) {
        if (!data || data.ok !== true) return;
        applyScene(computeScene(data, currentHour()), opts.root);
        if (opts.onUpdate) opts.onUpdate(data);
      })['catch'](function () {
        // 取不到就保持当前画面。登录页不该因为天气接口不可用而出现任何异常提示。
      });
    }

    function schedule() {
      clearTimeout(timer);
      // 页面在后台时不轮询：用户看不见，白耗流量与上游额度
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      timer = setTimeout(function () { refresh(); schedule(); }, pollMs);
    }

    refresh();
    schedule();

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible') { refresh(); schedule(); pauseVideo(false); }
        else { clearTimeout(timer); pauseVideo(true); }
      });

      // 系统深浅色切换时不重新请求天气，只重算底景亮度增益
      if (global.matchMedia) {
        var mq = global.matchMedia('(prefers-color-scheme: dark)');
        var onTheme = function () { if (lastScene) applyScene(lastScene, opts.root); };
        if (mq.addEventListener) mq.addEventListener('change', onTheme);
        else if (mq.addListener) mq.addListener(onTheme);
      }
    }

    return {
      stop: function () { stopped = true; clearTimeout(timer); },
      refresh: refresh,
      transitionMs: TRANSITION_MS
    };
  }

  var api = {
    computeScene: computeScene,
    resolvePeriod: resolvePeriod,
    starDensity: starDensity,
    starOpacity: starOpacity,
    cloudLayer: cloudLayer,
    bgKeyFor: bgKeyFor,
    clipGain: clipGain,
    SKY_TO_BG: SKY_TO_BG,
    applyScene: applyScene,
    pauseVideo: pauseVideo,
    start: start,
    skyLabel: skyLabel,
    skyIcon: skyIcon,
    clockText: clockText,
    dateText: dateText,
    SKY_LABEL: SKY_LABEL,
    SKY_ICON: SKY_ICON,
    PERIODS: PERIODS,
    SKIES: SKIES,
    PERIOD_EFFECT: PERIOD_EFFECT,
    SKY_EFFECT: SKY_EFFECT,
    STAR_MAX: STAR_MAX,
    REFRESH_MS: REFRESH_MS
  };

  global.WeatherBackground = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
