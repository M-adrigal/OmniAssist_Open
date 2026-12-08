/* ============================================================================
 * login-intro.js —— 登录页入场动画
 *
 * 四段：
 *   1. 星场 + 中央一团缓缓自转的银河（核球 + 棒 + 螺旋臂） + 斜向数据链流星，
 *      中间一个数码管 ENTER 按钮，等你敲回车或点它
 *   2. ENTER 收成一条线，方形 logo 从中心旋出（方框先到、环再转出来）
 *   3. OmniAssist 从左往右擦出来
 *   4. logo 缩成小块，抛物线飞向登录卡片里的品牌位，登录页随之浮上来
 *
 * 两层画布：底层（#intro-field）是星场，只在改尺寸/换肤时画一次；
 * 上层（#intro-rain）是银河和流星，每帧整屏重画。
 *
 * 为什么不用 WebGL：全是 2D 绘制，Canvas 2D 每帧几百次 fillText 毫无压力；
 * 登录页是首屏，不值得为这点效果多背一个上下文和一份 shader。
 *
 * 明暗跟随系统偏好，不是主题设置：晚上打开就是黑底白链。
 * 整个模块只做一件事——播完就把自己从 DOM 里摘掉，登录页保持原样。
 * ========================================================================== */
(function () {
  'use strict';

  /** querySelector 的 HTMLElement 版本：登录页几个节点要读 offset* / style。 */
  function q(sel) {
    return /** @type {HTMLElement|null} */ (document.querySelector(sel));
  }

  var intro = document.getElementById('intro');
  if (!intro) return;
  // 给页面底部的兜底看：脚本确实跑起来了，别把覆盖层清掉
  document.body.dataset.introLive = '1';

  var body = document.body;
  // 标注成 HTMLCanvasElement：不标的话 getElementById 回来的是 HTMLElement，
  // tsc 不认 getContext，类型检查会卡在这一行
  var canvas = /** @type {HTMLCanvasElement} */ (document.getElementById('intro-rain'));
  var field = /** @type {HTMLCanvasElement} */ (document.getElementById('intro-field'));
  var galCv = /** @type {HTMLCanvasElement} */ (document.getElementById('intro-galaxy'));
  var btnEnter = document.getElementById('intro-enter');
  var btnSkip = document.getElementById('intro-skip');
  var brand = document.getElementById('intro-brand');
  var logo = document.getElementById('intro-logo');
  var mark = document.getElementById('intro-mark');

  // 字符集：只要「像数据」的东西，不加汉字——汉字在这个字号下认不出来，
  // 反而会让整屏变成糊点。
  var CHARS = '0123456789ABCDEF:/<>[]{}=+*';

  // 12px：比原来的竖排雨略小。流星是「从眼前掠过」的东西，字号大了会跟
  // 中央的按钮和品牌区抢地方。
  var FONT = '12px ui-monospace, SFMono-Regular, Menlo, monospace';

  /* 流星：一条斜向掠过的链，字符沿运动的反方向排开，越靠尾越淡，头部一点辉光。
     换掉原来的竖排字符雨的理由——竖排雨在任何界面里都读作「终端」，
     而斜向掠过的流星才配得上背后那片星场，也是「数据在流动」更直接的写法。 */
  var METEOR_COUNT = 11;
  var METEOR_STEP = 14;        // 相邻两个字符的距离
  var METEOR_LEN_MIN = 12;
  var METEOR_LEN_MAX = 24;
  var METEOR_SPEED_MIN = 460;
  var METEOR_SPEED_MAX = 860;
  // 基准方向：向右下偏 23°。每条再叠 ±7°，看着是一场雨而不是一支队伍
  var METEOR_ANGLE = Math.atan2(1, 0.42);

  var mqQuiet = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  var raf = 0;
  var meteors = [];
  var cw = 0;
  var ch = 0;
  var started = false;
  // finished = 入场演出结束（UI 已撤）；银河要留下来当登录页背景，所以它
  // 不跟着一起停。真正停止整个循环的是 stopped（页面卸载/矮屏省电）。
  var finished = false;
  var stopped = false;
  var lastTs = 0;
  // 银河层的重绘节拍：它转得很慢，30fps 就够，省一半的路径构建
  var galCtx = null;
  var galLast = 0;
  var galDrawn = false;
  // 左上角品牌占的那块矩形（视口坐标），画流星时绕开它
  var MARK_SAFE = null;

  /* ---------- 明暗 ---------- */

  // 入场层恒为暗场，不再跟随系统。
  // 白天那套（白底黑链 + 浅色星场）在浅色系统上跟后面的白底登录页连成一片白，
  // 既没有黑底那种「聚光」的层次，星点和链子也失去了对比——看着反而突兀。
  // 这里保留一个函数而不是把 true 撒得到处都是：星场、银河、流星光斑、按钮
  // 四处都要问一次「现在是不是暗场」，将来真要恢复跟随，只改这一行。
  function isDark() {
    return true;
  }

  function paint() {
    buildGlow();
    // 底层是静态的，换肤必须重画一遍，否则星点还停在上一套颜色上。
    // 流星每帧全清重画，不用管；银河的配色是生成时烘进去的，要整份重建。
    if (cw) {
      drawField();
      buildGalaxy();
      galDrawn = false;
    }
  }

  /* ---------- 画布准备 ---------- */

  // 两层画布共用：设置像素尺寸、按 dpr 缩放、返回 2d 上下文。
  // 改尺寸会把上下文状态全部重置，所以 font / baseline 每次都要重设一遍。
  function fit(cv) {
    var dpr = Math.min(2, window.devicePixelRatio || 1);
    cv.width = Math.round(cw * dpr);
    cv.height = Math.round(ch * dpr);
    cv.style.width = cw + 'px';
    cv.style.height = ch + 'px';
    var ctx = cv.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.textBaseline = 'top';
    ctx.font = FONT;
    return ctx;
  }

  /* ---------- 底层：星场 ---------- */

  function dot(ctx, x, y, r, ink, a) {
    // 写成 !(a > 0.004) 而不是 a <= 0.004：少传一个参数时 a 是 undefined，
    // 用 <= 判不出来，会在 toFixed 上抛掉整帧画面。
    if (!(a > 0.004)) return;
    ctx.fillStyle = 'rgba(' + ink + ',' + (a > 1 ? 1 : a).toFixed(3) + ')';
    ctx.beginPath();
    ctx.arc(x, y, r, 0, 6.2832);
    ctx.fill();
  }

  // 只在改窗口尺寸和换肤时各画一次。之后这一层就是个静态位图，
  // 呼吸交给 CSS 合成，不占每帧开销。银河不在这里——它要转，
  // 每帧重画，跟上层的流星一起走 #intro-rain 那张画布。
  function drawField() {
    var ctx = fit(field);
    var dark = isDark();
    var starInk = dark ? '196, 224, 255' : '24, 38, 64';

    // 星场。密度按面积算：写死颗数在 2560 宽的屏上会稀得像没画。
    // 一成多带十字芒——没有大小差，整片读起来就是均匀噪点，不像星星。
    var count = Math.round((cw * ch) / 6200);
    for (var i = 0; i < count; i++) {
      var sx = Math.random() * cw;
      var sy = Math.random() * ch;
      var big = Math.random() < 0.13;
      var r = big ? 1.3 + Math.random() * 1.1 : 0.6 + Math.random() * 0.7;
      // 浅色下压淡一档：背景星跟银河一样是深色点，两边同样浓就分不出主次
      var a = dark ? 0.16 + Math.random() * 0.52 : 0.10 + Math.random() * 0.26;
      dot(ctx, sx, sy, r, starInk, big ? a * 1.5 : a);
      if (big && Math.random() < 0.55) {
        ctx.strokeStyle = 'rgba(' + starInk + ',' + (a * 0.4).toFixed(3) + ')';
        ctx.lineWidth = 0.7;
        ctx.beginPath();
        ctx.moveTo(sx - r * 3.6, sy);
        ctx.lineTo(sx + r * 3.6, sy);
        ctx.moveTo(sx, sy - r * 3.6);
        ctx.lineTo(sx, sy + r * 3.6);
        ctx.stroke();
      }
    }

  }

  /* ---------- 中央银河 ----------
     为什么不是一颗行星：行星转起来只有「环在抖」一种运动，看两秒就没了；
     螺旋臂加差速自转能同时给出「结构」和「一直在变」两件事——而且它跟这个平台
     的运行方式对得上：中心一团在调度，外面几圈各自转着、又都朝同一个方向走。

     为什么臂不能按自己的速度转：真星系里星是各自绕行的（内快外慢），如果整条臂
     也跟着各自转，差速会在半分钟内把它剪成同心圆，臂就没了。所以臂做成「图案」：
     臂上的点跟图案同一个角速度刚体转，形状永远稳定；另外铺一层大量盘面散星，按
     各自的 ω(k) 绕行、穿过臂时被提亮（密度波）。一个提供结构，一个提供流动。 */
  var galaxy = null;
  var GAL_RAMP = null;

  // alpha 量化成 60 档预先生成字符串：每帧三千多个点，逐点拼 'rgba(...,0.037)'
  // 这种字符串比画点本身还贵。画的时候只做一次数组取值。
  function makeRamp(rgb) {
    var out = [];
    for (var i = 0; i <= 60; i++) {
      out.push('rgba(' + rgb + ',' + (i / 60).toFixed(2) + ')');
    }
    return out;
  }

  // 固定种子的线性同余随机。这颗星系每次打开都长同一个样——否则「这一版好不好
  // 看」全靠运气，你截的图和我的截图也不是同一颗，讨论起来没有共同对象。
  // 它一直转，所以画面照样不重复。
  var seed = 20261128;
  function rnd() {
    seed = (seed * 1664525 + 1013904223) % 4294967296;
    return seed / 4294967296;
  }

  // 三个均匀数求和近似正态：够用，且没有 exp 的开销
  function gauss() {
    return (rnd() + rnd() + rnd() - 1.5) * 1.2;
  }

  // 尺寸、配色、点数都在这里定。只在改窗口尺寸和换肤时跑一次，
  // 每帧只做「把已有角度加上 dt」这一件事。
  function buildGalaxy() {
    seed = 20261128;                              // 每次重建都是同一颗星系
    var dark = isDark();
    // 横屏按高度定，再用宽度封顶；竖屏反过来——那种尺寸下按钮本身就占了
    // 一半宽，盘要是还按高度算（会被宽度限制到一百多像素），整颗星就只剩
    // 按钮周围一圈，等于没有
    var R = cw >= ch ? Math.min(ch * 0.58, cw * 0.44) : Math.min(ch * 0.36, cw * 0.48);
    // 盘面压扁比：决定它看起来有多斜。竖屏横向撑满也只有四百像素宽，
    // 纵向却空着一大半，所以让盘立起来一些，别被压成一条扁带。
    var S = cw >= ch ? 0.52 : 0.68;
    var tilt = (-15 * Math.PI) / 180;             // 完全水平像示意图，斜一点才像飘着
    var PITCH = Math.tan((12 * Math.PI) / 180);   // 螺旋臂缠绕的松紧
    // 臂不从核球中心起，而是从「棒」的两端起。银河系本身就是棒旋星系；
    // 而且中心正被 ENTER 按钮压着，臂真从中心出来，露出来的只剩两段对不上
    // 的弧——那就成了两个弧，不是一条旋臂。
    var K0 = 0.42;
    var PAT = 0.13;                               // 臂图案角速度，约 48 秒一圈
    var TWO = 6.2832;

    // 盘面差速自转：内圈快、外圈慢
    function omega(k) { return 0.19 / (0.35 + k); }
    // 对数螺旋：半径 k 处，臂脊所在的相位。K0 处为 0，正好接在棒端上。
    function armPhase(k) { return (Math.log(k) - Math.log(K0)) / PITCH; }

    // 点数按面积缩放：小屏上还铺同样多，会挤成一团亮斑。
    // 基准取 240000（≈490²）：盘面放大后如果还按原来的密度铺，点会涨到九千，
    // 每帧重建那么多矩形直接把帧率拖到三十几。面积大了本来就该稀一点。
    var scale = Math.max(0.16, (R * R) / 205000);
    var pts = [];

    // 1. 核球。球体在投影里就是圆的，所以它不吃盘面的压扁；密度往中心堆，
    //    中心几乎连成一片——那才是银河该有的样子。
    var nb = Math.round(880 * scale);
    for (var i = 0; i < nb; i++) {
      pts.push({
        k: Math.pow(rnd(), 0.72) * 0.30,
        a0: rnd() * TWO,
        om: omega(0.3) * 0.75,       // 核球当刚体，慢慢整体转
        sy: 0.92, r: 0.85 + rnd() * 1.1, col: 1,
        a: 0.34 + rnd() * 0.58,
        tw: 1.2 + rnd() * 2.4, ph: rnd() * TWO
      });
    }

    // 2. 棒。核球被拉长成一根横杠，两条主臂从它的两端甩出去。锥形：越靠端越细。
    var nbar = Math.round(920 * scale);
    for (var bi = 0; bi < nbar; bi++) {
      var u = rnd() * 2 - 1;                     // 沿棒的位置 -1..1
      var ut = Math.abs(u);
      // 相位上的横向偏移换算成物理宽度会随 k 放大，所以系数往里收
      var th = (rnd() * 2 - 1) * 0.075 * (1 - ut * 0.72);
      pts.push({
        k: 0.04 + ut * K0,
        a0: (u < 0 ? Math.PI : 0) + th,
        om: PAT, sy: S, z: gauss() * 0.012,
        r: 0.8 + rnd() * 1.0, col: 1,
        a: (0.30 + rnd() * 0.38) * (1 - ut * 0.35),
        tw: 1.4 + rnd() * 2.6, ph: rnd() * TWO
      });
    }

    // 3. 四条臂：两条主臂正对，两条次臂错开。次臂更淡更宽，只负责让轮廓
    //    不那么规整——真银河从来不是两条干净的旋臂。
    var arms = [
      { at: 0, n: 860, w: 1.0, a: 1.0 },
      { at: Math.PI, n: 860, w: 1.0, a: 1.0 },
      { at: Math.PI * 0.58, n: 380, w: 1.4, a: 0.58 },
      { at: Math.PI * 1.58, n: 380, w: 1.4, a: 0.58 }
    ];
    for (var ai = 0; ai < arms.length; ai++) {
      var ar = arms[ai];
      var n = Math.round(ar.n * scale);
      for (var j = 0; j < n; j++) {
        // 外端更稀：同样多的点数铺在更长的弧上，才自然稀疏
        var k2 = K0 * 0.94 + Math.pow(rnd(), 0.85) * 0.70;
        // 臂宽随半径张开：内端紧、外端散，是旋臂本来就有的样子。
        // 之前给得太窄，整条臂只剩一根「画出来的线」，没有碎屑带的质感。
        var wid = (0.055 + k2 * 0.155) * ar.w;
        var off = gauss() * wid;
        // 暗尘带：紧贴臂的内侧留一条空带。真银河那几道黑缝就是这么来的——
        // 靠「这里没有星」，不是靠画一条深色的线
        if (off > -wid * 1.15 && off < -wid * 0.3 && rnd() < 0.82) continue;
        pts.push({
          k: k2,
          a0: armPhase(k2) + ar.at + off,
          om: PAT,                     // 跟图案刚体转，臂形才不会被剪散
          sy: S, z: gauss() * 0.026,
          r: 0.75 + rnd() * 0.95, col: 0,
          a: (0.20 + rnd() * 0.38) * ar.a * (1.26 - k2 * 0.5),
          tw: 1.6 + rnd() * 3, ph: rnd() * TWO
        });
      }
    }

    // 3.5 臂上的亮星团。真旋臂最扎眼的不是均匀的碎屑，是一串一串的亮结
    //     （恒星形成区）。只在主臂上放，次臂保持稀薄。
    for (var g2 = 0; g2 < 7; g2++) {
      var kg = K0 + 0.08 + rnd() * 0.5;
      var ag = armPhase(kg) + (g2 % 2 ? Math.PI : 0) + gauss() * 0.05;
      var cn = 12 + Math.round(rnd() * 12);
      for (var c2 = 0; c2 < cn; c2++) {
        var kc = kg + gauss() * 0.022;
        pts.push({
          k: kc, a0: ag + gauss() * 0.022, om: PAT, sy: S, z: gauss() * 0.01,
          r: 0.8 + rnd() * 0.8, col: 2,
          a: 0.34 + rnd() * 0.36,
          tw: 1.5 + rnd() * 3, ph: rnd() * TWO
        });
      }
    }

    // 4. 盘面散星。它们不走臂，各自按 ω(k) 绕行；穿过臂时被提亮。
    //    这一层才是「它在转」最直接的证据——只靠臂旋转，看着像一张图在转。
    var nd = Math.round(1500 * scale);
    for (var d = 0; d < nd; d++) {
      // 半径按 e^-k 分布（指数盘），用 -ln 采样比 pow 更接近真实
      var k3 = 0.13 + Math.min(1.0, -Math.log(1 - rnd() * 0.982) * 0.34);
      pts.push({
        k: k3, a0: rnd() * TWO, om: omega(k3), sy: S,
        z: gauss() * 0.022,
        r: 0.55 + rnd() * 0.65, col: 0,
        a: 0.055 + rnd() * 0.16,
        tw: 2 + rnd() * 4, ph: rnd() * TWO,
        ap: armPhase(k3)               // 臂脊相位，运行时用来判「是不是正穿过臂」
      });
    }

    // 5. 外围晕星：盘外面还散着一层，慢、淡，让盘子不至于留一个硬边
    var nh = Math.round(320 * scale);
    for (var h = 0; h < nh; h++) {
      var k4 = 1.0 + rnd() * 0.6;
      pts.push({
        k: k4, a0: rnd() * TWO, om: omega(k4), sy: S,
        z: gauss() * 0.03,
        r: 0.55 + rnd() * 0.6, col: 0,
        a: 0.03 + rnd() * 0.10,
        tw: 2 + rnd() * 4, ph: rnd() * TWO
      });
    }

    // 6. 十几颗亮星。少了它们，整片就只是一层均匀的沙，读不出「星」
    for (var b = 0; b < 14; b++) {
      var k5 = 0.22 + rnd() * 0.86;
      pts.push({
        k: k5,
        a0: armPhase(k5) + (rnd() < 0.5 ? 0 : Math.PI) + gauss() * 0.13,
        om: PAT, sy: S, r: 1.7 + rnd() * 1.5, col: 2,
        a: 0.55 + rnd() * 0.45, big: true,
        tw: 0.6 + rnd() * 1.2, ph: rnd() * TWO
      });
    }

    // 深色：臂偏冷白，核球偏暖（老星），亮星近乎纯白。
    // 浅色反过来压暗，核球用暖褐——在白底上点成暖灰才像核球，点成墨蓝只是一团雾。
    GAL_RAMP = [
      makeRamp(dark ? '188, 220, 255' : '22, 38, 66'),
      // 浅色不跟深色反着来：白底上暖褐色只会读成「一片土黄的脏点」，
      // 换成偏灰的墨蓝，靠密度和深浅分层次，跟整体那套单色更一致
      makeRamp(dark ? '255, 236, 202' : '46, 58, 82'),
      makeRamp(dark ? '246, 252, 255' : '8, 14, 28')
    ];

    galaxy = {
      // cx 是当前值、tx 是目标值：入场居中，卡片出来以后向左让位。
      // 直接跳过去会看到核球「瞬移」，所以每帧往 tx 靠一点。
      cx: cxFor(finished), tx: cxFor(finished), cy: ch / 2, R: R, S: S, tilt: tilt,
      co: Math.cos(tilt), si: Math.sin(tilt),
      pat: PAT, pts: pts, dark: dark
    };
  }

  // 核球横向位置：入场阶段居中（ENTER 压在上面，星系的视线落点就是按钮），
  // 登录页阶段左偏 0.36——右边那张卡片要有地方放，核球留在正中会被卡片压住。
  function cxFor(leaving) {
    return cw * (leaving ? 0.36 : 0.5);
  }

  // 每帧一次。全程只读 galaxy 里那些常量，不做任何分配——
  // 五千个点每帧都在画，一丁点对象创建都会累积成 GC 卡顿。
  //
  // 为什么按亮度分桶再画：逐点「设 fillStyle + fillRect」是五千次 canvas API
  // 调用，Retina 上光这一层就把 60fps 吃掉了（实测掉到 44）。同一亮度的方块
  // 叠成一条路径、一次 fill，调用次数从五千降到三十几，像素还是一样的。
  var GAL_BUCKETS = 16;
  var galBuf = null;
  var galHot = null;

  function drawGalaxy(ctx, t) {
    var g = galaxy;
    if (!g) return;
    var r0 = GAL_RAMP[0], r1 = GAL_RAMP[1], r2 = GAL_RAMP[2];
    var ink = g.dark ? '188, 220, 255' : '22, 38, 66';
    var warm = g.dark ? '255, 236, 202' : '46, 58, 82';

    // 1. 盘面一层极淡的光。点铺得再密，少了这层底光也还是一堆散点，
    //    读不出「一片发亮的盘」。压扁成椭圆后再画，才跟盘的倾角一致。
    ctx.save();
    ctx.translate(g.cx, g.cy);
    ctx.rotate(g.tilt);
    ctx.scale(1, g.S);

    var disc = ctx.createRadialGradient(0, 0, 0, 0, 0, g.R * 1.0);
    disc.addColorStop(0, 'rgba(' + ink + ',' + (g.dark ? 0.075 : 0.038) + ')');
    disc.addColorStop(0.42, 'rgba(' + ink + ',' + (g.dark ? 0.042 : 0.022) + ')');
    disc.addColorStop(1, 'rgba(' + ink + ',0)');
    ctx.fillStyle = disc;
    ctx.beginPath();
    ctx.arc(0, 0, g.R, 0, 6.2832);
    ctx.fill();

    // 2. 核球的光。整幅画唯一「糊」的地方，也是视线落点；
    //    ENTER 压在上面，中心别调太白，不然按钮的字淹进去。
    var core = ctx.createRadialGradient(0, 0, 0, 0, 0, g.R * 0.34);
    core.addColorStop(0, 'rgba(' + warm + ',' + (g.dark ? 0.19 : 0.11) + ')');
    core.addColorStop(0.45, 'rgba(' + warm + ',' + (g.dark ? 0.10 : 0.06) + ')');
    core.addColorStop(1, 'rgba(' + warm + ',0)');
    ctx.fillStyle = core;
    ctx.beginPath();
    ctx.arc(0, 0, g.R * 0.34, 0, 6.2832);
    ctx.fill();
    ctx.restore();

    // 3. 点。先按「冷暖 × 亮度」归到桶里。
    if (!galBuf) {
      galBuf = [];
      for (var q = 0; q < GAL_BUCKETS * 2; q++) galBuf.push([]);
      galHot = [];
    }
    for (q = 0; q < galBuf.length; q++) galBuf[q].length = 0;
    galHot.length = 0;

    var pts = g.pts;
    var spin = t * g.pat;
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      var a = p.a0 + t * p.om;
      var rr = p.k * g.R;
      var ex = Math.cos(a) * rr;
      // z 是盘面法线方向的偏移（薄盘的厚度），不随公转变，只跟着整体倾角转
      var ey = Math.sin(a) * rr * p.sy + (p.z || 0) * g.R;
      var x = g.cx + ex * g.co - ey * g.si;
      var y = g.cy + ex * g.si + ey * g.co;

      // 轻微闪烁：五千个亮度恒定的点，看着像印上去的
      var al = p.a * (0.78 + 0.22 * Math.sin(t * p.tw + p.ph));
      // 白底吃掉对比：同一串 alpha 在浅色下只有深色的一半观感，得补回来
      if (!g.dark) al *= 1.62;
      // 盘面散星穿过臂时提亮：密度波在肉眼里的样子，就是「星流进亮带又流出去」
      if (p.ap !== undefined) {
        var dd = Math.cos(2 * (a - p.ap - spin));
        if (dd > 0) al *= 0.55 + 0.95 * dd * dd;
      }
      if (!(al > 0.012)) continue;
      if (al > 0.999) al = 0.999;

      var bi = (al * GAL_BUCKETS) | 0;
      var arr = galBuf[(p.col === 1 ? GAL_BUCKETS : 0) + bi];
      arr.push(x, y, p.r * 1.7);

      if (p.big) galHot.push(x, y, al);
    }

    for (var b = 0; b < galBuf.length; b++) {
      var seg = galBuf[b];
      if (!seg.length) continue;
      var warmSide = b >= GAL_BUCKETS;
      var level = Math.round(((b % GAL_BUCKETS) + 0.5) / GAL_BUCKETS * 60);
      ctx.fillStyle = (warmSide ? r1 : r0)[level];
      ctx.beginPath();
      for (var k = 0; k < seg.length; k += 3) {
        ctx.rect(seg[k] - seg[k + 2] * 0.5, seg[k + 1] - seg[k + 2] * 0.5, seg[k + 2], seg[k + 2]);
      }
      ctx.fill();
    }

    // 4. 亮星的十字芒。只有十几颗，单独画不影响上面的批处理。
    for (var h = 0; h < galHot.length; h += 3) {
      var hx = galHot[h], hy = galHot[h + 1];
      var len = 4 + galHot[h + 2] * 5;
      ctx.fillStyle = r2[Math.round(galHot[h + 2] * 30)];
      ctx.fillRect(hx - len, hy - 0.5, len * 2, 1);
      ctx.fillRect(hx - 0.5, hy - len, 1, len * 2);
    }
  }

  /* ---------- 上层：数据链流星 ---------- */

  function randChar() {
    return CHARS[(Math.random() * CHARS.length) | 0];
  }

  function resetMeteor(m, initial) {
    var a = METEOR_ANGLE + (Math.random() - 0.5) * 0.42;
    m.dx = Math.cos(a);
    m.dy = Math.sin(a);
    m.len = METEOR_LEN_MIN + ((Math.random() * (METEOR_LEN_MAX - METEOR_LEN_MIN + 1)) | 0);
    m.v = METEOR_SPEED_MIN + Math.random() * (METEOR_SPEED_MAX - METEOR_SPEED_MIN);
    m.trail = [];
    for (var i = 0; i < m.len; i++) m.trail.push(randChar());
    m.tick = 0;

    if (initial) {
      // 开场就散在屏里，否则第一秒是空的
      m.x = Math.random() * cw;
      m.y = Math.random() * ch;
      m.wait = 0;
      return;
    }

    // 先在「上边缘或左边缘」取一个入口点，再沿反方向退到屏外。
    // 反过来做（先随机起点再按方向飞）会生成一批永远飞不进画面的链。
    var ex, ey;
    if (Math.random() < 0.72) {
      ex = -80 + Math.random() * (cw + 160);
      ey = 6;
    } else {
      ex = 6;
      ey = Math.random() * ch * 0.85;
    }
    var back = m.len * METEOR_STEP + 30 + Math.random() * 240;
    m.x = ex - m.dx * back;
    m.y = ey - m.dy * back;
    // 出屏后静默一会儿再重来：雨才有疏密，否则是节拍器
    m.wait = 0.3 + Math.random() * 2.4;
  }

  function seedMeteors() {
    meteors = [];
    for (var i = 0; i < METEOR_COUNT; i++) {
      var m = {};
      resetMeteor(m, true);
      meteors.push(m);
    }
  }

  // 链头那点辉光用一张预渲染的光斑贴上去，不用 shadowBlur。
  // shadowBlur 是 canvas 上最贵的一档：十几条流星每帧各来一次，1440×900 上
  // 直接从 54fps 掉到 32fps。这张 sprite 只在换肤时重建一次。
  var glow = null;

  function buildGlow() {
    var dark = isDark();
    var n = 48;
    var cv = document.createElement('canvas');
    cv.width = n;
    cv.height = n;
    var g = cv.getContext('2d');
    var rg = g.createRadialGradient(n / 2, n / 2, 0, n / 2, n / 2, n / 2);
    rg.addColorStop(0, dark ? 'rgba(190, 228, 255, 0.5)' : 'rgba(24, 44, 76, 0.3)');
    rg.addColorStop(0.42, dark ? 'rgba(150, 205, 255, 0.16)' : 'rgba(24, 44, 76, 0.08)');
    rg.addColorStop(1, 'rgba(0, 0, 0, 0)');
    g.fillStyle = rg;
    g.fillRect(0, 0, n, n);
    glow = cv;
  }

  function drawMeteor(ctx, m, dark) {
    // 先铺光斑再写字：字压在光心上才亮得自然，反过来字会被光糊掉一圈
    if (glow) ctx.drawImage(glow, Math.round(m.x) - 12, Math.round(m.y) - 12, 24, 24);
    ctx.fillText(m.trail[0], Math.round(m.x), Math.round(m.y));

    for (var j = 1; j < m.len; j++) {
      var px = m.x - m.dx * j * METEOR_STEP;
      var py = m.y - m.dy * j * METEOR_STEP;
      if (py < -20 || py > ch + 20 || px < -20 || px > cw + 20) continue;
      // 左上角品牌那一块留空：字符从字中间穿过去，看着像没对齐的 bug
      if (MARK_SAFE && px > MARK_SAFE.x0 && px < MARK_SAFE.x1 && py > MARK_SAFE.y0 && py < MARK_SAFE.y1) continue;
      var a = Math.pow(0.87, j) * (dark ? 0.86 : 0.92);
      if (a < 0.05) break;
      ctx.globalAlpha = a;
      ctx.fillText(m.trail[j], Math.round(px), Math.round(py));
    }
    ctx.globalAlpha = 1;
  }

  function frame(ts) {
    if (stopped) return;
    var dt = lastTs ? Math.min(64, ts - lastTs) : 16;
    lastTs = ts;
    var s = dt / 1000;

    var dark = isDark();
    var ctx = canvas.getContext('2d');
    // 流星位置是全屏随机的，不能像竖排雨那样只清自己那一列，只能整屏清。
    // 代价很低——清一张全屏画布比画十几个字符便宜。
    // 银河：自己一层，按 33ms（30fps）节拍重画。
    // 转一圈快五十秒，30fps 和 60fps 肉眼分不出；而它一层就吃掉了大部分
    // 绘制预算（尺寸大了以后是八九千个点），分开画等于把成本直接减半。
    var quiet = !!(mqQuiet && mqQuiet.matches);

    // 核球向左让位：每帧靠目标 8%，一秒内走完九成，看起来像整片星系慢慢挪开
    var g = galaxy;
    if (g && Math.abs(g.tx - g.cx) > 0.4) {
      g.cx += (g.tx - g.cx) * Math.min(1, s * 5);
      galDrawn = false;
    }

    if (galCtx && (!galDrawn || (!quiet && ts - galLast >= 33))) {
      galLast = ts;
      galDrawn = true;
      galCtx.clearRect(0, 0, cw, ch);
      // 开了「减少动态效果」就固定在零时刻，画面完全不转
      drawGalaxy(galCtx, quiet ? 0 : ts / 1000);
    }

    // 流星只在入场阶段画。登录页阶段这一层留着不动（清一次就够），
    // 省下的就是每帧一次全屏 clear + 十几条字符。
    if (finished) {
      raf = window.requestAnimationFrame(frame);
      return;
    }

    // 流星层每帧整屏清：位置全屏随机，没法只清自己那一列
    ctx.clearRect(0, 0, cw, ch);
    ctx.font = FONT;
    ctx.fillStyle = dark ? 'rgb(236, 248, 255)' : 'rgb(9, 14, 26)';

    for (var i = 0; i < meteors.length; i++) {
      var m = meteors[i];
      if (m.wait > 0) {
        m.wait -= s;
        continue;
      }
      m.x += m.dx * m.v * s;
      m.y += m.dy * m.v * s;

      // 偶尔换掉尾部几个字：整条链一个字都不变，看着就是一张贴图在平移
      m.tick += s;
      if (m.tick > 0.06) {
        m.tick = 0;
        m.trail[(Math.random() * m.trail.length) | 0] = randChar();
      }

      // 等整条链都出了画面再重生，「头一出去就消失」会看到尾巴被凭空砍断
      var tail = m.len * METEOR_STEP;
      if (m.x - tail * m.dx > cw + 80 || m.y - tail * m.dy > ch + 80) {
        resetMeteor(m, false);
        continue;
      }
      drawMeteor(ctx, m, dark);
    }

    raf = window.requestAnimationFrame(frame);
  }

  function measureMark() {
    var r = mark.getBoundingClientRect();
    MARK_SAFE = r.width
      ? { x0: r.left - 10, y0: r.top - 8, x1: r.right + 10, y1: r.bottom + 8 }
      : null;
  }

  function prepare() {
    cw = window.innerWidth;
    ch = window.innerHeight;
    fit(canvas);
    galCtx = fit(galCv);
    drawField();
    buildGalaxy();
    galDrawn = false;
    seedMeteors();
  }

  function startRain() {
    prepare();
    measureMark();
    lastTs = 0;
    raf = window.requestAnimationFrame(frame);
    window.addEventListener('resize', onResize);
  }

  // 底层一次重绘要铺近万个点（1440×900@1x 约 15ms，Retina 上翻一倍多），
  // 而拖窗口时 resize 每帧都在来——不节流，整个窗口会卡成幻灯片。
  // 画布是 width/height:100% 拉伸的，中间那 120ms 的模糊看不出来。
  var resizeTimer = 0;

  function onResize() {
    if (stopped) return;
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(function () {
      if (stopped) return;
      prepare();
      measureMark();
    }, 120);
  }

  function stopRain() {
    window.removeEventListener('resize', onResize);
    window.clearTimeout(resizeTimer);
    if (raf) window.cancelAnimationFrame(raf);
    raf = 0;
  }

  /* ---------- 收尾 ---------- */

  function reveal(fast) {
    if (finished) return;
    finished = true;

    // 流星层从这里起不再重画，所以必须自己清一次，否则最后一批字符会钉在屏幕上
    var rc = canvas.getContext('2d');
    if (rc) rc.clearRect(0, 0, cw, ch);

    // 星系向左让位，右边那张卡片才放得下
    if (galaxy) galaxy.tx = cxFor(true);

    // 卡片由「刚才 logo 落下的那一点」展开：落点就是卡片里品牌 logo 的中心。
    // 用 offset 累加而不是 getBoundingClientRect——卡片此刻还是 scale(.06)，
    // 矩形是缩过的，拿来当原点会让展开的起点落在卡片外面。
    var card = q('.login-container');
    var slot = q('.show-logo');
    if (card && slot) {
      var o = offsetIn(slot, card);
      card.style.setProperty('--zap-x', (o.x + slot.offsetWidth / 2) + 'px');
      card.style.setProperty('--zap-y', (o.y + slot.offsetHeight / 2) + 'px');
    }

    var out = intro.animate(
      [{ opacity: 1 }, { opacity: 0 }],
      { duration: fast ? 200 : 420, easing: 'ease-out', fill: 'forwards' }
    );
    out.onfinish = function () {
      intro.remove();
    };
    // 动画被打断（切标签页、浏览器放弃动画）也要保证能走到 remove
    window.setTimeout(function () {
      if (intro.parentNode) intro.remove();
    }, fast ? 260 : 520);

    // 登录页浮上来：先摘掉压着它的类，让 .login-container 自己的过渡接手
    body.classList.remove('intro-running');
  }

  // 元素在某个祖先里的偏移（不受 transform 影响，卡片缩到多小都算得准）
  function offsetIn(el, root) {
    var x = 0, y = 0, n = el;
    while (n && n !== root) {
      x += n.offsetLeft;
      y += n.offsetTop;
      n = n.offsetParent;
    }
    return { x: x, y: y };
  }

  // 卡片「展开后」的矩形。卡片此刻被 scale(.06) 缩着，getBoundingClientRect
  // 给的是缩过的小方块；offset* 是布局值，不含 transform，缩放多少都不动。
  // 卡片挂在 body 的 flex 里（body 是 offsetParent），所以一层就够。
  function cardRect() {
    var card = q('.login-container');
    if (!card) return null;
    return {
      left: card.offsetLeft,
      top: card.offsetTop,
      width: card.offsetWidth,
      height: card.offsetHeight
    };
  }

  function skip() {
    reveal(true);
  }

  /* ---------- 主序列 ---------- */

  function play() {
    if (started || finished) return;
    started = true;

    // 左上角那个小标志退场：接下来画面中间要出大号的了，两个同形标志同时在场会抢
    mark.classList.add('is-gone');

    // 1. ENTER 变成 logo 那个方块。不是「缩成一条线再消失」——线到方块中间有一段
    //    什么都没有的空档，那 200ms 就是看着卡的地方。
    //    这里让按钮自己长成 96×96、圆角 24px（正好是 logo 方框的几何），
    //    同时字色淡掉、底色淡掉，最后跟 logo 方框对位交叉淡入，形状没变过。
    var panel = getComputedStyle(btnEnter).backgroundColor;
    var ink = getComputedStyle(btnEnter).color;
    var clearPanel = panel.replace(/[\d.]+\)$/, '0)');
    // 缩到哪个位置不能算「居中」：品牌区是「方框 + 右边一行字」整体居中，
    // 方框本身偏在左边。按实际矩形取偏移，改字号/改文案都不用重算常数。
    var br = btnEnter.getBoundingClientRect();
    var lr = logo.getBoundingClientRect();
    var dx = Math.round(((lr.left + lr.width / 2) - (br.left + br.width / 2)) * 100) / 100;
    var dy = Math.round(((lr.top + lr.height / 2) - (br.top + br.height / 2)) * 100) / 100;
    var at = 'translate(' + dx + 'px,' + dy + 'px) scale(0.407, 1.655)';
    btnEnter.style.animation = 'none'; // 呼吸光晕会把方块边缘撑出一圈，先停掉
    // 每个属性都要在首尾两端都写全：WAAPI 对「只在中间关键帧出现」的属性，
    // 会把 0%/100% 补成元素原本的样式值——字色降到透明之后又自己涨回去，就是踩了这个
    btnEnter.animate(
      [
        { transform: 'translate(0,0) scale(1, 1)', borderRadius: '4px', color: ink, backgroundColor: panel, opacity: 1, offset: 0 },
        { color: 'rgba(0, 0, 0, 0)', backgroundColor: clearPanel, offset: 0.3 },
        { transform: at, borderRadius: '24px', backgroundColor: clearPanel, opacity: 1, offset: 0.86 },
        {
          transform: at,
          borderRadius: '24px',
          color: 'rgba(0, 0, 0, 0)',
          backgroundColor: clearPanel,
          opacity: 0,
          offset: 1
        }
      ],
      { duration: 460, easing: 'cubic-bezier(.32,0,.16,1)', fill: 'forwards' }
    );

    // 2. 方框在按钮收成方块的同一刻接手（延迟 0.36s，见 .intro-brand 的 transition），
    //    环再晚半拍转出来
    brand.classList.add('is-show');

    // 3. 文字从左往右擦出来，起点比环完成稍早一点，看起来是连着发生的
    window.setTimeout(function () {
      brand.classList.add('is-named');
    }, 740);

    // 4. 抛向登录卡片
    window.setTimeout(fly, 1700);
  }

  function fly() {
    if (finished) return;

    var target = q('.show-logo');
    var card = q('.login-container');
    var cr = cardRect();
    if (!target || !cr) {
      reveal(true);
      return;
    }

    brand.classList.add('is-flying');
    var from = logo.getBoundingClientRect();
    if (!from.width || !target.offsetWidth) {
      reveal(true);
      return;
    }

    var x0 = from.left + from.width / 2;
    var y0 = from.top + from.height / 2;
    // 落点用「卡片展开后」的位置算：卡片现在缩到 6%，rect 量出来的落点会
    // 落在卡片中心附近，logo 就飞到一个空地方去了
    var o = offsetIn(target, card);
    var x1 = cr.left + o.x + target.offsetWidth / 2;
    var y1 = cr.top + o.y + target.offsetHeight / 2;

    // 控制点抬到起点上方：二次贝塞尔的 x 是线性的、y 是二次的，
    // 所以轨迹就是一条抛物线，看起来像被抛出去而不是滑过去
    var cx = (x0 + x1) / 2;
    var cy = Math.min(y0, y1) - Math.max(90, Math.abs(y1 - y0) * 0.35);

    var s0 = 1;
    var s1 = target.offsetWidth / from.width;
    var dur = 780;
    var t0 = 0;

    logo.style.transformOrigin = '50% 50%';

    function step(ts) {
      if (finished) return;
      if (!t0) t0 = ts;
      var p = Math.min(1, (ts - t0) / dur);

      var mt = 1 - p;
      var x = mt * mt * x0 + 2 * mt * p * cx + p * p * x1;
      var y = mt * mt * y0 + 2 * mt * p * cy + p * p * y1;
      var s = s0 + (s1 - s0) * p;

      // 位移是相对 logo 自身原位的，所以要用「绝对坐标差」而不是绝对坐标
      //
      // 角度：飞行段全程保持一个固定的小倾角（-18°，像被抛出去的那一下），
      // 到最后 18% 才摆正。之前是中途转到 90° 再转回来，整个飞行都在拧，
      // 看着像在半空中翻跟头；而且 90° 时方框是菱形，跟背后的星系线条打起来更显乱。
      var rot = p < 0.82 ? -18 : -18 * (1 - (p - 0.82) / 0.18);
      logo.style.transform =
        'translate(' + (x - x0) + 'px,' + (y - y0) + 'px) scale(' + s + ') rotate(' + rot + 'deg)';

      if (p < 1) {
        window.requestAnimationFrame(step);
      } else {
        reveal(false);
      }
    }

    window.requestAnimationFrame(step);
  }

  /* ---------- 绑定 ---------- */

  function onKey(e) {
    if (finished) return;
    // 焦点在按钮上时交给按钮自己的 click：跳过键按下回车不能被这里抢先
    // 变成「开始动画」，否则按跳过反而会播一遍
    if (e.target && e.target.tagName === 'BUTTON') return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      play();
    } else if (e.key === 'Escape') {
      skip();
    }
  }

  btnEnter.addEventListener('click', play);
  btnSkip.addEventListener('click', function (e) {
    e.stopPropagation();
    skip();
  });
  window.addEventListener('keydown', onKey);

  /* ---------- 启动 ---------- */

  paint();

  // 系统开了「减少动态效果」：这段动画纯装饰，不值得违背设置
  // 系统开了「减少动态效果」：这段动画纯装饰，不值得违背设置。
  // 但星系不能省——它是登录页的背景，跳过就等于把页面留成一片黑。
  // startRain 进来只画一帧静止的盘，然后立刻收尾。
  if (mqQuiet && mqQuiet.matches) {
    startRain();
    reveal(true);
    return;
  }

  // 页面要走时彻底停掉循环：常驻银河是每帧 30fps 的活，不能跟着
  // 往返缓存（bfcache）一起躺在后台耗电
  window.addEventListener('pagehide', function () {
    stopped = true;
    stopRain();
  });

  // 字体没到就画 ENTER 会先闪一下回退字形，等 5.6KB 的 woff2 再开场
  var boot = function () {
    startRain();
    intro.classList.add('is-live');
    // ?intro=auto 只给自动化截图用，正常访问不会自动播
    if (/[?&]intro=auto\b/.test(window.location.search)) {
      window.setTimeout(play, 900);
    }
  };
  if (document.fonts && document.fonts.load) {
    document.fonts.load('26px DSEG14').then(boot, boot);
  } else {
    boot();
  }
})();
