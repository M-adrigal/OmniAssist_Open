/* 11b-memory.js
 * 记忆：每位用户一份，按「段」组织（段定义来自接口 registry，加新段不用改这里）
 *
 * 四条规则写死在这里，改之前先读：
 * 1. 模型只提议：整理 / 提炼的结果都只是建议，落库必须由人点确认。
 * 2. 认不出来的内容不丢：导入没归到任何一段的行，原样显示出来。
 * 3. 有未保存改动时，关闭弹窗要拦一下 —— 静默丢失是最坏的结果。
 * 4. 破坏性操作（清空）不放一级按钮，收在「⋯」里，且必须二次确认。
 *
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 *    本文件所有顶层符号统一以 mem 前缀命名。
 */

// 兼容旧引用（探针与其它地方可能还在用）
const MEM_SECTIONS = [
  ['work', '工作背景'],
  ['personal', '个人背景'],
  ['focus', '当前关注'],
  ['recent', '近期动态'],
];

// 段定义（以接口返回的为准，这里是打开前的兜底）
let memRegistry = MEM_SECTIONS.map(([k, t]) => ({
  key: k, title: t, kind: (k === 'focus' || k === 'recent') ? 'list' : 'text',
  max_chars: 2000, max_items: (k === 'focus') ? 30 : 20, order: 0, inject: true, hint: '',
}));

let memLimits = { total_chars: 4000, recent_items: 20 };

// 已保存到服务端的那份（界面一切以它为准；编辑器里的是临时态）
let memData = {
  items: {}, sections: {}, enabled: 1, auto_enabled: 1, candidates: [], updated_at: null,
  text: '', versions: [], version_count: 0,
};

let memEditingKey = null;   // 正在编辑哪一段（一次只编辑一段）
let memProposals = [];      // 模型提炼出的提议（未入库）
let memPendingImport = null;
let _memSeenCandidates = null;      // 上次已知的候选数（判断"新到达"用）
let _memVerTextCache = {};          // 版本 id -> 正文（差异预览/恢复摘要复用）
let _memAssistSrc = 'conversation'; // 让模型帮忙：输入来源 conversation | text

/**
 * 取段定义。
 *
 * 兜底对象必须带全部字段：调用方会直接读 max_items / max_chars / hint，
 * 缺任何一个都会让编辑面板显示 "undefined"（kind 为 list 时上限算成 0，
 * 于是第一次输入就被判定超限）。接口还没回来时会走到这里。
 *
 * @param {string} key
 */
function memSpec(key) {
  return memRegistry.filter(s => s.key === key)[0] || {
    key: key, title: key, kind: 'text',
    max_chars: 2000, max_items: 20, order: 0, inject: true, hint: '',
  };
}

// ===== 记忆内容：四段直接可编辑（不再有「查看 / 编辑」两种模式）=====
//
// 旧形态是「查看态 → 点编辑 → 单段模态 → 保存 → 回查看态」，四段要进出四次；
// 而且同一屏里有两个语义重叠的模型入口（从对话提炼 / 整理这一段）。
// 现在：四段在原位可写，底部一条统一的「保存 / 撤销」；开关仍然即时生效，
// 界面分别标注，「改动要保存」这件事只有一种。

function memRenderView() {
  const view = $('#mem-view');
  if (!view) return;
  view.textContent = '';
  view.classList.toggle('is-off', !memData.enabled);
  memRegistry.forEach(spec => view.appendChild(memSectionCard(spec)));
  memRenderMeta();
  memSyncFooter();
}

/** 一段 = 标题行（用量/条数）+ 可编辑文本域 + 一句口径提示。 */
function memSectionCard(spec) {
  const entries = memData.items[spec.key] || [];
  const sec = document.createElement('div');
  sec.className = 'mem-view-sec mem-sec-edit';
  sec.dataset.key = spec.key;

  const head = document.createElement('div');
  head.className = 'mem-view-head';
  const title = document.createElement('span');
  title.className = 'mem-view-title';
  title.textContent = spec.title;
  head.appendChild(title);

  const right = document.createElement('span');
  right.className = 'mem-view-actions';
  const usedTotal = entries.reduce((n, e) => n + Number(e.use_count || 0), 0);
  if (usedTotal > 0 && spec.kind !== 'list') {
    const used = document.createElement('span');
    used.className = 'mem-use-badge';
    used.textContent = `用过 ${usedTotal} 次`;
    used.title = '这段记忆被注入对话的次数';
    right.appendChild(used);
  }
  const cnt = document.createElement('span');
  cnt.className = 'mem-count mem-sec-count';
  cnt.textContent = memSectionCount(spec, memSavedText(spec.key));
  right.appendChild(cnt);
  head.appendChild(right);
  sec.appendChild(head);

  const ta = document.createElement('textarea');
  ta.className = 'mem-inline';
  ta.dataset.section = spec.key;
  ta.rows = memRowsFor(memSavedText(spec.key));
  ta.placeholder = spec.kind === 'list'
    ? '一条一行，如：- 正在推进 XX 项目'
    : (spec.hint || '');
  ta.value = memSavedText(spec.key);
  ta.addEventListener('input', memOnInlineInput);
  sec.appendChild(ta);

  const hint = document.createElement('div');
  hint.className = 'mem-hint mem-sec-hint';
  hint.textContent = spec.kind === 'list'
    ? `一条一行；超过 ${spec.max_items || '上限'} 条时会去掉最旧的`
    : (spec.hint || '');
  sec.appendChild(hint);
  return sec;
}

function memRowsFor(text) {
  return Math.min(10, Math.max(3, String(text || '').split('\n').length + 1));
}

function memSectionOver(spec, value) {
  const val = String(value || '');
  if (!spec) return false;
  if (spec.kind === 'list') {
    return val.split('\n').filter(x => x.trim()).length > (spec.max_items || 20);
  }
  return val.trim().length > (spec.max_chars || 2000);
}

function memSectionCount(spec, value) {
  const lines = String(value || '').split('\n').filter(x => x.trim());
  if (spec && spec.kind === 'list') {
    const cap = spec.max_items || 0;
    return cap ? `${lines.length} / ${cap} 条` : `${lines.length} 条`;
  }
  return `${String(value || '').trim().length} 字`;
}

function memOnInlineInput(ev) {
  const key = ev && ev.target && ev.target.dataset ? ev.target.dataset.section : '';
  const spec = key ? memSpec(key) : null;
  if (spec) {
    const cnt = document.querySelector(
      `#mem-view .mem-sec-edit[data-key="${spec.key}"] .mem-sec-count`);
    if (cnt) {
      cnt.textContent = memSectionCount(spec, ev.target.value);
      cnt.classList.toggle('over', memSectionOver(spec, ev.target.value));
    }
  }
  memRenderMeta();
  memSyncFooter();
}

function memRenderMeta() {
  const inline = document.querySelectorAll('#mem-view .mem-inline');
  let total = 0;
  if (inline.length) {
    inline.forEach(ta => { total += String(ta.value || '').trim().length; });
  } else {
    memRegistry.forEach(s => {
      (memData.items[s.key] || []).forEach(e => { total += (e.content || '').length; });
    });
  }
  const u = $('#mem-usage');
  if (u) {
    u.textContent = `共 ${total} 字 / 上限 ${memLimits.total_chars || 4000} 字`
      + (memData.updated_at ? ` · 更新于 ${memData.updated_at}` : '')
      + (memData.version_count ? ` · 已留档 ${memData.version_count} 版` : '');
    u.classList.toggle('over', total > (memLimits.total_chars || 4000));
  }
  const st = $('#mem-state-desc');
  if (st) {
    st.textContent = memData.enabled
      ? '每次对话都会带上这些背景；关掉后内容仍保留，不会删除'
      : '已关闭，对话中不会使用；内容保留着，重新打开即可';
  }
}

/** 有未保存的改动才露出底部「保存 / 撤销」，没有就收起来，少一层视觉噪音。 */
function memSyncFooter() {
  const footer = $('#mem-footer');
  const dirty = memIsDirty();
  if (footer) footer.classList.toggle('hidden', !dirty);
  const save = $('#btn-mem-save');
  if (save) save.disabled = !dirty || memOverLimit();
}

// ===== 编辑辅助（保留原函数名：关闭守卫、探针都还在用）=====

function memEnterEdit(key) {
  const k = key || (memRegistry[0] || {}).key;
  if (!k) return;
  const ta = document.querySelector(`#mem-view .mem-inline[data-section="${k}"]`);
  if (!ta) return;
  if (typeof ta.scrollIntoView === 'function') ta.scrollIntoView({ block: 'nearest' });
  ta.focus();
}

function memExitEdit() {
  memSyncFooter();
}

function memCancelEdit() {
  if (!memIsDirty()) { memSyncFooter(); return; }
  memRenderView();
  showToast('已撤销未保存的改动', 'info');
}

function memEditorValue() {
  const k = memEditingKey || (memRegistry[0] || {}).key;
  const ta = document.querySelector(`#mem-view .mem-inline[data-section="${k}"]`);
  return ta ? (ta.value || '') : '';
}

function memSavedText(key) {
  const spec = memSpec(key);
  const entries = memData.items[key] || [];
  const lines = entries.map(e => String(e.content || '')).filter(x => x.trim());
  return (spec && spec.kind === 'list')
    ? lines.map(x => `- ${x}`).join('\n')
    : lines.join('\n');
}

function memIsDirty() {
  const inline = document.querySelectorAll('#mem-view .mem-inline');
  for (let i = 0; i < inline.length; i++) {
    const ta = inline[i];
    if ((ta.value || '') !== memSavedText(ta.dataset.section)) return true;
  }
  return false;
}

function memTotalChars() {
  let total = 0;
  document.querySelectorAll('#mem-view .mem-inline').forEach(ta => {
    total += String(ta.value || '').trim().length;
  });
  return total;
}

function memOverLimit() {
  let over = false;
  document.querySelectorAll('#mem-view .mem-inline').forEach(ta => {
    const spec = memSpec(ta.dataset.section);
    if (!spec) return;
    const val = ta.value || '';
    if (spec.kind === 'list') {
      if (val.split('\n').filter(x => x.trim()).length > (spec.max_items || 20)) over = true;
    } else if (val.trim().length > (spec.max_chars || 2000)) {
      over = true;
    }
  });
  if (memTotalChars() > (memLimits.total_chars || 4000)) over = true;
  return over;
}

function memRefreshCount() {
  document.querySelectorAll('#mem-view .mem-sec-edit').forEach(sec => {
    const spec = memSpec(sec.dataset.key);
    const ta = sec.querySelector('.mem-inline');
    const cnt = sec.querySelector('.mem-sec-count');
    if (spec && ta && cnt) {
      cnt.textContent = memSectionCount(spec, ta.value);
      cnt.classList.toggle('over', memSectionOver(spec, ta.value));
    }
  });
  memRenderMeta();
  memSyncFooter();
}

// ===== 读写 =====

function memApply(data) {
  if (!data) return;
  memData.items = data.items || {};
  memData.sections = data.sections || {};
  memData.enabled = data.enabled ? 1 : 0;
  memData.auto_enabled = data.auto_enabled === undefined ? 1 : (data.auto_enabled ? 1 : 0);
  memData.candidates = data.candidates || [];
  memData.updated_at = data.updated_at || null;
  memData.text = data.text || '';
  memData.version_count = data.version_count || 0;
  memData.versions = data.versions || memData.versions || [];
  if (data.auto_state !== undefined) memData.auto_state = data.auto_state;
  if (data.registry && data.registry.length) memRegistry = data.registry;
  if (data.limits) memLimits = data.limits;
  const en = $('#mem-enabled');
  if (en) en.checked = !!memData.enabled;
  const auto = $('#mem-auto-enabled');
  if (auto) auto.checked = !!memData.auto_enabled;
  memRenderView();
  memRenderCandidates();
  memRenderAutoState();
  memSyncCandidateBadge();
}

/** 最近一次自动记忆的结果（成功 / 已跳过·原因 / 失败）直接写在面板顶部。 */
function memRenderAutoState() {
  const el = $('#mem-auto-state');
  if (!el) return;
  const st = memData.auto_state || {};
  const when = String(st.last_run_at || '').trim();
  const status = String(st.status || 'idle');
  const detail = String(st.detail || '').trim();
  if (!when || status === 'idle') {
    el.textContent = '尚未运行';
    el.classList.remove('warn');
    return;
  }
  const label = status === 'ok' ? '成功' : status === 'failed' ? '失败' : '已跳过';
  el.textContent = `${when} · ${label}${detail ? ' · ' + detail : ''}`;
  el.classList.toggle('warn', status === 'failed');
}

/** 设置导航「记忆」上的小圆点：有候选未确认时亮着。 */
function memSyncCandidateBadge() {
  const n = (memData.candidates || []).length;
  const dot = $('#hub-mem-dot');
  if (!dot) return;
  dot.classList.toggle('hidden', n === 0);
  dot.title = n ? `${n} 条记忆待确认` : '';
}

/** 轻量轮询：候选数与自动记忆状态（由任务轮询顺带调用，约 15 秒一次）。 */
async function memPollStatus() {
  if (document.hidden) return;
  let s;
  try {
    s = await API.get('/api/memory/status');
  } catch (e) {
    return;   // 轮询失败静默，不影响主流程
  }
  const n = Number(s.candidates || 0);
  if (s.auto_state) memData.auto_state = s.auto_state;
  memData.candidates_count = n;
  memRenderAutoState();
  const dot = $('#hub-mem-dot');
  if (dot) {
    dot.classList.toggle('hidden', n === 0);
    dot.title = n ? `${n} 条记忆待确认` : '';
  }
  if (_memSeenCandidates === null) { _memSeenCandidates = n; return; }
  if (n > _memSeenCandidates) {
    memTipShow(n);
  }
  _memSeenCandidates = n;
}

/** 对话里就地提示"记忆有新的待确认"，点一下去确认；不弹模态。 */
function memTipShow(n) {
  const sid = state.currentSessionId;
  const c = sid && state.sessionContainers && state.sessionContainers[sid];
  if (!c || !c.element) return;
  let tip = c.element.querySelector('.mem-tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.className = 'mem-tip';
    c.element.appendChild(tip);
  }
  tip.textContent = '';
  const span = document.createElement('span');
  span.textContent = `记忆里新增了 ${n} 条待确认`;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'mem-link-btn';
  btn.textContent = '去看看';
  btn.addEventListener('click', () => {
    tip.remove();
    if (typeof openSettingsHub === 'function') openSettingsHub('memory');
  });
  tip.appendChild(span);
  tip.appendChild(btn);
  if (typeof scrollToBottom === 'function') scrollToBottom();
}

function memRenderCandidates() {
  const box = $('#mem-candidates');
  const list = $('#mem-candidates-list');
  if (!box || !list) return;
  const candidates = memData.candidates || [];
  if (!candidates.length) {
    box.classList.add('hidden');
    list.textContent = '';
    return;
  }
  box.classList.remove('hidden');
  const cnt = $('#mem-candidates-count');
  if (cnt) cnt.textContent = `${candidates.length} 条待确认`;
  list.textContent = '';
  candidates.forEach(c => {
    const row = document.createElement('div');
    row.className = 'mem-candidate';
    const head = document.createElement('div');
    head.className = 'mem-candidate-head';
    const title = document.createElement('span');
    title.className = 'mem-prop-tag';
    title.textContent = c.section_title || memSpec(c.section_key).title;
    head.appendChild(title);
    const meta = document.createElement('span');
    meta.className = 'mem-count';
    const op = c.candidate_op || 'add';
    meta.textContent = op === 'delete' ? '删除待确认'
      : op === 'supersede' || op === 'update' ? '更新待确认'
      : c.status === 'conflict' ? '冲突待确认' : '自动提取';
    head.appendChild(meta);
    const body = document.createElement('div');
    body.className = 'mem-candidate-text';
    body.textContent = c.content || '';
    if (c.target_content && (op === 'supersede' || op === 'update' || op === 'delete')) {
      const oldv = document.createElement('div');
      oldv.className = 'mem-hint';
      oldv.textContent = '原值：' + c.target_content;
      body.appendChild(oldv);
    }
    if (c.evidence) {
      const ev = document.createElement('div');
      ev.className = 'mem-hint';
      ev.textContent = '原话：' + c.evidence;
      body.appendChild(ev);
    }
    const ops = document.createElement('div');
    ops.className = 'mem-tool-actions';
    const ok = document.createElement('button');
    ok.type = 'button'; ok.className = 'btn-primary btn-sm'; ok.textContent = '接受';
    ok.setAttribute('data-mem-candidate-accept', String(c.id));
    const no = document.createElement('button');
    no.type = 'button'; no.className = 'btn-sm'; no.textContent = '忽略';
    no.setAttribute('data-mem-candidate-reject', String(c.id));
    ops.appendChild(ok); ops.appendChild(no);
    row.appendChild(head); row.appendChild(body); row.appendChild(ops);
    list.appendChild(row);
  });
}

async function memToggleAuto() {
  const el = $('#mem-auto-enabled');
  if (!el) return;
  const want = !!el.checked;
  el.disabled = true;
  try {
    memApply(await API.post('/api/memory/auto', { enabled: want }));
    showToast(want ? '已开启自动记忆' : '已关闭自动记忆', 'success');
  } catch (e) {
    el.checked = !want;
    showToast('自动记忆开关失败: ' + e.message, 'error');
  } finally {
    el.disabled = false;
  }
}

async function memCandidateDecision(id, action) {
  try {
    const url = `/api/memory/candidates/${Number(id)}/${action}`;
    memApply(await API.post(url, {}));
    showToast(action === 'accept' ? '已加入记忆' : '已忽略', 'success');
  } catch (e) {
    showToast((action === 'accept' ? '接受失败: ' : '忽略失败: ') + e.message, 'error');
  }
}

async function memLoad() {
  try {
    memApply(await API.get('/api/memory'));
  } catch (e) {
    showToast('记忆加载失败: ' + e.message, 'error');
  }
}

async function memSave() {
  if (!memIsDirty()) { showToast('没有改动', 'info'); return; }
  if (memOverLimit()) {
    showToast('有段超过上限（或合计超限），先删一点再保存', 'warning');
    return;
  }
  const btn = $('#btn-mem-save');
  if (btn) { btn.disabled = true; btn.textContent = '保存中'; }
  const payload = {};
  document.querySelectorAll('#mem-view .mem-inline').forEach(ta => {
    payload[ta.dataset.section] = ta.value || '';
  });
  try {
    const saved = await API.put('/api/memory', { sections: payload });
    memApply(saved);
    (saved.warnings || []).forEach(w => showToast(w, 'warning'));
    showToast('已保存', 'success');
  } catch (e) {
    showToast('保存失败: ' + e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '保存'; }
    memRefreshCount();
  }
}

async function memDeleteItem(id) {
  try {
    const saved = await API.del('/api/memory/item?entry_id=' + Number(id));
    memApply(saved);
    (saved.warnings || []).forEach(w => showToast(w, 'warning'));
    showToast('已删除，可在「历史版本」里恢复', 'success');
  } catch (e) {
    showToast('删除失败: ' + e.message, 'error');
  }
}

async function memToggleEnabled() {
  const en = $('#mem-enabled');
  if (!en) return;
  const want = en.checked;
  en.disabled = true;
  try {
    memApply(await API.post('/api/memory/enabled', { enabled: want }));
  } catch (e) {
    en.checked = !want;
    showToast('开关没生效: ' + e.message, 'error');
  } finally {
    en.disabled = false;
  }
}

async function memReset() {
  const ok = await showConfirmDialog(
    '清空记忆',
    '所有内容会被清空（开关状态不变）。清空前的版本会自动留档，可以在「历史版本」里恢复。',
    '清空'
  );
  if (!ok) return;
  try {
    const saved = await API.post('/api/memory/reset', {});
    memApply(saved);
    showToast('已清空，可在「历史版本」里恢复', 'success');
  } catch (e) {
    showToast('清空失败: ' + e.message, 'error');
  }
}

// ===== 让模型帮忙：一个入口，两种来源 =====

function memAssistOpen() {
  const box = $('#mem-assist');
  if (!box) return;
  box.classList.remove('hidden');
  memAssistSetSource(_memAssistSrc);
  const ta = $('#mem-assist-text');
  if (_memAssistSrc === 'text' && ta) ta.focus();
}

function memAssistSetSource(src) {
  _memAssistSrc = src === 'text' ? 'text' : 'conversation';
  document.querySelectorAll('#mem-assist .mem-assist-src').forEach(b => {
    b.classList.toggle('active', b.dataset.src === _memAssistSrc);
  });
  const ta = $('#mem-assist-text');
  if (ta) ta.classList.toggle('hidden', _memAssistSrc !== 'text');
  const hint = $('#mem-assist-hint');
  if (hint) {
    hint.textContent = _memAssistSrc === 'text'
      ? '把一段自述贴进来；提炼结果同样先给你勾选，确认后才入库'
      : '从最近的对话里找出值得长期记住的内容，先给你勾选，确认后才入库';
  }
}

function memAssistClose() {
  const box = $('#mem-assist');
  if (box) box.classList.add('hidden');
}

/** 统一「提炼」：两种来源产出同一种提议列表，走同一个确认入口。 */
async function memAssistRun() {
  if (_memAssistSrc === 'text') return memRunExtract();
  return memEvolve();
}

/** 「贴一段」→ /extract 的整段结果拆成和 evolve 一样的 proposal。 */
async function memRunExtract() {
  const ta = $('#mem-assist-text');
  const text = ta ? (ta.value || '').trim() : '';
  if (!text) { showToast('先贴一段内容', 'warning'); return; }
  const btn = $('#btn-mem-assist-run');
  if (btn) { btn.disabled = true; btn.textContent = '提炼中'; }
  try {
    const res = await API.post('/api/memory/extract', { text });
    const props = [];
    memRegistry.forEach(spec => {
      const raw = String(res[spec.key] || '').trim();
      if (!raw) return;
      if (spec.kind === 'list') {
        raw.split('\n').map(l => l.replace(/^\s*[-*•]\s*/, '').trim())
          .filter(Boolean)
          .forEach(line => props.push({
            section_key: spec.key, section_title: spec.title, content: line,
          }));
      } else {
        props.push({ section_key: spec.key, section_title: spec.title, content: raw });
      }
    });
    memProposals = props;
    if (!props.length) {
      showToast('这段里没提炼出可记的内容', 'warning');
      return;
    }
    memRenderProposals({
      session_title: '', message_count: 0,
      source_label: '来自你贴的一段自述',
      unmatched: res.unmatched || '',
    });
    const p = $('#mem-proposals');
    if (p) p.classList.remove('hidden');
    memAssistClose();
  } catch (e) {
    showToast('提炼失败: ' + e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '提炼'; }
  }
}

// ===== 进化：模型从对话里提炼 =====

async function memEvolve() {
  const btn = $('#btn-mem-assist-run');
  if (btn) { btn.disabled = true; btn.textContent = '提炼中'; }
  try {
    const res = await API.post('/api/memory/evolve', {});
    memProposals = res.proposals || [];
    if (!memProposals.length) {
      showToast(res.duplicate_skipped
        ? '这次对话里没有新的可记内容（和已有的重复了）'
        : '这次对话里没提炼出值得长期记住的内容', 'warning');
      return;
    }
    memRenderProposals(res);
    const p = $('#mem-proposals');
    const v = $('#mem-view');
    if (p) p.classList.remove('hidden');
    if (v) v.classList.add('hidden');
  } catch (e) {
    showToast('提炼失败: ' + e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '从对话提炼'; }
  }
}

function memRenderProposals(res) {
  const list = $('#mem-proposals-list');
  if (!list) return;
  list.textContent = '';
  const src = $('#mem-proposals-src');
  if (src) {
    src.textContent = res.source_label || (res.session_title
      ? `来自「${res.session_title}」最近 ${res.message_count} 条对话`
      : `最近 ${res.message_count} 条对话`);
  }
  memProposals.forEach((p, i) => {
    const row = document.createElement('label');
    row.className = 'mem-prop';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = true;
    cb.setAttribute('data-prop', String(i));
    const txt = document.createElement('span');
    txt.className = 'mem-prop-text';
    const tag = document.createElement('span');
    tag.className = 'mem-prop-tag';
    tag.textContent = p.section_title || memSpec(p.section_key).title;
    const body = document.createElement('span');
    body.textContent = p.content;
    txt.appendChild(tag);
    txt.appendChild(body);
    row.appendChild(cb);
    row.appendChild(txt);
    list.appendChild(row);
  });
}

async function memApplyProposals() {
  const boxes = document.querySelectorAll('#mem-proposals-list input[data-prop]');
  const picked = [];
  boxes.forEach(b => {
    if (b.checked) picked.push(memProposals[Number(b.getAttribute('data-prop'))]);
  });
  if (!picked.length) {
    showToast('先勾选要加入的条目', 'warning');
    return;
  }
  const btn = $('#btn-mem-apply');
  if (btn) { btn.disabled = true; btn.textContent = '加入中'; }
  let ok = 0;
  try {
    for (const p of picked) {
      await API.post('/api/memory/item', { section_key: p.section_key, content: p.content });
      ok += 1;
    }
    memApply(await API.get('/api/memory'));
    showToast(`已加入 ${ok} 条`, 'success');
    memCloseProposals();
  } catch (e) {
    showToast(ok ? `已加入 ${ok} 条，之后失败：${e.message}` : `加入失败：${e.message}`, 'error');
    try { memApply(await API.get('/api/memory')); } catch (e2) { /* 读不回来就保持现状 */ }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '加入记忆'; }
  }
}

function memCloseProposals() {
  memProposals = [];
  const p = $('#mem-proposals');
  const v = $('#mem-view');
  if (p) p.classList.add('hidden');
  if (v) v.classList.remove('hidden');
}

// ===== 历史版本 =====

async function memShowVersions() {
  const box = $('#mem-versions');
  const list = $('#mem-versions-list');
  if (!box || !list) return;
  // 版本列表不在 GET /api/memory 里（那边只给 version_count）：进历史时现拉。
  // 以前这里直接读 memData.versions，而它从来没被任何接口填过 —— 历史永远显示
  // 「还没有留档」，等于这个功能一直在，但用户永远看不到。
  try {
    const data = await API.get('/api/memory/versions');
    memData.versions = data.versions || [];
    if (data.auto_state !== undefined) memData.auto_state = data.auto_state;
    memRenderAutoState();
  } catch (e) {
    // 拉取失败就用上次缓存，不阻塞查看
  }
  list.textContent = '';
  const vs = memData.versions || [];
  if (!vs.length) {
    const p = document.createElement('div');
    p.className = 'mem-hint';
    p.textContent = '还没有留档。内容有变化时才会自动存一份（原样保存不会产生新版本）。';
    list.appendChild(p);
  } else {
    // 按天分组：30 条同质快照平铺时，用户根本找不到「昨天下午那版」。
    let day = '';
    vs.forEach(v => {
      const ts = String(v.created_at || '');
      const d = ts.slice(0, 10) || '更早';
      if (d !== day) {
        day = d;
        const head = document.createElement('div');
        head.className = 'mem-ver-day';
        head.textContent = d;
        list.appendChild(head);
      }
      list.appendChild(memVersionRow(v, ts));
    });
  }
  box.classList.remove('hidden');
  const v = $('#mem-view');
  if (v) v.classList.add('hidden');
}

/** 一行版本：日期在分组头，行里只留时间 + 原因 + 字数 + 「当前」标记。 */
function memVersionRow(v, ts) {
  const wrap = document.createElement('div');
  wrap.className = 'mem-ver-wrap';

  const row = document.createElement('div');
  row.className = 'mem-ver';
  row.dataset.vid = String(v.id);
  if (v.is_current) row.classList.add('is-current');

  const left = document.createElement('div');
  left.className = 'mem-ver-main';
  const t = document.createElement('div');
  t.className = 'mem-ver-time';
  t.textContent = ts.slice(11) || ts || '—';
  if (v.is_current) {
    const cur = document.createElement('span');
    cur.className = 'mem-tag-current';
    cur.textContent = '当前';
    t.appendChild(cur);
  }
  const d = document.createElement('div');
  d.className = 'mem-hint';
  d.textContent = `${memReasonText(v.reason)} · ${v.chars || 0} 字`;
  left.appendChild(t);
  left.appendChild(d);

  const actions = document.createElement('div');
  actions.className = 'mem-ver-actions';
  const diffBtn = document.createElement('button');
  diffBtn.type = 'button';
  diffBtn.className = 'mem-link-btn';
  diffBtn.textContent = '看差异';
  diffBtn.setAttribute('data-ver-diff', String(v.id));
  const restoreBtn = document.createElement('button');
  restoreBtn.type = 'button';
  restoreBtn.className = 'mem-link-btn';
  restoreBtn.textContent = '恢复到这版';
  restoreBtn.setAttribute('data-ver-restore', String(v.id));
  actions.appendChild(diffBtn);
  actions.appendChild(restoreBtn);

  row.appendChild(left);
  row.appendChild(actions);

  const diffBox = document.createElement('div');
  diffBox.className = 'mem-ver-diff hidden';
  diffBox.id = 'mem-ver-diff-' + v.id;

  wrap.appendChild(row);
  wrap.appendChild(diffBox);
  return wrap;
}

/** 行级差异：a=当前内容，b=目标版本。返回 [{t:'same'|'add'|'del', s}]。 */
function memDiffLines(aStr, bStr) {
  const a = String(aStr || '').replace(/\r/g, '').split('\n');
  const b = String(bStr || '').replace(/\r/g, '').split('\n');
  const n = a.length, m = b.length;
  const out = [];
  // 记忆上限 4000 字，行数很小；超过阈值退化为"整段替换"，避免卡住界面
  if (n * m > 250000) {
    return a.filter(Boolean).map(s => ({ t: 'del', s }))
      .concat(b.filter(Boolean).map(s => ({ t: 'add', s })));
  }
  const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j]
        ? dp[i + 1][j + 1] + 1
        : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { out.push({ t: 'same', s: a[i] }); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { out.push({ t: 'del', s: a[i] }); i++; }
    else { out.push({ t: 'add', s: b[j] }); j++; }
  }
  while (i < n) out.push({ t: 'del', s: a[i++] });
  while (j < m) out.push({ t: 'add', s: b[j++] });
  return out;
}

async function memLoadVersionText(id) {
  if (_memVerTextCache[id] !== undefined) return _memVerTextCache[id];
  const r = await API.get('/api/memory/versions/' + id);
  _memVerTextCache[id] = String((r && r.text) || '');
  return _memVerTextCache[id];
}

async function memToggleVersionDiff(id) {
  const box = $('#mem-ver-diff-' + id);
  if (!box) return;
  if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return; }
  let text;
  try {
    text = await memLoadVersionText(id);
  } catch (e) {
    showToast('读取版本失败: ' + e.message, 'error');
    return;
  }
  const lines = memDiffLines(memData.text || '', text);
  const add = lines.filter(x => x.t === 'add').length;
  const del = lines.filter(x => x.t === 'del').length;

  box.textContent = '';
  const head = document.createElement('div');
  head.className = 'mem-hint';
  head.textContent = (add || del)
    ? `相对当前：新增 ${add} 行 / 删除 ${del} 行（+ 为这一版有、- 为当前有）`
    : '和当前内容一致';
  box.appendChild(head);

  const pre = document.createElement('pre');
  pre.className = 'mem-vdiff';
  lines.forEach(l => {
    if (l.t === 'same') return;   // 只显示变化，几行上下文对判断没帮助
    const line = document.createElement('div');
    line.className = 'mem-vdiff-line ' + (l.t === 'add' ? 'is-add' : 'is-del');
    line.textContent = (l.t === 'add' ? '+ ' : '- ') + l.s;
    pre.appendChild(line);
  });
  if (add || del) box.appendChild(pre);
  box.classList.remove('hidden');
}

function memReasonText(reason) {
  return ({
    manual: '手动保存前', extract: '手动整理后保存前', import: '导入前',
    reset: '清空前', restore: '恢复前', add: '新增前', delete: '删除前',
    auto_add: '自动新增前', auto_delete: '自动删除前', auto_supersede: '自动覆盖前',
    accept: '确认候选前', supersede: '覆盖旧条目前', update: '更新前',
  })[reason] || '改动前';
}

async function memRestore(id) {
  let text;
  try {
    text = await memLoadVersionText(id);
  } catch (e) {
    showToast('读取版本失败: ' + e.message, 'error');
    return;
  }
  // 确认框要给出「会发生什么」，只写"会被替换"等于让用户盲签
  const lines = memDiffLines(memData.text || '', text);
  const add = lines.filter(x => x.t === 'add').length;
  const del = lines.filter(x => x.t === 'del').length;
  const ok = await showConfirmDialog(
    '恢复到这个版本',
    `相对当前内容：新增 ${add} 行、删除 ${del} 行。恢复前的当前内容会自动留档，可以再退回。`,
    '恢复'
  );
  if (!ok) return;
  try {
    const data = await API.post('/api/memory/versions/' + id + '/restore', {});
    memApply(data);
    _memVerTextCache = {};
    showToast('已恢复到这个版本', 'success');
    // 留在历史里：用户刚点了恢复，应该能立刻看到"当前"落在哪一行
    memShowVersions();
    const row = document.querySelector(`.mem-ver[data-vid="${id}"]`);
    if (row) {
      row.classList.add('is-current', 'just-restored');
      if (typeof row.scrollIntoView === 'function') row.scrollIntoView({ block: 'nearest' });
    }
  } catch (e) {
    showToast('恢复失败: ' + e.message, 'error');
  }
}

// ===== 导入 / 导出 =====

function memShowExport() {
  const box = $('#mem-io-box');
  const ta = $('#mem-io-text');
  if (!box || !ta) return;
  ta.value = memData.text || '';
  ta.readOnly = true;
  box.classList.remove('hidden');
  const copy = $('#btn-mem-copy');
  const parse = $('#btn-mem-parse');
  if (copy) copy.classList.remove('hidden');
  if (parse) parse.classList.add('hidden');
  memClosePanels(['#mem-menu', '#mem-import-preview']);
}

function memShowImport() {
  const box = $('#mem-io-box');
  const ta = $('#mem-io-text');
  if (!box || !ta) return;
  ta.value = '';
  ta.readOnly = false;
  box.classList.remove('hidden');
  const copy = $('#btn-mem-copy');
  const parse = $('#btn-mem-parse');
  if (copy) copy.classList.add('hidden');
  if (parse) parse.classList.remove('hidden');
  const pv = $('#mem-import-preview');
  if (pv) pv.classList.add('hidden');
  memClosePanels(['#mem-menu']);
  ta.focus();
}

async function memParseImport() {
  const ta = $('#mem-io-text');
  if (!ta) return;
  const btn = $('#btn-mem-parse');
  if (btn) { btn.disabled = true; btn.textContent = '解析中'; }
  try {
    memPendingImport = await API.post('/api/memory/parse', { text: ta.value || '' });
    memRenderImportPreview(memPendingImport);
  } catch (e) {
    showToast('解析失败: ' + e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '解析并填入'; }
  }
}

function memRenderImportPreview(res) {
  const pv = $('#mem-import-preview');
  if (!pv) return;
  pv.textContent = '';

  const head = document.createElement('div');
  head.className = 'mem-subhead';
  const hs = document.createElement('span');
  hs.textContent = '导入会整份替换，先看看哪些段会变';
  head.appendChild(hs);
  pv.appendChild(head);

  memRegistry.forEach(s => {
    const oldText = memSavedText(s.key).trim();
    const newText = (res[s.key] || '').trim();
    const row = document.createElement('div');
    row.className = 'mem-diff';
    const name = document.createElement('span');
    name.className = 'mem-diff-name';
    name.textContent = s.title;
    const state = document.createElement('span');
    state.className = 'mem-diff-state';
    if (oldText === newText) {
      state.textContent = '不变';
    } else if (!newText && oldText) {
      state.textContent = `将清空（原 ${oldText.length} 字）`;
      state.classList.add('danger');
    } else if (!oldText) {
      state.textContent = `新增 ${newText.length} 字`;
      state.classList.add('ok');
    } else {
      state.textContent = `覆盖（${oldText.length} 字 → ${newText.length} 字）`;
      state.classList.add('warn');
    }
    row.appendChild(name);
    row.appendChild(state);
    pv.appendChild(row);
  });

  if (res.unmatched) {
    const w = document.createElement('div');
    w.className = 'mem-hint';
    w.textContent = '有 ' + res.unmatched.split('\n').length + ' 行没认出属于哪一段，导入后不会保留';
    pv.appendChild(w);
  }

  const actions = document.createElement('div');
  actions.className = 'mem-tool-actions';
  const ok = document.createElement('button');
  ok.type = 'button';
  ok.className = 'btn-primary btn-sm';
  ok.id = 'btn-mem-import-confirm';
  ok.textContent = '确认导入';
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = 'btn-sm';
  cancel.id = 'btn-mem-import-cancel';
  cancel.textContent = '取消';
  ok.addEventListener('click', memConfirmImport);
  cancel.addEventListener('click', function () { pv.classList.add('hidden'); });
  actions.appendChild(ok);
  actions.appendChild(cancel);
  pv.appendChild(actions);
  pv.classList.remove('hidden');
}

async function memConfirmImport() {
  if (!memPendingImport) return;
  const payload = {};
  memRegistry.forEach(s => { payload[s.key] = memPendingImport[s.key] || ''; });
  try {
    const saved = await API.put('/api/memory', { sections: payload });
    memApply(saved);
    (saved.warnings || []).forEach(w => showToast(w, 'warning'));
    showToast('已导入，可在「历史版本」里恢复', 'success');
    memPendingImport = null;
    const pv = $('#mem-import-preview');
    if (pv) pv.classList.add('hidden');
    memCloseIoBox();
  } catch (e) {
    showToast('导入失败: ' + e.message, 'error');
  }
}

function memCopyExport() {
  const ta = $('#mem-io-text');
  if (!ta) return;
  ta.select();
  ta.setSelectionRange(0, 999999);
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch (e) {
    ok = false;
  }
  if (!ok && navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(ta.value)
      .then(() => showToast('已复制', 'success'))
      .catch(() => showToast('复制失败，请手动全选复制', 'error'));
    return;
  }
  showToast(ok ? '已复制' : '复制失败，请手动全选复制', ok ? 'success' : 'error');
}

function memCloseIoBox() {
  const box = $('#mem-io-box');
  if (box) box.classList.add('hidden');
}

function memClosePanels(ids) {
  (ids || []).forEach(id => {
    const el = $(id);
    if (el) el.classList.add('hidden');
  });
}

// ===== 关闭前拦一下：有未保存改动就问一句 =====

function memHasUnsaved() {
  return memIsDirty();
}

async function memGuardClose() {
  if (!memHasUnsaved()) return true;
  return await showConfirmDialog('有没保存的改动', '这段记忆还没保存，关掉就丢了。', '放弃改动');
}

// 关闭弹窗的唯一入口：点 X、点遮罩、按 Esc 都走这里。
// 分散在各处直接 classList.add('hidden') 的话，未保存的改动一定会被静默丢掉。
async function memTryClose(modalEl, doClose) {
  // 记忆内容已内嵌进设置弹窗舞台：此时弹窗 id 是 modal-settings-hub，
  // 但当前面板是 memory 时同样要拦未保存。按「可见的记忆内容」判断，不认死 id。
  const isMemoryVisible = modalEl && (
    modalEl.id === 'modal-memory'
    || (modalEl.id === 'modal-settings-hub'
        && modalEl.querySelector('.hub-panel[data-panel="memory"].active #mem-view,'
                               + '.hub-panel[data-panel="memory"].active #mem-edit'))
  );
  if (!isMemoryVisible) {
    doClose();
    return;
  }
  const ok = await memGuardClose();
  if (!ok) return;
  memExitEdit();
  doClose();
}

// ===== 事件绑定 =====

function initMemoryEvents() {
  const bind = (id, fn, evt = 'click') => {
    const el = $(id);
    if (el) el.addEventListener(evt, fn);
  };
  bind('#btn-mem-save', memSave);
  bind('#btn-mem-cancel', memCancelEdit);
  bind('#btn-mem-assist', memAssistOpen);
  bind('#mem-auto-enabled', memToggleAuto, 'change');
  const cand = $('#mem-candidates-list');
  if (cand) cand.addEventListener('click', (ev) => {
    const a = ev.target.closest('[data-mem-candidate-accept]');
    if (a) { memCandidateDecision(a.dataset.memCandidateAccept, 'accept'); return; }
    const r = ev.target.closest('[data-mem-candidate-reject]');
    if (r) memCandidateDecision(r.dataset.memCandidateReject, 'reject');
  });
  bind('#btn-mem-assist-run', memAssistRun);
  bind('#btn-mem-assist-close', memAssistClose);
  const assistSrc = document.querySelector('#mem-assist .mem-assist-sources');
  if (assistSrc) {
    assistSrc.addEventListener('click', (ev) => {
      const b = evTarget(ev)?.closest('.mem-assist-src');
      if (b) memAssistSetSource(b.dataset.src);
    });
  }
  bind('#btn-mem-apply', memApplyProposals);
  bind('#btn-mem-proposals-close', memCloseProposals);
  bind('#btn-mem-versions-close', function () {
    const box = $('#mem-versions');
    const v = $('#mem-view');
    if (box) box.classList.add('hidden');
    if (v) v.classList.remove('hidden');
  });
  bind('#btn-mem-export', memShowExport);
  bind('#btn-mem-import', memShowImport);
  bind('#btn-mem-parse', memParseImport);
  bind('#btn-mem-copy', memCopyExport);
  bind('#btn-mem-io-close', memCloseIoBox);
  bind('#btn-mem-reset', memReset);
  bind('#btn-mem-danger-reset', memReset);

  const more = $('#btn-mem-more');
  if (more) {
    more.addEventListener('click', function () {
      const m = $('#mem-menu');
      if (m) m.classList.toggle('hidden');
    });
  }
  const menu = $('#mem-menu');
  if (menu) {
    menu.addEventListener('click', function (e) {
      const btn = evTarget(e)?.closest('.mem-menu-item');
      if (!btn) return;
      const act = btn.getAttribute('data-act');
      menu.classList.add('hidden');
      if (act === 'import') memShowImport();
      if (act === 'export') memShowExport();
      if (act === 'history') memShowVersions();
    });
  }

  // 查看区里的「编辑 / 删除」与历史区里的「恢复」都是动态渲染的，用事件委托
  const vers = $('#mem-versions-list');
  if (vers) {
    vers.addEventListener('click', function (e) {
      const diffBtn = evTarget(e)?.closest('[data-ver-diff]');
      if (diffBtn) { memToggleVersionDiff(diffBtn.getAttribute('data-ver-diff')); return; }
      const resBtn = evTarget(e)?.closest('[data-ver-restore]') || evTarget(e)?.closest('[data-restore]');
      if (resBtn) memRestore(resBtn.getAttribute('data-ver-restore') || resBtn.getAttribute('data-restore'));
    });
  }

  memRegistry.forEach(s => {
    const el = $('#mem-' + s.key);
    if (el) el.addEventListener('input', memRefreshCount);
  });
  const en = $('#mem-enabled');
  if (en) en.addEventListener('change', memToggleEnabled);
}
