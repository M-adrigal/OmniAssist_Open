/* weather-fx.js
 * 降水层：雨丝与雪花，画在一块覆盖全屏的 canvas 上。
 *
 * 为什么不用视频素材
 * ------------------
 * 底图（bg-light.jpg / bg-dark.jpg）是一张抽象散景——虚化的彩色光斑，
 * 不是风景照。实拍雨景视频叠上去，画面会从「柔和虚化」跳到「街道实拍」，
 * 风格当场就断了；而带透明通道的雨幕素材只提供一种固定密度，
 * 分不出毛毛雨和暴雨。程序化粒子体积为 0、可按天象与时段实时改密度、
 * 没有循环接缝、不占首屏带宽，这四项正好对应上面四个问题。
 *
 * 为什么用 canvas 而不是 CSS 动画
 * ------------------------------
 * 雨要像雨，需要三件事同时成立：密度随天象变、雨丝长短快慢有远近层次、
 * 速度随屏幕高度缩放。CSS 只能给一条固定条纹做匀速平移，
 * 那是「下雨的示意图」，不是雨。
 *
 * 依赖：无。纯函数导出到 window.WeatherFX，同时兼容 CommonJS 供 node 单测。
 * 渲染入口 create(canvas) 才碰 DOM。
 */
(function (global) {
  'use strict';

  // density = 平均每多少平方像素一根。数值是看图调出来的：
  // 第一版（rain 11000）在 1280×820 上只有 82 根，截出来是「几道白色划痕」，
  // 不是下雨。真正的雨在画面上是「密集的斜线纱」，1280 宽下要 250 根以上才成立。
  var SPEC = {
    none:       { kind: 'none', density: 0,     speed: 0,    alpha: 0,    len: 0 },
    drizzle:    { kind: 'rain', density: 15000, speed: 0.50, alpha: 0.42, len: 0.50 },
    rain:       { kind: 'rain', density: 3600,  speed: 0.85, alpha: 0.72, len: 0.85 },
    heavy_rain: { kind: 'rain', density: 2300,  speed: 1.10, alpha: 1.00, len: 1.00 },
    thunder:    { kind: 'rain', density: 2600,  speed: 1.15, alpha: 0.95, len: 1.00 },
    snow:       { kind: 'snow', density: 5200,  speed: 1.00, alpha: 0.85, len: 1.00 }
  };

  // 深度层：越靠近镜头的雨丝越快、越长、越亮。
  // 只有一层速度的雨看起来像屏幕上的划痕。
  var DEPTHS = [
    { speed: 0.55, len: 0.55, width: 1.0, alpha: 0.50 },
    { speed: 0.82, len: 0.82, width: 1.15, alpha: 0.78 },
    { speed: 1.15, len: 1.15, width: 1.35, alpha: 1.00 }
  ];

  var BASE_SPEED = 1050;     // px/s，1440 宽屏下的基准落速
  var BASE_LEN = 44;         // px，单根雨丝基准长度（太短像划痕，太长像流星）
  var RAIN_ANGLE = 0.17;     // 弧度，约 10°，风把雨吹斜一点才自然
  var MAX_RAIN = 900;        // 粒子数上限，防止超宽屏把帧率拖下去
  var MAX_SNOW = 500;
  var MAX_DPR = 2;           // 视网膜屏按 2 倍画就够了，3 倍只多耗电
  var FRAME_MS = 1000 / 40;  // 40fps 封顶：雨丝这个速度下看不出与 60 的差别

  // 雨丝颜色按时段变：白天是冷白，夜里要压暗压蓝，
  // 否则纯白的线在深蓝夜空中会像雪。
  var TINT = {
    dawn:      { rgb: '236,242,255', k: 0.88 },
    morning:   { rgb: '240,246,255', k: 1.00 },
    noon:      { rgb: '240,246,255', k: 1.00 },
    afternoon: { rgb: '238,244,255', k: 0.96 },
    dusk:      { rgb: '248,232,222', k: 0.82 },
    night:     { rgb: '206,222,250', k: 0.68 }
  };

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  /* 天象 → 绘制规格。未知天象按 none 处理：
     宁可没有降水，也不要在一个奇怪的值上画出莫名其妙的东西。 */
  function precipSpec(sky) {
    return SPEC[sky] || SPEC.none;
  }

  /* 粒子数：面积除以密度。上限存在的意义是「4K 屏不卡」，
     而不是「超过就少画」——超出上限时靠降低密度而不是截断，
     否则宽屏上会出现「左半边有雨右半边没有」。 */
  function particleCount(spec, area, max) {
    if (!spec || spec.kind === 'none' || !spec.density) return 0;
    var cap = max || (spec.kind === 'snow' ? MAX_SNOW : MAX_RAIN);
    var n = Math.round(area / spec.density);
    return clamp(n, 0, cap);
  }

  // 速度随屏幕高度线性缩放：900 高是基准，再夹到 0.7~1.6 倍，
  // 免得 4K 上雨丝快到变成糊线、小窗上慢到像飘。
  function scaleFor(height) {
    return clamp(height / 900, 0.7, 1.6);
  }

  /* 确定性伪随机。粒子点位必须可复现：
     同一场测试跑两次得到同一批坐标，失败的时候才能逐根对账。 */
  function makeRandom(seed) {
    var s = seed >>> 0 || 1;
    return function () {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    };
  }

  /* 造一批粒子。全部字段在出生时定好，之后每帧只改坐标——
     每帧 new 对象会让 GC 在雨密的时候周期性卡一下。 */
  function seedParticles(count, kind, w, h, rnd, spec) {
    var rand = rnd || makeRandom(20261120);
    var scale = scaleFor(h);
    var out = [];
    for (var i = 0; i < count; i++) {
      var d = DEPTHS[i % DEPTHS.length];
      var p = {
        x: rand() * w,
        y: rand() * h,
        depth: i % DEPTHS.length,
        phase: rand() * Math.PI * 2
      };
      if (kind === 'snow') {
        p.spd = (34 + rand() * 62) * spec.speed * (0.7 + d.speed * 0.5);
        p.r = 1.6 + rand() * 1.9;
        p.a = (0.42 + rand() * 0.50) * d.alpha;
        p.sway = 10 + rand() * 22;
      } else {
        p.spd = BASE_SPEED * spec.speed * d.speed * scale * (0.85 + rand() * 0.3);
        p.len = BASE_LEN * spec.len * d.len * scale * (0.8 + rand() * 0.45);
        p.a = (0.35 + rand() * 0.55) * d.alpha;
      }
      out.push(p);
    }
    return out;
  }

  /* 单步推进。纯函数（只改传入的粒子），不给 DOM 任何依赖，
     所以整条运动逻辑可以在 node 里按秒推进来验算。 */
  function advanceParticles(ps, kind, dtSec, w, h, elapsed) {
    var tan = Math.tan(RAIN_ANGLE);
    for (var i = 0; i < ps.length; i++) {
      var p = ps[i];
      if (kind === 'snow') {
        p.y += p.spd * dtSec;
        // 雪的横向摆动用正弦：真实雪花是「打着旋」下来的，
        // 匀速横移看起来像被风吹的灰尘
        p.x += Math.cos(p.phase + elapsed * 1.6) * p.sway * dtSec;
        if (p.y - p.r > h) { p.y = -p.r * 2; p.x = Math.random() * w; }
      } else {
        p.y += p.spd * dtSec;
        p.x -= p.spd * dtSec * tan;
        // 从顶部重进时重新随机横坐标：所有雨丝在同一条斜线上回来会露馅
        if (p.y - p.len > h) { p.y = -p.len; p.x = Math.random() * (w + 80) - 40; }
        if (p.x < -60) p.x = w + 40;
      }
    }
    return ps;
  }

  /* ---------- 渲染 ---------- */

  function create(canvas, options) {
    if (!canvas || !canvas.getContext) return null;
    var opts = options || {};
    var ctx = canvas.getContext('2d');
    var dpr = 1, w = 0, h = 0;
    var spec = SPEC.none, kind = 'none', tint = TINT.noon, specK = 1;
    var particles = [];
    var raf = 0, last = 0, acc = 0, elapsed = 0, running = false;
    var reduced = typeof matchMedia === 'function'
      ? matchMedia('(prefers-reduced-motion: reduce)').matches : false;
    // 省流量模式：连动画都不要，只留一帧静态雨。
    // 登录页的装饰不值得为它消耗用户的流量套餐。
    // navigator.connection 不在标准类型里，按 any 取，否则 tsc --noEmit 报错。
    var nav = /** @type {any} */ (typeof navigator !== 'undefined' ? navigator : {});
    var saveData = !!(nav.connection && nav.connection.saveData);

    function resize() {
      var rect = canvas.getBoundingClientRect();
      var cw = Math.max(1, Math.round(rect.width || (global.innerWidth || 1280)));
      var ch = Math.max(1, Math.round(rect.height || (global.innerHeight || 800)));
      dpr = Math.min(global.devicePixelRatio || 1, MAX_DPR);
      if (cw === w && ch === h && canvas.width === Math.round(cw * dpr)) return;
      w = cw; h = ch;
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      rebuild();
    }

    function rebuild() {
      var want = (kind === 'none') ? 0 : particleCount(spec, w * h);
      if (particles.length !== want) {
        particles = seedParticles(want, kind, w, h, null, spec);
      }
    }

    function clear() {
      ctx.clearRect(0, 0, w, h);
    }

    function paint() {
      clear();
      if (kind === 'none' || particles.length === 0) return;
      if (kind === 'snow') {
        // 两层：外层一圈很淡的柔光，内层实心。
        // 单画实心点的话，雪片会和底图里那些散景光斑混成一片——
        // 底图本来就是一串虚化白点，静止画面里分不出谁是谁。
        // 每层合成一条 path 一次 fill：500 片时逐片 fill 要 1000 次。
        var i, p;
        ctx.beginPath();
        for (i = 0; i < particles.length; i++) {
          p = particles[i];
          ctx.moveTo(p.x + p.r * 2.0, p.y);
          ctx.arc(p.x, p.y, p.r * 2.0, 0, Math.PI * 2);
        }
        ctx.fillStyle = 'rgba(255,255,255,' + (0.16 * specK).toFixed(3) + ')';
        ctx.fill();

        ctx.beginPath();
        for (i = 0; i < particles.length; i++) {
          p = particles[i];
          ctx.moveTo(p.x + p.r, p.y);
          ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        }
        ctx.fillStyle = 'rgba(255,255,255,' + (0.88 * specK).toFixed(3) + ')';
        ctx.fill();
        return;
      }
      // 雨丝按深度分三组，每组一条 path 一次 stroke。
      // 逐根 beginPath/stroke 在 300 根时会把 3ms 变成 12ms。
      var tan = Math.tan(RAIN_ANGLE);
      for (var d = 0; d < DEPTHS.length; d++) {
        var dep = DEPTHS[d];
        ctx.beginPath();
        ctx.lineWidth = dep.width;
        ctx.lineCap = 'round';
        ctx.strokeStyle = 'rgba(' + tint.rgb + ',1)';
        for (var j = d; j < particles.length; j += DEPTHS.length) {
          var q = particles[j];
          ctx.moveTo(q.x, q.y);
          ctx.lineTo(q.x - q.len * tan, q.y - q.len);
        }
        ctx.globalAlpha = dep.alpha * specK;
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    function tick(now) {
      raf = requestAnimationFrame(tick);
      if (!last) last = now;
      var dt = now - last;
      last = now;
      if (dt < FRAME_MS) return;
      // 标签页切回来时 dt 可能是十几分钟，直接乘进去会让所有雨丝瞬移出界
      var dtSec = Math.min(dt, 100) / 1000;
      acc += dtSec;
      elapsed += dtSec;
      advanceParticles(particles, kind, dtSec, w, h, elapsed);
      paint();
    }

    function startLoop() {
      if (running || reduced || saveData) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      running = true;
      last = 0;
      raf = requestAnimationFrame(tick);
    }

    function stopLoop() {
      running = false;
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
    }

    function setScene(scene) {
      var s = scene || {};
      var next = precipSpec(s.sky);
      var nextKind = next.kind;
      // precipLevel 让「同一档天象」也能微调密度（后端以后可能按降水量细分）。
      // 注意方向：density 是「每根占多少面积」，值越小越密，
      // 所以强度低时要把它乘大，不是除小。
      var level = (typeof s.precipLevel === 'number') ? clamp(s.precipLevel, 0, 1) : 1;
      var effDensity = nextKind === 'none'
        ? 0 : next.density * (1 / (0.55 + 0.45 * level));

      // 天象或密度变了才重建粒子：每 5 分钟轮询都重建会让雨「跳一下」
      var changed = (nextKind !== kind) || (effDensity !== spec.density);

      kind = nextKind;
      spec = {
        kind: nextKind,
        density: effDensity,
        speed: next.speed,
        alpha: next.alpha,
        len: next.len
      };
      tint = TINT[s.period] || TINT.noon;
      // 只在这里合成一次：雨的 alpha 由「天象浓度 × 时段亮度」决定，
      // paint 里不再重复乘，否则夜间雨会按平方变淡
      specK = next.alpha * tint.k;

      // 整体浓度也走透明度：毛毛雨不该和暴雨一样亮
      canvas.style.opacity = nextKind === 'none'
        ? '0' : String(clamp(0.35 + 0.65 * level, 0, 1));

      if (changed) rebuild();
      // 同步先出一帧，不把「有没有雨」交给 rAF。
      // rAF 会被节流：标签页不可见、省电模式、无合成器的环境都可能一帧不跑，
      // 那时画面会停在上一档天象上。「算出了新天象」和「画出来」必须是同一个瞬间。
      paint();
      startLoop();
    }

    if (typeof global.addEventListener === 'function') {
      global.addEventListener('resize', function () { resize(); paint(); }, { passive: true });
      if (typeof document !== 'undefined') {
        document.addEventListener('visibilitychange', function () {
          if (document.visibilityState === 'visible') startLoop();
          else stopLoop();
        });
      }
    }

    resize();

    return {
      setScene: setScene,
      resize: resize,
      destroy: function () { stopLoop(); if (typeof global.removeEventListener === 'function') { /* 单页内只会建一次 */ } },
      // 供测试读取内部状态，不参与渲染
      _state: function () {
        return { kind: kind, count: particles.length, w: w, h: h, dpr: dpr, running: running };
      }
    };
  }

  var api = {
    create: create,
    precipSpec: precipSpec,
    particleCount: particleCount,
    seedParticles: seedParticles,
    advanceParticles: advanceParticles,
    scaleFor: scaleFor,
    makeRandom: makeRandom,
    SPEC: SPEC,
    DEPTHS: DEPTHS,
    TINT: TINT,
    RAIN_ANGLE: RAIN_ANGLE,
    BASE_SPEED: BASE_SPEED,
    BASE_LEN: BASE_LEN,
    MAX_RAIN: MAX_RAIN,
    MAX_SNOW: MAX_SNOW
  };

  global.WeatherFX = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
