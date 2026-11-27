/* 18-context-usage.js
 * 底部状态栏的上下文用量：系统提示词 + 工具定义 + 对话消息 / 模型上下文窗口。
 *
 * 约束：
 * 1. 这一行和免责声明共用高度，脚本绝不能改输入卡/消息区的几何。
 * 2. 数据来自 GET /api/sessions/{id}/context-usage：最近一次真实请求的快照，
 *    没发过消息时是估算值（返回 real=false），界面要标注，不能冒充精确值。
 * 3. 切会话 / 发消息 / 流式结束都要重取，否则显示的是上一条会话的数字。
 * 4. 交互是「点开、点别处收起」，不用 hover —— 鼠标路过就弹层会挡内容，
 *    title/cursor:help 还会让光标变问号（用户明确不要）。
 */
const _ctxUsageState = { sessionId: null, seq: 0, data: null };

function ctxUsageFmt(n) {
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'K';
  return String(n || 0);
}

function ctxUsageRender(d) {
  const box = $('#ctx-usage');
  if (!box) return;
  if (!d) {
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  // 没配上下文上限时也要显示这一行：token 数是真实估算出来的，用户能看到「用了多少」。
  // 以前这里直接 hidden，结果没设上限的用户以为功能没上线（后端注释早就写着要提示）。
  // 百分比只在有上限时编造，没上限就显示「未设上限」，绝不假装有一个 0% 的环。
  const limited = d.context_limit > 0;
  const pct = limited ? Math.max(0, Math.min(100, d.percent || 0)) : 0;
  box.style.setProperty('--ctx-pct', pct + '%');
  $('#ctx-percent').textContent = limited ? pct + '%' : '未设上限';
  box.classList.toggle('near-limit', limited && !!d.near_limit);

  const detail = $('#ctx-detail');
  if (detail) {
    const rows = [
      ['上下文已用', limited
        ? `${pct}%  ·  ${ctxUsageFmt(d.used_tokens)} / ${ctxUsageFmt(d.context_limit)}`
        : ctxUsageFmt(d.used_tokens) + ' tokens'],
      ['系统提示词', '~' + ctxUsageFmt(d.system_tokens)],
      ['工具定义', '~' + ctxUsageFmt(d.tools_tokens)],
      ['对话消息', '~' + ctxUsageFmt(d.messages_tokens)],
    ];
    let html = rows.map(([k, v]) => `<div class="stat-row"><span>${k}</span><b>${v}</b></div>`).join('');
    if (!limited) html += '<div class="ctx-note">未设置上下文上限，暂不能算百分比。在「模型配置 → 上下文上限」填 128k 之类即可启用。</div>';
    if (!d.real) html += '<div class="ctx-note">估算值 · 发送消息后显示精确构成</div>';
    if (limited && d.near_limit) html += '<div class="ctx-note">接近压缩阈值，下轮对话前会自动压缩早期历史</div>';
    // 压缩前的完整原文另存在库里，可查可恢复 —— 把入口放在明细里，
    // 不占主路径（用户没要求时为隐藏，不显示一行没用的字）。
    if (d.archived_count > 0) {
      html += `<div class="ctx-archive"><span>已归档 ${d.archived_count} 轮完整原文</span>`
        + '<button type="button" class="ctx-restore" data-sid="' + (d.session_id || '') + '">恢复到会话</button></div>';
    }
    detail.innerHTML = html;
  }
}

async function ctxUsageRefresh() {
  const box = $('#ctx-usage');
  if (!box) return;
  const sid = (typeof state !== 'undefined' && state.currentSessionId) || null;
  // 草稿态（还没落库的新对话）没有会话可统计，直接隐藏
  if (!sid) { box.classList.add('hidden'); _ctxUsageState.sessionId = null; return; }

  const seq = ++_ctxUsageState.seq;
  try {
    const d = await API.get(`/api/sessions/${encodeURIComponent(sid)}/context-usage`);
    if (seq !== _ctxUsageState.seq) return;  // 切会话竞态：旧请求回来时丢弃
    _ctxUsageState.sessionId = sid;
    _ctxUsageState.data = d;
    ctxUsageRender(d);
  } catch (e) {
    if (seq === _ctxUsageState.seq) box.classList.add('hidden');
  }
}

// 明细开合：和 Token 明细互斥，同一时刻只展开一个。
function ctxUsageToggle(open) {
  const box = $('#ctx-usage');
  const detail = $('#ctx-detail');
  if (!box || !detail) return;
  detail.classList.toggle('hidden', !open);
  box.setAttribute('aria-expanded', String(!!open));
  if (open) {
    $('#token-detail')?.classList.add('hidden');
    $('#token-usage')?.setAttribute('aria-expanded', 'false');
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const box = $('#ctx-usage');
  const detail = $('#ctx-detail');
  if (!box || !detail) return;

  const activate = (e) => {
    e.stopPropagation();
    ctxUsageToggle(detail.classList.contains('hidden'));
  };
  box.addEventListener('click', activate);
  // 不是 button 元素，键盘开合要自己接（Enter / 空格）
  box.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(e); }
  });
  // 点明细内部（比如「恢复原文」）不要触发 document 的收起
  detail.addEventListener('click', (e) => e.stopPropagation());
  document.addEventListener('click', () => ctxUsageToggle(false));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') ctxUsageToggle(false); });

  // 恢复原文：确认后调接口，再刷新会话与状态栏。归档列不删，可反复恢复。
  detail.addEventListener('click', async (e) => {
    const btn = e.target.closest('.ctx-restore');
    if (!btn) return;
    const sid = btn.getAttribute('data-sid');
    if (!sid || !confirm('把压缩前的完整原文恢复成当前会话消息？\n\n当前显示的摘要版会被替换，归档原文仍保留。')) return;
    try {
      await API.post(`/api/sessions/${encodeURIComponent(sid)}/restore`, {});
      showToast('已恢复完整原文', 'success');
      // switchSession 会重挂会话容器并从服务器重载历史，一步到位
      if (typeof switchSession === 'function') await switchSession(sid);
      await ctxUsageRefresh();
      ctxUsageToggle(true);  // 恢复完明细还开着，不必再点一次
    } catch (err) {
      showToast('恢复失败: ' + err.message, 'error');
    }
  });

  // 首屏拉一次；之后的刷新由 switchSession / 发消息结束处显式调用，
  // 不用定时器轮询 —— 会话没变时反复请求是白开销。
  ctxUsageRefresh();
});
