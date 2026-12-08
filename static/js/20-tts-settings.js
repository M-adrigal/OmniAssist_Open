/* 20-tts-settings.js
 * 「设置 → 朗读」：读当前浏览器/机器暴露的语音列表，选一个记住，并可试听。
 *
 * 约束：
 * 1. 音色名不能猜 —— 必须从 speechSynthesis.getVoices() 读回来的真实名字展示，
 *    用户选中的按 voiceURI 存 localStorage，覆盖 17-tts.js 的推荐打分。
 * 2. 列表可能异步加载（首次 getVoices 为空）：打开时先渲染一次，voiceschanged
 *    再来一次；打开后仍为空就补一次延时重绘，不能留一个永久的「读取中」。
 * 3. 试听和消息朗读共用浏览器单例：试听前先停消息朗读；一次只播一段。
 * 4. 这一页只动本地浏览器状态，不写后端、不给所有用户加配置。
 */

const TTS_SAMPLE = '你好，这是朗读音色试听。今天天气不错，我们一起看看这段话的效果。';
let _ttsPreviewId = null;

function ttsVoiceLangLabel(v) {
  return (v.lang || '未标注语言') + ' · ' + (v.localService ? '本地语音' : '在线语音');
}

function ttsSettingsRender() {
  const list = $('#tts-voice-list');
  if (!list) return;
  ttsRefreshVoices();
  // 只列中文音色：这台机器的语音包里混着英/日/法等语言，全列出来用户根本找不到中文，
  // 误选了外语念中文会变成一串怪音。zh / zh-CN / zh_TW 都算中文。
  const voices = _ttsVoices.filter(v => /^zh(-|_|$)/i.test(v.lang || ''));
  const current = typeof ttsChineseVoice === 'function' ? ttsChineseVoice() : null;
  const curId = current ? ttsVoiceKey(current) : '';

  const curEl = $('#tts-current');
  if (curEl) {
    curEl.innerHTML = voices.length
      ? '当前音色：<b>' + escapeHtml(current ? current.name : '系统默认') + '</b>'
      : '';
  }
  if (!voices.length) {
    list.innerHTML = '<p class="cfg-empty">正在读取本机语音列表…</p>';
    return;
  }

  // 当前音色置顶，其余中文在前、按语言/名字排；一两百个音色也能直接找到。
  const zh = v => /^zh(-|_|$)/i.test(v.lang || '');
  const isCur = v => ttsVoiceKey(v) === curId;
  voices.sort((a, b) =>
    (isCur(b) ? 1 : 0) - (isCur(a) ? 1 : 0)
    || (zh(b) ? 1 : 0) - (zh(a) ? 1 : 0)
    || String(a.lang || '').localeCompare(String(b.lang || ''))
    || String(a.name || '').localeCompare(String(b.name || ''), 'zh-CN'));

  list.innerHTML = voices.map(v => {
    const id = ttsVoiceKey(v);
    const isCur = id === curId;
    return '<div class="cfg-item tts-voice">'
      + '<div class="cfg-item-main">'
      + '<div class="cfg-item-title">' + escapeHtml(v.name || '(未命名音色)')
      + (isCur ? '<span class="cfg-tag ok">当前</span>' : '') + '</div>'
      + '<div class="cfg-item-sub">' + escapeHtml(ttsVoiceLangLabel(v)) + '</div>'
      + '</div><div class="cfg-item-ops">'
      + '<button type="button" class="cfg-op tts-select" data-key="' + escapeAttr(id) + '"'
      + (isCur ? ' disabled' : '') + '>' + (isCur ? '已选' : '选择') + '</button>'
      + '<button type="button" class="cfg-op tts-preview" data-key="' + escapeAttr(id) + '">试听</button>'
      + '</div></div>';
  }).join('');

  // 重绘会把试听按钮的「停止」态冲掉，补回来
  if (_ttsPreviewId) {
    list.querySelectorAll('.tts-preview').forEach(b => {
      if (b.getAttribute('data-key') === _ttsPreviewId) {
        b.classList.add('tts-previewing');
        b.textContent = '停止';
      }
    });
  }
}

// 朗读内容有两处宿主：独立弹窗、内嵌在设置舞台里。判断「是否露出给用户」
// 不能只看 #modal-tts 的 hidden —— 内嵌后那个弹窗只是空壳，永远是 hidden。
function ttsSettingsVisible() {
  const modal = $('#modal-tts');
  if (modal && !modal.classList.contains('hidden')) return true;
  const hub = $('#modal-settings-hub');
  return !!(hub && !hub.classList.contains('hidden')
    && hub.querySelector('.hub-panel[data-panel="tts"].active'));
}

function ttsSettingsOpen() {
  ttsSettingsRender();
  openModal('modal-tts');
  // 语音包首次加载可能晚于打开动作，补一次重绘
  if (!_ttsVoices.length) {
    setTimeout(() => { if (ttsSettingsVisible()) ttsSettingsRender(); }, 800);
  }
}

function ttsStopPreview() {
  _ttsPreviewId = null;
  if (window.speechSynthesis) speechSynthesis.cancel();
  document.querySelectorAll('.tts-preview').forEach(b => {
    b.classList.remove('tts-previewing');
    b.textContent = '试听';
  });
}

function ttsPreviewVoice(v) {
  const id = ttsVoiceKey(v);
  if (_ttsPreviewId === id) { ttsStopPreview(); return; }
  // 浏览器同一时刻只能念一段：先把正在读的消息停掉，再停上一段试听
  if (typeof ttsStop === 'function') ttsStop();
  ttsStopPreview();
  if (!window.speechSynthesis || !window.SpeechSynthesisUtterance) {
    showToast('当前浏览器不支持朗读', 'warning');
    return;
  }

  _ttsPreviewId = id;
  const u = new SpeechSynthesisUtterance(TTS_SAMPLE);
  if (v) { u.voice = v; u.lang = v.lang; }
  else u.lang = 'zh-CN';
  u.rate = 0.92;
  u.pitch = 1;
  u.onend = u.onerror = () => { if (_ttsPreviewId === id) ttsStopPreview(); };

  document.querySelectorAll('.tts-preview').forEach(b => {
    if (b.getAttribute('data-key') === id) {
      b.classList.add('tts-previewing');
      b.textContent = '停止';
    }
  });
  // Chrome 的 speechSynthesis：cancel() 之后紧接着 speak() 会被丢弃，点了没声音。
  // 必须让 cancel 真正生效后再念；同时 resume 兜底被浏览器自动暂停的队列。
  setTimeout(() => {
    if (_ttsPreviewId !== id) return;   // 期间又点了别的/关了面板，就别念了
    speechSynthesis.resume();
    speechSynthesis.speak(u);
  }, 120);
}

document.addEventListener('DOMContentLoaded', () => {
  const list = $('#tts-voice-list');
  if (list) {
    list.addEventListener('click', (e) => {
      const key = e.target.closest('[data-key]')?.getAttribute('data-key');
      if (!key) return;
      const v = _ttsVoices.find(x => ttsVoiceKey(x) === key);
      if (!v) return;
      if (e.target.closest('.tts-select')) {
        ttsSetVoice(v);
        ttsSettingsRender();
        showToast('已选择朗读音色：' + v.name, 'success');
      } else if (e.target.closest('.tts-preview')) {
        ttsPreviewVoice(v);
      }
    });
  }

  // 关窗就停试听：语音在后台继续念是最烦人的一种「没关掉」。
  // 必须捕获阶段——冒泡到 document 时关闭按钮自己的监听已经把弹窗藏了，
  // 那时再看 hidden 就以为「本来就没开」，试听会漏停。
  document.addEventListener('click', (e) => {
    if (!ttsSettingsVisible()) return;
    // 独立弹窗的 X / 遮罩，或设置弹窗的 X / 遮罩 / 切到别的分类，都算「离开朗读」
    if (e.target.closest('#modal-tts .modal-close, #modal-tts .modal-overlay,'
      + ' #modal-settings-hub .modal-close, #modal-settings-hub .modal-overlay,'
      + ' #modal-settings-hub .hub-nav-item[data-cat]:not([data-cat="tts"])')) ttsStopPreview();
  }, true);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && ttsSettingsVisible()) ttsStopPreview();
  });

  if (window.speechSynthesis?.addEventListener) {
    speechSynthesis.addEventListener('voiceschanged', () => {
      if (ttsSettingsVisible()) ttsSettingsRender();
    });
  }
});
