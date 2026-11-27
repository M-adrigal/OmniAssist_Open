/* 17-tts.js
 * 消息朗读：浏览器原生 speechSynthesis，纯前端、零后端、零密钥。
 *
 * 设计约束（改动前先读）：
 * 1. 朗读文本取「原始 markdown」而不是渲染后的 .answer-area —— 后者会把代码块、链接地址、
 *    表格符号、文件名 chip 一起念出来。原文在消息落 DOM 时用 ttsRememberText 存进 WeakMap。
 * 2. speechSynthesis 是浏览器全局单例：同一时刻只能有一段在念。切会话/发新消息/重新生成/
 *    流式开始都必须调 ttsStop，否则上一条会话会继续念。
 * 3. 按钮状态不能写死在 innerHTML 里：消息全量重渲染会把 class 冲掉。状态存在模块级变量，
 *    syncMsgActions() 之后调 ttsSyncButtons() 补回。
 * 4. 中文音色可能异步加载（getVoices 首次返回空），监听 voiceschanged 刷新；点朗读时若仍无
 *    中文音色，给一次明确提示，不静默失败。
 */
const _ttsTextByEl = new WeakMap();
const _ttsVoiceStoreKey = 'omni_tts_voice';  // 用户挑的音色，只存在本机浏览器
let _ttsActive = null;          // { msgEl, btn, utterance, sessionId }
let _ttsVoices = [];
let _ttsWarnedNoVoice = false;
let _ttsHeartbeat = null;

// ===== 原文提纯：从 markdown 原文里去掉「不能念」的东西 =====
function ttsPlainText(raw) {
  if (!raw) return '';
  let s = String(raw);

  // 参考来源：【标题】(URL) / [标题](URL) → 只留标题，URL 不念
  s = s.replace(/【([^】]+)】\s*\((?:https?:)?\/\/[^\s)]+\)/g, '$1');
  s = s.replace(/\[([^\]]+)\]\((?:https?:)?\/\/[^\s)]+\)/g, '$1');

  // 围栏代码块整段丢弃（代码念出来没有意义，且会把标点逐字读）
  s = s.replace(/```[\s\S]*?```/g, ' ');
  // 行内代码保留内容，去掉反引号
  s = s.replace(/`([^`]+)`/g, '$1');

  // markdown 标记：标题 # / 列表 - * / 引用 > / 表格分隔行 / 加粗斜体星号
  s = s.replace(/^#{1,6}\s+/gm, '');
  s = s.replace(/^\s*[-*+]\s+/gm, '');
  s = s.replace(/^\s*>\s?/gm, '');
  // 表格分隔行 |---|---| 整行丢掉；普通表格竖线换成逗号停顿
  s = s.replace(/^\s*\|[\s|:-]+\|\s*$/gm, '');
  s = s.replace(/\|/g, '，');
  s = s.replace(/\*\*(.+?)\*\*/g, '$1');
  s = s.replace(/(^|[^*])\*([^*]+)\*/g, '$1$2');

  // 裸 URL（没包在链接语法里的）丢掉
  s = s.replace(/(?:https?:\/\/)[^\s，。；、）)]+/g, '');

  // 来源上标 [1] / [12] 丢掉
  s = s.replace(/\[\d+\]/g, '');

  // 空白收拢：段间保留换行（朗读时按句停顿），行内多空格压成一个
  s = s.split('\n').map(line => line.replace(/[ \t]+/g, ' ').trim()).filter(Boolean).join('\n');
  return s.trim();
}

// ===== 朗读引擎 =====
function ttsRememberText(el, raw) {
  if (el && raw) _ttsTextByEl.set(el, String(raw));
}

function ttsRefreshVoices() {
  if (!window.speechSynthesis) return;
  _ttsVoices = speechSynthesis.getVoices() || [];
}

// 音色标识：voiceURI 是浏览器给的唯一 ID；个别环境没有就用「名字|语言」兜底。
function ttsVoiceKey(v) {
  return (v && v.voiceURI) || ((v && v.name || '') + '|' + (v && v.lang || ''));
}
function ttsSavedVoiceId() {
  try { return localStorage.getItem(_ttsVoiceStoreKey) || ''; } catch (e) { return ''; }
}
function ttsSavedVoice() {
  const id = ttsSavedVoiceId();
  if (!id) return null;
  return _ttsVoices.find(v => ttsVoiceKey(v) === id || v.name === id) || null;
}
function ttsSetVoice(v) {
  if (!v) return;
  try { localStorage.setItem(_ttsVoiceStoreKey, ttsVoiceKey(v)); } catch (e) {}
  // 列表里没有就重取一次，保证下次朗读用的是同一条音色记录
  if (!_ttsVoices.includes(v)) ttsRefreshVoices();
}

// 中文音色打分：原生音质完全取决于系统语音包，选错了就是机械音。
// macOS 上第一个 zh 音色往往是老的 Tingting（合成味重），而新一代音色
// （Enhanced / Premium / Neural / Siri / Eddy / Flo …）自然得多。按名字挑。
function ttsVoiceScore(v) {
  const n = (v.name || '').toLowerCase();
  const lang = (v.lang || '').toLowerCase().replace('_', '-');
  let s = 0;
  // 普通话优先于粤语/台湾腔（用户是大陆简体语境）
  if (lang === 'zh-cn' || lang === 'zh-hans' || n.includes('chinese (simplified)')) s += 40;
  else if (lang.startsWith('zh')) s += 20;
  // 用户指定「月（高品质）」，其它音色都觉得怪。给压倒性分数。
  // 实测 Chrome 暴露的名字是纯中文「月」（zh-CN、默认音色），不是 Yue (Premium)
  // —— 2026-11-27 用 CDP 读真实 getVoices() 确认：月|zh-CN|local|default。
  // 名字里带「月」的都要命中，但排除「月度」这类误匹配（音色名里不会出现，仍收紧）。
  if (/^月($|\s|\()|^yue\b|yue\s*\(premium\)|月（高品质）/.test(n)) s += 200;
  // 新一代自然音色：各家命名里带这些词的优先
  else if (/enhanced|premium|neural|natural|siri|generative|eddy|flo|sandy|shelley|reed|rocko|grandma|grandpa|xiaoxiao|xiaoyi|yunyang|yunxi/.test(n)) s += 60;
  // 老一代合成音：Tingting / Meijia / Sinji 等，降到末位
  if (/tingting|ting-ting|meijia|sinji|sin-ji|huihui|yaoyao|kangkang/.test(n)) s -= 50;
  // 本地语音包比需要联网的更稳；同分时优先本地
  if (v.localService) s += 5;
  return s;
}

function ttsChineseVoice() {
  // 用户在「朗读设置」里挑过的音色优先；没挑过才走下面的推荐打分。
  const saved = ttsSavedVoice();
  if (saved) return saved;
  let best = null, bestScore = -Infinity;
  for (const v of _ttsVoices) {
    if (!/^zh(-|_|$)/i.test(v.lang || '')) continue;
    const score = ttsVoiceScore(v);
    if (score > bestScore) { best = v; bestScore = score; }
  }
  return best;
}

function ttsStop() {
  if (!_ttsActive) return;
  const { msgEl, btn } = _ttsActive;
  _ttsActive = null;
  if (window.speechSynthesis) speechSynthesis.cancel();
  if (msgEl) msgEl.classList.remove('tts-speaking');
  if (btn) {
    btn.classList.remove('tts-playing');
    btn.title = '朗读';
    btn.setAttribute('aria-label', '朗读');
  }
  if (_ttsHeartbeat) { clearInterval(_ttsHeartbeat); _ttsHeartbeat = null; }
}

// 消息全量重渲染后补回按钮状态（与 syncMsgActions 配套）
function ttsSyncButtons(root) {
  if (!_ttsActive) return;
  const scope = root || document;
  scope.querySelectorAll && scope.querySelectorAll('.msg-act[data-tts]').forEach(btn => {
    const msgEl = btn.closest('.message');
    const on = msgEl === _ttsActive.msgEl;
    btn.classList.toggle('tts-playing', on);
    btn.title = on ? '停止朗读' : '朗读';
    btn.setAttribute('aria-label', btn.title);
    if (msgEl) msgEl.classList.toggle('tts-speaking', on);
  });
}

function ttsStart(btn) {
  const msgEl = btn && btn.closest('.message');
  if (!msgEl) return;
  if (_ttsActive && _ttsActive.btn === btn) { ttsStop(); return; }
  if (!window.speechSynthesis || !window.SpeechSynthesisUtterance) {
    showToast('当前浏览器不支持朗读', 'warning');
    return;
  }

  ttsStop();
  ttsRefreshVoices();
  const voice = ttsChineseVoice();
  if (!voice && !_ttsWarnedNoVoice) {
    _ttsWarnedNoVoice = true;
    showToast('当前浏览器没有中文语音包，朗读可能听不清', 'warning');
  }

  const raw = _ttsTextByEl.get(msgEl) || (msgEl.querySelector('.answer-area')?.innerText || '');
  const text = ttsPlainText(raw);
  if (!text) {
    showToast('这条回答没有可朗读的文字', 'info');
    return;
  }

  const u = new SpeechSynthesisUtterance(text);
  if (voice) { u.voice = voice; u.lang = voice.lang; }
  else u.lang = 'zh-CN';
  // 语速略降：0.95 对长句偏赶，机械感更明显。音高保持中性，不做卡通化。
  u.rate = 0.92;
  u.pitch = 1;

  _ttsActive = {
    msgEl, btn, utterance: u,
    sessionId: state.currentSessionId,
  };
  msgEl.classList.add('tts-speaking');
  btn.classList.add('tts-playing');
  btn.title = '停止朗读';
  btn.setAttribute('aria-label', '停止朗读');

  u.onend = () => { if (_ttsActive && _ttsActive.utterance === u) ttsStop(); };
  u.onerror = () => { if (_ttsActive && _ttsActive.utterance === u) ttsStop(); };

  // Chrome 长文本已知 bug：念到 ~15s 会自己暂停。定时 pause+resume 保活。
  _ttsHeartbeat = setInterval(() => {
    if (!_ttsActive || !window.speechSynthesis) return;
    if (speechSynthesis.speaking && !speechSynthesis.paused) {
      speechSynthesis.pause();
      speechSynthesis.resume();
    }
  }, 5000);

  speechSynthesis.speak(u);
}

// 事件委托：后补进来的按钮（流式收尾/历史恢复）也生效
document.addEventListener('click', (e) => {
  const btn = evTarget(e)?.closest('.msg-act[data-tts]');
  if (btn) { ttsStart(btn); return; }
});

if (window.speechSynthesis) {
  speechSynthesis.addEventListener?.('voiceschanged', ttsRefreshVoices);
  ttsRefreshVoices();
}
