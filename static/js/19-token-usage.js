/* 19-token-usage.js
 * 底部状态栏左侧「Token 用量」chip：**当前会话**累计用量，点开看构成。
 *
 * 和右侧上下文环是两件事：
 *   - 这个 chip 数的是「这个会话一共烧了多少 token、多少命中缓存」，
 *     来自 /api/usage/session/{id}/summary，跟用量看板的会话明细同一份账。
 *   - 右边环数的是「这一轮会话装进模型的内容占窗口多少」，来自会话快照。
 * 两者共用状态栏一行，chip 默认隐藏，拿到非零汇总才出现；不撑高输入卡。
 */
const _tokenUsageState = { seq: 0, data: null, sid: null };

function tokenShort(n) {
  n = Number(n || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e8 ? 0 : 1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e5 ? 0 : 1) + 'K';
  return String(n);
}

function tokenFull(n) {
  return Number(n || 0).toLocaleString('zh-CN');
}

function tokenRate(v) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return '—';
  return (n >= 10 || n === 0 ? Math.round(n) : n.toFixed(1)) + '%';
}

function _tokenHasSession() {
  // 草稿态（新建会话还没发第一句）没有落库会话，不显示任何统计。
  return !!(typeof state !== 'undefined' && state.currentSessionId);
}

function tokenUsageToggle(open) {
  const chip = $('#token-usage');
  const detail = $('#token-detail');
  if (!chip || !detail) return;
  detail.classList.toggle('hidden', !open);
  chip.setAttribute('aria-expanded', String(!!open));
  if (open) {
    // 两个明细互斥：展开这个就收起上下文那个
    $('#ctx-detail')?.classList.add('hidden');
    $('#ctx-usage')?.setAttribute('aria-expanded', 'false');
  }
}

// 切会话/新建会话时的轻量同步：只认当前会话的缓存，别的会话必须重新查，
// 否则切过去会先闪一下上个会话的 token 数（同一套数据却张冠李戴）。
function tokenUsageSync() {
  const chip = $('#token-usage');
  if (!chip) return;
  if (!_tokenHasSession()) {
    chip.classList.add('hidden');
    tokenUsageToggle(false);
    return;
  }
  if (_tokenUsageState.sid === state.currentSessionId && _tokenUsageState.data
      && Number(_tokenUsageState.data.total_tokens || 0)) {
    chip.classList.remove('hidden');
  } else {
    tokenUsageRefresh(false);
  }
}

function tokenUsageRenderDetail(t) {
  const detail = $('#token-detail');
  if (!detail || !t) return;
  const uncached = Number(t.prompt_tokens || 0) - Number(t.cached_tokens || 0);
  const rows = [
    ['Token 用量', tokenFull(t.total_tokens) + ' tok'],
    ['缓存命中', tokenRate(t.cache_rate)],
    ['未缓存输入', tokenFull(uncached) + ' tok'],
    ['缓存读取', tokenFull(t.cached_tokens) + ' tok'],
    ['输出', tokenFull(t.completion_tokens) + ' tok'],
  ];
  let html = rows.map(([k, v], i) =>
    `<div class="stat-row${i === 0 ? ' stat-row-main' : ''}"><span>${k}</span><b>${v}</b></div>`
  ).join('');
  html += '<div class="ctx-note">本会话累计 · 缓存命中按精确输入统计</div>';
  detail.innerHTML = html;
}

async function tokenUsageRefresh(openAfter) {
  const chip = $('#token-usage');
  if (!chip) return;
  const seq = ++_tokenUsageState.seq;
  const sid = state.currentSessionId;
  if (!sid) {
    chip.classList.add('hidden');
    tokenUsageToggle(false);
    return;
  }
  try {
    // 会话 id 可能带特殊字符，必须编码；不拼进 query，避开「空串落 /session/ 404」的坑
    const d = await API.get('/api/usage/session/' + encodeURIComponent(sid) + '/summary');
    // 竞态：旧请求回来、或期间已切走会话，都丢弃结果
    if (seq !== _tokenUsageState.seq || sid !== state.currentSessionId) return;
    const t = d.total || {};
    if (!Number(t.total_tokens || 0)) {
      chip.classList.add('hidden');
      tokenUsageToggle(false);
      return;
    }
    _tokenUsageState.data = t;
    _tokenUsageState.sid = sid;
    chip.classList.remove('hidden');
    $('#token-usage-summary').textContent =
      tokenShort(t.total_tokens) + ' tok · 缓存命中 ' + tokenRate(t.cache_rate);
    tokenUsageRenderDetail(t);
    if (openAfter) tokenUsageToggle(true);
  } catch (e) {
    if (seq === _tokenUsageState.seq) chip.classList.add('hidden');
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const chip = $('#token-usage');
  const detail = $('#token-detail');
  if (!chip || !detail) return;

  const activate = (e) => {
    e.stopPropagation();
    // 点开时重新取一次：会话账只在用户真要看时才多拉一遍，
    // 平时发消息/切会话后刷的那几次足够，不做定时轮询。
    if (detail.classList.contains('hidden')) tokenUsageRefresh(true);
    else tokenUsageToggle(false);
  };
  chip.addEventListener('click', activate);
  // 不是 button 元素，键盘开合要自己接（Enter / 空格）
  chip.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(e); }
  });
  detail.addEventListener('click', (e) => e.stopPropagation());
  document.addEventListener('click', () => tokenUsageToggle(false));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') tokenUsageToggle(false); });

  tokenUsageRefresh(false);
});
