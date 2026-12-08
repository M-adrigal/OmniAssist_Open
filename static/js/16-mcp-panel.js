/* 16-mcp-panel.js
 * MCP 服务面板：目录（共享）+ 我的开关与凭据（按人）。
 *
 * 三条规则写死在这里，改之前先读：
 * 1. 凭据只显示「已配 / 未配」，永远不回显明文 —— 后端也不下发。
 * 2. 开关按人：关掉就是真的把工具从这一轮上下文里摘掉，不是只改个显示。
 * 3. 测试用的是当前用户自己的凭据，不是管理员那把。
 *
 * 录入有两条路：
 * - 表单：一项一项填，适合自己知道地址和 token 的情况；
 * - 粘贴配置：把 Claude Desktop / Cursor / VS Code 的 JSON 整段贴进来，
 *   服务端解析成条目、这里列出来给人看一眼再导。**凭据明文不经过这里** ——
 *   解析接口只回报「有没有」，导入时由服务端重新解析同一段文本。
 *
 * ⚠️ 本文件与其它 js/ 共享全局作用域（无模块系统），
 *    所有顶层符号统一以 mcp 前缀命名，新增前先跑 scripts/check_static.py。
 */

let mcpServers = [];        // 服务端返回的那份（界面一切以它为准）
let mcpEditingId = null;    // 正在填凭据的那一行（一次只填一个）
let mcpEditField = null;    // 正在行内编辑的字段：'url' / 'command'，配 mcpEditingId
let mcpSearchText = '';     // 顶部本地搜索框
let mcpTab = 'form';        // form / paste
let mcpToolsOpen = {};      // {serverId: true} 展开中的工具清单
let mcpParsed = null;       // 最近一次解析结果（null = 没解析过）
let mcpParseTimer = null;
let mcpParseSeq = 0;        // 输入很快时防止旧请求后到覆盖新结果
let mcpImporting = false;
// 最近一次「测试」的结论，按服务存。**必须留在内存里而不是弹个 toast**：
// 「这个服务要先去对方网站拿一串密钥」这类话，三秒就消失等于没说，
// 用户还没看完就没了。重渲染会读它，所以清空只在重新测试时发生。
let mcpDiag = {};

const MCP_RISK_TEXT = { read: '只读', write: '可写', exec: '可执行' };

const MCP_PARSE_BADGE = {
  ready: '<span class="mcp-parse-badge ok">可导入</span>',
  duplicate: '<span class="mcp-parse-badge warn">已存在</span>',
  unsupported: '<span class="mcp-parse-badge warn">不支持</span>',
  invalid: '<span class="mcp-parse-badge bad">认不出</span>',
};

function mcpPatch(url, body) {
  return fetch(url, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }).then(async res => {
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    return res.json();
  });
}

/** 一行的状态：开启且有清单 = 可用；开启但没清单 = 待测试；关闭 = 关。
 *  有测试结论时以结论为准 —— 「这个服务要一串密钥」不该被说成「最近一次失败」，
 *  它不是一个故障，是还没走完的一步。 */
function mcpRowState(s) {
  if (!s.active) return { cls: 'off', text: '已关闭' };
  const d = mcpDiag[s.id];
  if (d) {
    if (d.level === 'ok') return { cls: 'ok', text: '可用' };
    if (d.level === 'attention') return { cls: 'warn', text: '待处理' };
    return { cls: 'err', text: '连不上' };
  }
  if (s.last_error) return { cls: 'err', text: '上次没成功' };
  if (s.tool_count === 0) return { cls: 'warn', text: '还没有工具清单' };
  return { cls: 'ok', text: '可用' };
}

/** 「密钥」那一格说什么。三种形态要说清，不然用户不知道自己去填什么。
 *  用户可见处一律叫「密钥」，不叫「凭据 / token / credential」——同一件事三种
 *  叫法，用户会以为是三个不同的东西。 */
function mcpCredText(s) {
  if (s.auth_type === 'none') return '无需密钥';
  if (s.auth_type === 'header') return s.has_headers ? '请求头已配' : '未配请求头';
  return s.has_credential ? '密钥已填' : '未填密钥';
}

const MCP_DIAG_LEVEL = { ok: 'ok', attention: 'warn', error: 'bad' };

/**
 * 测试结论块：一句话说清现在卡在哪、接下来该做什么。
 *
 * 按钮给什么由服务端决定（`action` / `available`），前端不自己判——
 * 同样是「返回了 401」，「没带密钥」和「带错了」要给的操作不一样，
 * 而判断依据在响应头里，前端根本看不到。
 */
function mcpDiagBlock(s) {
  const d = mcpDiag[s.id];
  if (!d) return '';
  const cls = MCP_DIAG_LEVEL[d.level] || 'warn';

  let act = '';
  if (d.action && d.action !== 'none' && d.action_label) {
    if (!d.available) {
      // 能力边界如实说。放一个点了没反应的按钮比不放更糟。
      act = '<span class="mcp-diag-soon">这个接法还没支持，暂时只能用别的服务</span>';
    } else if (d.action === 'fix_url' && !s.can_edit_url) {
      act = '<span class="mcp-diag-soon">地址由平台统一配置</span>';
    } else if (d.action === 'fix_command' && !s.can_edit_url) {
      act = '<span class="mcp-diag-soon">命令由平台统一配置</span>';
    } else {
      act = `<button type="button" class="btn-sm btn-primary mcp-diag-btn"
                    data-mcp="diag-act" data-id="${s.id}"
                    data-act="${escapeAttr(d.action)}">${escapeHtml(d.action_label)}</button>`;
    }
  }

  return `
    <div class="mcp-diag ${cls}">
      <div class="mcp-diag-title">${escapeHtml(d.title)}</div>
      ${d.detail ? `<div class="mcp-diag-detail">${escapeHtml(d.detail)}</div>` : ''}
      ${act ? `<div class="mcp-diag-act">${act}</div>` : ''}
    </div>`;
}

function mcpRender() {
  const list = $('#mcp-list');
  if (!list) return;

  // 顶部搜索：按名字 / 地址 / 命令过滤本地列表，不动服务端数据
  const kw = mcpSearchText.trim().toLowerCase();
  const shown = kw ? mcpServers.filter(s =>
    (s.alias + ' ' + s.display_name + ' ' + (s.url || '') + ' ' + (s.command_line || '')).toLowerCase().includes(kw)
  ) : mcpServers;

  if (!mcpServers.length) {
    list.innerHTML = '<div class="mcp-empty">还没有服务，用下面的表单或 MCP Hub 添加一个</div>';
    return;
  }
  if (!shown.length) {
    list.innerHTML = '<div class="mcp-empty">没有匹配的服务</div>';
    return;
  }

  list.innerHTML = shown.map(s => {
    const st = mcpRowState(s);
    const risk = MCP_RISK_TEXT[s.risk_level] || s.risk_level;
    const toolsLabel = s.tool_count
      ? `<button type="button" class="mcp-meta-btn" data-mcp="tools" data-id="${s.id}"
                 aria-expanded="${mcpToolsOpen[s.id] ? 'true' : 'false'}">${s.tool_count} 个工具</button>`
      : '<span>暂无工具</span>';
    // 状态文字必须在场：只靠那个小圆点表达状态，色弱用户与截图里都读不出来。
    const meta = `${st.text} · ${toolsLabel} · ${risk} · ${mcpCredText(s)}`;

    const editing = mcpEditingId === s.id;
    const credRow = editing && !mcpEditField ? `
      <div class="mcp-cred-edit">
        <input type="password" id="mcp-cred-${s.id}" maxlength="500" placeholder="粘贴密钥，或写 {secret:名字}" autocomplete="off">
        <button type="button" class="btn-sm btn-primary" data-mcp="save-cred" data-id="${s.id}">保存</button>
        <button type="button" class="btn-sm" data-mcp="cancel-cred" data-id="${s.id}">取消</button>
      </div>` : '';

    // 本地命令型没有地址，显示的是那行命令本身 —— 用户要核对的就是它
    const where = s.transport === 'stdio'
      ? (s.command_line || s.command || '（还没填命令）')
      : s.url;

    // 行内编辑地址 / 命令：替掉浏览器 prompt（弹窗里弹窗，且看不到原值上下文）
    const editField = editing && mcpEditField ? mcpEditField : null;
    const editRow = editField ? `
      <div class="mcp-inline-edit">
        <input type="text" id="mcp-edit-${s.id}" maxlength="2000" value="${escapeAttr(where)}"
               placeholder="${editField === 'url' ? 'https://...' : 'npx -y ...'}" autocomplete="off">
        <button type="button" class="btn-sm btn-primary" data-mcp="save-field" data-id="${s.id}">保存</button>
        <button type="button" class="btn-sm" data-mcp="cancel-cred" data-id="${s.id}">取消</button>
      </div>` : '';

    const toolsOpen = mcpToolsOpen[s.id] && s.tool_count;
    const toolsBlock = toolsOpen ? `
      <div class="mcp-tools">
        ${(s.tools || []).map(t => `
          <div class="mcp-tool">
            <span class="mcp-tool-name">${escapeHtml(t.name || '')}</span>
            <span class="mcp-tool-desc" title="${escapeAttr(t.description || '')}">${escapeHtml(t.description || '')}</span>
          </div>`).join('') || '<div class="mcp-tool mcp-tool-desc">（清单为空，点「测试」重新拉一次）</div>'}
      </div>` : '';

    return `
      <div class="mcp-row ${s.active ? '' : 'is-off'}" data-id="${s.id}">
        <div class="mcp-row-icon" aria-hidden="true">${escapeHtml((s.display_name || s.alias || 'M').slice(0, 1).toUpperCase())}</div>
        <div class="mcp-row-main">
          <div class="mcp-row-title">
            <span class="mcp-dot ${st.cls}" aria-hidden="true"></span>
            <span class="mcp-alias">${escapeHtml(s.alias)}</span>
            ${s.is_builtin ? '<span class="mcp-tag">内置</span>' : ''}
            ${editField ? '' : `<span class="mcp-meta">${meta}</span>`}
          </div>
          ${editField ? '' : `<div class="mcp-row-url" title="${escapeAttr(where)}">${escapeHtml(where)}</div>`}
          ${mcpDiagBlock(s)}
          ${s.last_error && !mcpDiag[s.id]
            ? `<div class="mcp-row-err">${escapeHtml(s.last_error)}</div>` : ''}
          ${toolsBlock}
          ${editRow}
          ${credRow}
        </div>
        <div class="mcp-row-ops">
          <button type="button" class="mcp-switch ${s.mine_enabled ? 'on' : ''}" data-mcp="toggle" data-id="${s.id}"
                  data-enabled="${s.mine_enabled ? '1' : '0'}" aria-pressed="${s.mine_enabled ? 'true' : 'false'}"
                  title="${s.mine_enabled ? '关闭' : '开启'}"><span></span></button>
          <button type="button" class="btn-sm mcp-op" data-mcp="test" data-id="${s.id}">测试</button>
          ${s.can_edit_url ?
            `<button type="button" class="btn-sm mcp-op" data-mcp="edit-field" data-id="${s.id}"
                     data-field="${s.transport === 'stdio' ? 'command' : 'url'}">改${s.transport === 'stdio' ? '命令' : '地址'}</button>` : ''}
          ${s.auth_type === 'none' ? '' :
            `<button type="button" class="btn-sm mcp-op" data-mcp="cred" data-id="${s.id}">密钥</button>`}
          ${s.can_delete ?
            `<button type="button" class="btn-sm mcp-op danger" data-mcp="del" data-id="${s.id}">删除</button>` : ''}
        </div>
      </div>`;
  }).join('');
}

async function mcpLoad() {
  try {
    const data = await API.get('/api/mcp/servers');
    mcpServers = data.servers || [];
    mcpRender();
  } catch (e) {
    mcpServers = [];
    const list = $('#mcp-list');
    if (list) list.innerHTML = `<div class="mcp-empty">加载失败：${escapeHtml(e.message || String(e))}</div>`;
  }
}

async function mcpAfter(promise, okText) {
  try {
    await promise;
    if (okText) showToast(okText, 'success');
    await mcpLoad();
  } catch (e) {
    showToast('操作失败：' + (e.message || e), 'error');
    await mcpLoad();
  }
}

async function mcpToggle(id) {
  const s = mcpServers.filter(x => x.id === id)[0];
  if (!s) return;
  const want = !s.mine_enabled;
  try {
    const res = await API.post(`/api/mcp/servers/${id}/toggle`, { enabled: want });
    // 开了但连不上要当场说清，否则用户以为已经可用。结论留在行里，不弹 toast。
    if (res && res.diagnosis) mcpDiag[id] = res.diagnosis;
    await mcpLoad();
  } catch (e) {
    showToast('切换失败：' + (e.message || e), 'error');
  }
}

async function mcpTest(id) {
  const btn = document.querySelector(`[data-mcp="test"][data-id="${id}"]`);
  if (btn) { btn.disabled = true; btn.textContent = '测试中'; }
  try {
    const res = await API.post(`/api/mcp/servers/${id}/test`, {});
    if (res && res.diagnosis) mcpDiag[id] = res.diagnosis;
    await mcpLoad();
  } catch (e) {
    // 网络层失败才用 toast：这时连「结论」都拿不到，行里没东西可显示
    showToast('测试没能完成：' + (e.message || e), 'error');
    if (btn) { btn.disabled = false; btn.textContent = '测试'; }
  }
}

/** 进入行内编辑态。地址 / 命令共用一套：点「改地址/改命令」或诊断里的动作按钮，
 *  都在这一行的输入框里就地改，不再弹浏览器 prompt（弹窗里再弹窗，且看不到上下文）。 */
function mcpStartEdit(id, field) {
  mcpEditingId = id;
  mcpEditField = field;
  mcpRender();
  const inp = document.getElementById('mcp-edit-' + id);
  if (inp) { inp.focus(); inp.select(); }
}

// 诊断按钮「检查地址 / 检查命令」也走行内编辑
function mcpFixUrl(id) { mcpStartEdit(id, 'url'); }
function mcpFixCommand(id) { mcpStartEdit(id, 'command'); }

/** 保存行内编辑。url 走 url 字段，command 走 command_line（服务端按 shell 规则拆）。 */
async function mcpSaveField(id) {
  const s = mcpServers.filter(x => x.id === id)[0];
  const inp = document.getElementById('mcp-edit-' + id);
  if (!s || !inp) return;
  const field = mcpEditField || 'url';
  const next = inp.value.trim();
  const current = field === 'url' ? (s.url || '') : (s.command_line || s.command || '');
  if (!next) { showToast('内容不能为空', 'error'); return; }
  if (next === current) { mcpEditingId = null; mcpEditField = null; mcpRender(); return; }
  const body = field === 'url' ? { url: next } : { command_line: next };
  try {
    const res = await mcpPatch(`/api/mcp/servers/${id}`, body);
    mcpEditingId = null;
    mcpEditField = null;
    if (res && res.diagnosis) mcpDiag[id] = res.diagnosis;
    showToast(field === 'url' ? '地址已更新' : '命令已更新', 'success');
    await mcpLoad();
  } catch (e) {
    showToast('保存失败：' + (e.message || e), 'error');
  }
}

async function mcpSaveCred(id) {
  const input = document.getElementById('mcp-cred-' + id);
  const token = input ? input.value.trim() : '';
  if (!token) { showToast('先粘贴密钥', 'error'); return; }
  mcpEditingId = null;
  try {
    await mcpPatch(`/api/mcp/servers/${id}`, { token });
    // 存完立刻测一次：填对了当场变「已连接」，填错了当场看到「被拒绝」
    const res = await API.post(`/api/mcp/servers/${id}/test`, {});
    if (res && res.diagnosis) mcpDiag[id] = res.diagnosis;
  } catch (e) {
    showToast('保存失败：' + (e.message || e), 'error');
  }
  await mcpLoad();
}

/* ===== 表单录入 ===== */

/** 一个框，填的是网址还是命令由内容自己说。
 *  判定只看开头：http(s):// 当网址，其余一律当命令。不做「看起来像路径就当命令」这类
 *  猜法 —— 猜错的后果是把一段网址当命令去执行。填错了也不会静默变成另一种：命令型
 *  只对管理员开放，普通用户会当场被拒。 */
function mcpIsUrlTarget(v) {
  return /^https?:\/\//i.test((v || '').trim());
}

async function mcpCreate() {
  const target = ($('#mcp-in-target').value || '').trim();
  const alias = ($('#mcp-in-alias').value || '').trim();
  const token = ($('#mcp-in-token').value || '').trim();
  const risk = $('#mcp-in-risk').value;
  const status = $('#mcp-create-status');
  const isCmd = !!target && !mcpIsUrlTarget(target);

  if (!target) {
    showToast('地址或命令要填一个', 'error');
    return;
  }
  if (!alias) {
    showToast('起个名字', 'error');
    return;
  }

  const btn = $('#mcp-btn-create');
  btn.disabled = true;
  if (status) status.textContent = isCmd ? '正在启动命令…' : '连接中…';

  // 命令型的身份写在命令本身（参数或环境变量）里，密钥这一格对它没有意义。
  // 悄悄忽略等于让用户以为填了生效，所以明说一句。
  if (isCmd && token) showToast('本地命令用不到密钥，这一格已忽略', 'error');

  try {
    const body = isCmd
      ? { alias, transport: 'stdio', command_line: target, risk_level: risk }
      : { alias, url: target, token, risk_level: risk };
    const res = await API.post('/api/mcp/servers', body);
    const id = res.server ? res.server.id : 0;
    // 加完立刻把结论挂到那一行上：新建的服务通常在最前面，光看清空的表单
    // 看不出「到底通没通、卡在哪一步」
    if (id && res.diagnosis) mcpDiag[id] = res.diagnosis;

    // 建成功了（哪怕连不上）就清空表单。留着会被再提交一次，然后报「已有同名」。
    ['#mcp-in-target', '#mcp-in-alias', '#mcp-in-token'].forEach(sel => {
      const el = $(sel);
      if (el) el.value = '';
    });
    if (status) status.textContent = '';
    await mcpLoad();

    if (id) {
      const row = document.querySelector(`.mcp-row[data-id="${id}"]`);
      // 列表可能很长，新加的那行在视口外；直接滚过去，省一次自己找
      if (row && row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
    }
  } catch (e) {
    showToast('添加失败：' + (e.message || e), 'error');
    if (status) status.textContent = '';
  } finally {
    btn.disabled = false;
  }
}

/* ===== 粘贴配置 ===== */

function mcpSetTab(tab) {
  mcpTab = tab === 'paste' ? 'paste' : 'form';
  document.querySelectorAll('[data-mcp-tab]').forEach(btn => {
    const on = btn.dataset.mcpTab === mcpTab;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  const form = $('#mcp-tab-form');
  const paste = $('#mcp-tab-paste');
  if (form) form.classList.toggle('hidden', mcpTab !== 'form');
  if (paste) paste.classList.toggle('hidden', mcpTab !== 'paste');
  if (mcpTab === 'paste') {
    const ta = $('#mcp-in-config');
    if (ta && !ta.value.trim()) ta.focus();
    // 切回来时如果文本还在但没解析过（比如上次解析失败），补一次
    if (ta && ta.value.trim() && !mcpParsed) mcpParseLater();
  }
}

function mcpParseLater() {
  clearTimeout(mcpParseTimer);
  mcpParseTimer = setTimeout(mcpParseNow, 450);
}

function mcpParseText() {
  const ta = $('#mcp-in-config');
  return ta ? ta.value : '';
}

async function mcpParseNow() {
  const out = $('#mcp-parse-out');
  const status = $('#mcp-parse-status');
  const text = mcpParseText();

  if (!text.trim()) {
    mcpParsed = null;
    if (out) { out.innerHTML = ''; out.classList.add('hidden'); }
    if (status) status.textContent = '';
    mcpUpdateImportBtn();
    return;
  }

  const seq = ++mcpParseSeq;
  if (status) status.textContent = '解析中…';
  try {
    const res = await API.post('/api/mcp/parse', { text });
    if (seq !== mcpParseSeq) return;   // 用户又改了，这份结果已经过期
    mcpParsed = res;
    mcpRenderParse();
  } catch (e) {
    if (seq !== mcpParseSeq) return;
    mcpParsed = null;
    const raw = String(e.message || e);
    // pydantic 的 422 里 detail 是数组，new Error 会把它变成 [object Object]
    const msg = raw.indexOf('[object') >= 0 ? '内容太长或格式不对' : raw;
    if (out) {
      out.innerHTML = `<div class="mcp-parse-empty">解析失败：${escapeHtml(msg)}</div>`;
      out.classList.remove('hidden');
    }
    if (status) status.textContent = '';
  }
  mcpUpdateImportBtn();
}

function mcpRenderParse() {
  const out = $('#mcp-parse-out');
  const status = $('#mcp-parse-status');
  if (!out) return;
  const r = mcpParsed;

  if (!r) {
    out.innerHTML = '';
    out.classList.add('hidden');
    return;
  }
  if (!r.ok) {
    out.innerHTML = `<div class="mcp-parse-empty">${escapeHtml(r.error || '解析失败')}</div>`;
    out.classList.remove('hidden');
    if (status) status.textContent = '';
    return;
  }

  const items = r.items || [];
  out.innerHTML = items.map(it => {
    const ready = it.status === 'ready';
    const badge = MCP_PARSE_BADGE[it.status] || '';
    // 徽章已经说了「有凭据 / 几个头」，这里只放需要读的话（原因或提醒），不重复一遍。
    // 长解释截断到一行：这个列表是拿来扫一眼决定勾哪条的，不是拿来读长文的。
    // 全文放 title，鼠标停一下能看到；扫描时不该被两条长句占掉半屏。
    const full = it.reason || it.warn || '';
    const note = full.length > 46 ? full.slice(0, 46) + '…' : full;
    const isCmd = it.transport === 'stdio';
    const where = isCmd
      ? [it.command || ''].concat(it.args || []).join(' ')
      : (it.url || '');
    return `
      <div class="mcp-parse-item ${ready ? '' : 'is-blocked'}">
        <input type="checkbox" id="mcp-pick-${it.index}" data-mcp-pick="${it.index}"
               ${ready ? 'checked' : 'disabled'}>
        <div class="mcp-parse-main">
          <div class="mcp-parse-head">
            <span class="mcp-parse-alias">${escapeHtml(it.alias || it.source || '（无名）')}</span>
            ${badge}
            ${isCmd ? '<span class="mcp-parse-badge">本地命令</span>' : ''}
            ${it.has_token ? '<span class="mcp-parse-badge">凭据</span>' : ''}
            ${it.header_count ? `<span class="mcp-parse-badge">${it.header_count} 头</span>` : ''}
            ${(it.env_keys || []).length ? `<span class="mcp-parse-badge">${it.env_keys.length} 环境变量</span>` : ''}
          </div>
          ${where ? `<div class="mcp-parse-url" title="${escapeAttr(where)}">${escapeHtml(where)}</div>` : ''}
          ${note ? `<div class="mcp-parse-note ${ready ? '' : 'is-bad'}" title="${escapeAttr(full)}">${escapeHtml(note)}</div>` : ''}
        </div>
      </div>`;
  }).join('');
  out.classList.remove('hidden');

  if (status) {
    const c = r.counts || {};
    status.textContent = `识别 ${c.total || 0} 条，可导入 ${c.ready || 0} 条`
      + (r.note ? `（${r.note}）` : '');
  }
  mcpUpdateImportBtn();
}

function mcpPickedIndices() {
  return Array.from(document.querySelectorAll('#mcp-parse-out input[data-mcp-pick]'))
    .filter(cb => cb.checked && !cb.disabled)
    .map(cb => Number(cb.dataset.mcpPick));
}

function mcpUpdateImportBtn() {
  const btn = $('#mcp-btn-import');
  if (!btn) return;
  const n = mcpPickedIndices().length;
  btn.disabled = mcpImporting || n === 0;
  btn.textContent = n > 0 ? `导入 ${n} 条` : '导入';
}

async function mcpImport() {
  const text = mcpParseText();
  const indices = mcpPickedIndices();
  const status = $('#mcp-parse-status');
  const enableEl = $('#mcp-import-enable');
  const riskEl = $('#mcp-import-risk');

  if (!text.trim() || !indices.length) return;

  mcpImporting = true;
  mcpUpdateImportBtn();
  if (status) status.textContent = '正在创建…';

  let imported = [];
  try {
    const res = await API.post('/api/mcp/import', {
      text,
      indices,
      risk_level: (riskEl && riskEl.value) || 'read',
      enable: !!(enableEl && enableEl.checked),
    });
    imported = res.imported || [];
    const skipped = res.skipped || [];
    if (skipped.length) {
      showToast(`导入 ${imported.length} 条，跳过 ${skipped.length} 条：${skipped[0].reason}`, 'error');
    } else {
      showToast(`已导入 ${imported.length} 条`, 'success');
    }

    // 清空输入：同一段配置留着会被再导一次，然后一堆「已存在」
    const ta = $('#mcp-in-config');
    if (ta) ta.value = '';
    mcpParsed = null;
    const out = $('#mcp-parse-out');
    if (out) { out.innerHTML = ''; out.classList.add('hidden'); }
    if (status) status.textContent = '';
  } catch (e) {
    showToast('导入失败：' + (e.message || e), 'error');
    if (status) status.textContent = '';
  } finally {
    mcpImporting = false;
    mcpUpdateImportBtn();
  }

  await mcpLoad();

  // 导入完立刻并行探活：让「到底能不能用」当场有答案。
  // 不放在服务端做，是因为一批里只要有一条死服务，整个请求就得等到它超时，
  // 而且用户看不到是哪一条在卡。
  if (enableEl && enableEl.checked && imported.length) {
    if (status) status.textContent = `正在测试 ${imported.length} 条连接…`;
    await Promise.all(imported.map(it =>
      API.post(`/api/mcp/servers/${it.id}/test`, {}).catch(() => null)
    ));
    if (status) status.textContent = '';
    await mcpLoad();
  }
}

/* ===== 事件 ===== */

function mcpBind() {
  const list = $('#mcp-list');
  if (list) {
    list.addEventListener('click', (ev) => {
      // evTarget：点到按钮里的文字节点时 target 是 Text，没有 closest
      const target = evTarget(ev);
      const el = target && target.closest('[data-mcp]');
      if (!el) return;
      const id = Number(el.dataset.id);
      const act = el.dataset.mcp;
      if (act === 'toggle') mcpToggle(id);
      if (act === 'test') mcpTest(id);
      if (act === 'tools') { mcpToolsOpen[id] = !mcpToolsOpen[id]; mcpRender(); }
      if (act === 'cred') {
        mcpEditField = null;
        mcpEditingId = (mcpEditingId === id ? null : id);
        mcpRender();
      }
      if (act === 'edit-field') mcpStartEdit(id, el.dataset.field);
      if (act === 'save-field') mcpSaveField(id);
      if (act === 'cancel-cred') { mcpEditingId = null; mcpEditField = null; mcpRender(); }
      if (act === 'save-cred') mcpSaveCred(id);
      if (act === 'diag-act') {
        // 下一步动作是服务端定的：前端只管照做
        const step = el.dataset.act;
        if (step === 'fill_token') {
          mcpEditingId = id;
          mcpEditField = null;
          mcpRender();
          const inp = document.getElementById('mcp-cred-' + id);
          if (inp) inp.focus();
        } else if (step === 'fix_url') {
          mcpFixUrl(id);
        } else if (step === 'fix_command') {
          mcpFixCommand(id);
        } else {
          // check_service / retry：都是「再试一次」
          mcpTest(id);
        }
      }
      if (act === 'del') {
        const s = mcpServers.filter(x => x.id === id)[0];
        if (s && confirm(`删除「${s.alias}」？`)) {
          mcpAfter(API.del(`/api/mcp/servers/${id}`), '已删除');
        }
      }
    });
    // 在凭据输入框里按回车等于保存
    list.addEventListener('keydown', (ev) => {
      if (ev.key !== 'Enter') return;
      const target = evTarget(ev);
      if (!target) return;
      const cred = target.closest('input[id^="mcp-cred-"]');
      if (cred) {
        ev.preventDefault();
        mcpSaveCred(Number(cred.id.replace('mcp-cred-', '')));
        return;
      }
      const edit = target.closest('input[id^="mcp-edit-"]');
      if (edit) {
        ev.preventDefault();
        mcpSaveField(Number(edit.id.replace('mcp-edit-', '')));
      }
    });
  }

  document.querySelectorAll('[data-mcp-tab]').forEach(btn => {
    btn.addEventListener('click', () => mcpSetTab(btn.dataset.mcpTab));
  });

  const ta = $('#mcp-in-config');
  if (ta) {
    ta.addEventListener('input', mcpParseLater);
    // Ctrl/Cmd + Enter 直接导，不用去够按钮
    ta.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey)) {
        ev.preventDefault();
        mcpImport();
      }
    });
  }

  const out = $('#mcp-parse-out');
  if (out) {
    // 点整行也能勾选（复选框本身除外）
    out.addEventListener('click', (ev) => {
      const target = evTarget(ev);
      if (!target) return;
      if (target.matches('input[data-mcp-pick]')) { mcpUpdateImportBtn(); return; }
      const item = target.closest('.mcp-parse-item');
      if (!item) return;
      const cb = item.querySelector('input[data-mcp-pick]');
      if (cb && !cb.disabled) {
        cb.checked = !cb.checked;
        mcpUpdateImportBtn();
      }
    });
  }

  const importBtn = $('#mcp-btn-import');
  if (importBtn) importBtn.addEventListener('click', mcpImport);

  const create = $('#mcp-btn-create');
  if (create) create.addEventListener('click', mcpCreate);

  // ===== 配置清单 =====
  const cfgOpen = $('#mcp-cfg-open');
  if (cfgOpen) cfgOpen.addEventListener('click', mcpCfgOpen);
  const cfgBack = $('#mcp-cfg-back');
  if (cfgBack) cfgBack.addEventListener('click', () => mcpCfgView(false));
  const cfgSave = $('#mcp-cfg-save');
  if (cfgSave) cfgSave.addEventListener('click', mcpCfgSave);
  const cfgCopy = $('#mcp-cfg-copy');
  if (cfgCopy) cfgCopy.addEventListener('click', mcpCfgCopy);

  const cfgText = $('#mcp-cfg-text');
  if (cfgText) {
    cfgText.addEventListener('input', () => mcpCfgNums(false));
    // 行号列和正文是两块，滚动必须跟着走，否则第 20 行往上就错位
    cfgText.addEventListener('scroll', mcpCfgSyncScroll);
    // Tab 键在 textarea 里默认是切焦点 —— 在一个「看起来像编辑器」的地方
    // 按 Tab 跳走，人会以为自己点错了
    cfgText.addEventListener('keydown', (ev) => {
      if (ev.key === 'Tab') {
        ev.preventDefault();
        // $ 返回 HTMLElement，但这里拿到的一定是 textarea；给 tsc 一个明确类型
        const ta = /** @type {HTMLTextAreaElement} */ (cfgText);
        const s = ta.selectionStart;
        const e = ta.selectionEnd;
        ta.value = ta.value.slice(0, s) + '  ' + ta.value.slice(e);
        ta.selectionStart = ta.selectionEnd = s + 2;
        mcpCfgNums(false);
      } else if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey)) {
        ev.preventDefault();
        mcpCfgSave();
      }
    });
  }

  // ===== 顶部工具条 =====
  const search = $('#mcp-search');
  if (search) search.addEventListener('input', () => {
    mcpSearchText = search.value || '';
    mcpRender();
  });

  const hubOpen = $('#mcp-hub-open');
  if (hubOpen) hubOpen.addEventListener('click', mcpHubOpen);
  const hubQ = $('#mcp-hub-q');
  if (hubQ) {
    let t = null;
    hubQ.addEventListener('input', () => {
      clearTimeout(t);
      t = setTimeout(mcpHubSearch, 300);
    });
    hubQ.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') { ev.preventDefault(); mcpHubSearch(); }
    });
  }
  const hubCat = $('#mcp-hub-cat');
  if (hubCat) hubCat.addEventListener('change', mcpHubSearch);
  const hubBack = $('#mcp-hub-back');
  if (hubBack) hubBack.addEventListener('click', () => mcpHubShowList(true));
  const hubCopy = $('#mcp-hub-copy');
  if (hubCopy) hubCopy.addEventListener('click', mcpHubCopyReadme);
  const hubList = $('#mcp-hub-list');
  if (hubList) hubList.addEventListener('click', (ev) => {
    const el = evTarget(ev) && evTarget(ev).closest('[data-hub-item]');
    if (el) mcpHubDetail(Number(el.dataset.hubItem));
  });
  // 图标代理也可能失败（外链已删/网络不通）：退回首字母，不留破图
  if (hubList) hubList.addEventListener('error', (ev) => {
    const img = evTarget(ev);
    if (img && img.tagName === 'IMG' && img.hasAttribute('data-fallback')) {
      img.replaceWith(document.createTextNode(img.dataset.fallback || '?'));
    }
  }, true);

  // ===== 个人密钥 =====
  const secOpen = $('#mcp-secret-open');
  if (secOpen) secOpen.addEventListener('click', mcpSecretOpen);
  const secSave = $('#mcp-secret-save');
  if (secSave) secSave.addEventListener('click', mcpSecretSave);
  const secValue = $('#mcp-secret-value');
  if (secValue) secValue.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') { ev.preventDefault(); mcpSecretSave(); }
  });
  const secList = $('#mcp-secret-list');
  if (secList) secList.addEventListener('click', (ev) => {
    const target = evTarget(ev);
    const del = target && target.closest('[data-secret-del]');
    if (del) { mcpSecretDelete(del.dataset.secretDel); return; }
    const edit = target && target.closest('[data-secret-edit]');
    if (edit) mcpSecretEdit(edit.dataset.secretEdit);
  });

  // ===== YAML 导入 / 导出 =====
  const yamlOpen = $('#mcp-yaml-open');
  if (yamlOpen) yamlOpen.addEventListener('click', () => { openModal('modal-mcp-yaml'); });
  const yamlExport = $('#mcp-yaml-export');
  if (yamlExport) yamlExport.addEventListener('click', mcpYamlExport);
  const yamlImport = $('#mcp-yaml-import');
  if (yamlImport) yamlImport.addEventListener('click', mcpYamlImport);
}

document.addEventListener('DOMContentLoaded', mcpBind);

/* ===== MCP 广场 / 个人密钥 / YAML ===== */

let mcpHubItems = [];
let mcpHubLoaded = false;

function mcpHubOpen() {
  openModal('modal-mcp-hub');
  mcpHubShowList(true);
  if (!mcpHubLoaded) mcpHubLoadCats();
}

async function mcpHubLoadCats() {
  try {
    const r = await API.get('/api/mcp/hub/categories');
    const sel = $('#mcp-hub-cat');
    if (sel && r.ok) {
      (r.items || []).forEach(c => {
        const o = document.createElement('option');
        o.value = c.name; o.textContent = c.name + ' (' + c.count + ')';
        sel.appendChild(o);
      });
    }
    mcpHubLoaded = true;
    mcpHubSearch();
  } catch (e) {
    const box = $('#mcp-hub-list');
    if (box) box.innerHTML = `<div class="mcp-empty">读取分类失败：${escapeHtml(e.message || String(e))}</div>`;
  }
}

async function mcpHubSearch() {
  const box = $('#mcp-hub-list');
  if (!box) return;
  const q = ($('#mcp-hub-q') || {}).value || '';
  const cat = ($('#mcp-hub-cat') || {}).value || '';
  box.innerHTML = '<div class="mcp-empty">搜索中…</div>';
  try {
    const r = await API.get(`/api/mcp/hub/search?q=${encodeURIComponent(q)}&category=${encodeURIComponent(cat)}`);
    const count = $('#mcp-hub-count');
    if (count) count.textContent = r.ok ? `共 ${r.total} 个` : '';
    if (!r.ok) { box.innerHTML = `<div class="mcp-empty">搜不到：${escapeHtml(r.error || '')}</div>`; return; }
    mcpHubItems = r.items || [];
    if (!mcpHubItems.length) { box.innerHTML = '<div class="mcp-empty">没有匹配的服务</div>'; return; }
    box.innerHTML = mcpHubItems.map(it => `
      <button type="button" class="mcp-hub-item" data-hub-item="${it.id}">
        <span class="mcp-hub-icon">${it.icon
          ? `<img src="/api/mcp/hub/icon/${it.id}" alt="" data-fallback="${escapeAttr(it.title.slice(0, 1))}">`
          : escapeHtml(it.title.slice(0, 1))}</span>
        <span class="mcp-hub-item-text">
          <span class="mcp-hub-item-title">${escapeHtml(it.title)}</span>
          <span class="mcp-hub-item-sum">${escapeHtml(it.summary)}</span>
          <span class="mcp-hub-item-cat">${(it.categories || []).map(escapeHtml).join(' · ')}</span>
        </span>
      </button>`).join('');
  } catch (e) {
    box.innerHTML = `<div class="mcp-empty">搜索失败：${escapeHtml(e.message || String(e))}</div>`;
  }
}

function mcpHubShowList(showList) {
  const list = $('#mcp-hub-list');
  const bar = document.querySelector('.mcp-hub-bar');
  const detail = $('#mcp-hub-detail');
  if (list) list.classList.toggle('hidden', !showList);
  if (bar) bar.classList.toggle('hidden', !showList);
  if (detail) detail.classList.toggle('hidden', showList);
}

async function mcpHubDetail(id) {
  const box = $('#mcp-hub-detail');
  if (!box) return;
  mcpHubShowList(false);
  const title = $('#mcp-hub-detail-title');
  if (title) title.textContent = '读取中…';
  const readme = $('#mcp-hub-readme');
  if (readme) readme.textContent = '';
  try {
    const r = await API.get(`/api/mcp/hub/detail/${id}`);
    if (!r.ok) {
      if (title) title.textContent = '读取失败';
      if (readme) readme.textContent = r.error || '';
      return;
    }
    if (title) title.textContent = r.title || r.name;
    if (readme) readme.textContent = r.readme || '（这个服务没有 README）';
    const link = /** @type {HTMLAnchorElement|null} */ ($('#mcp-hub-detail-link'));
    if (link) link.href = `https://cloud.tencent.com/developer/mcp/server/${id}`;
    box.dataset.readme = r.readme || '';
  } catch (e) {
    if (title) title.textContent = '读取失败';
    if (readme) readme.textContent = e.message || String(e);
  }
}

async function mcpHubCopyReadme() {
  const box = $('#mcp-hub-detail');
  const text = (box && box.dataset.readme) || '';
  if (!text) { showToast('还没有内容可复制', 'error'); return; }
  try {
    await navigator.clipboard.writeText(text);
    showToast('已复制，去「粘贴配置」导入', 'success');
  } catch (e) {
    showToast('复制失败，请手动选中', 'error');
  }
}

async function mcpSecretOpen() {
  // 个人密钥是独立设置项，不再作为 MCP 的子弹窗。
  if (typeof openSettingsHub === 'function') {
    openSettingsHub('secrets');
    await mcpSecretLoad();
    return;
  }
  openModal('modal-mcp-secret');
  await mcpSecretLoad();
}

async function mcpSecretLoad() {
  const box = $('#mcp-secret-list');
  if (!box) return;
  try {
    const r = await API.get('/api/mcp/secrets');
    const items = r.items || [];
    if (!items.length) { box.innerHTML = '<div class="mcp-empty">还没有个人密钥</div>'; return; }
    box.innerHTML = items.map(it => {
      const name = it.key_name || '';
      const pending = (it.status || 'filled') === 'pending' || !(r.secrets || {})[name];
      const val = pending ? '待填写' : escapeHtml((r.secrets || {})[name] || '');
      const note = [it.description, it.required_by ? '用于 ' + it.required_by : '']
        .filter(Boolean).join(' · ');
      return `
      <div class="mcp-secret-row${pending ? ' is-pending' : ''}">
        <span class="mcp-secret-name">${escapeHtml(name)}
          ${pending ? '<span class="mcp-secret-pending">待填写</span>' : ''}</span>
        <span class="mcp-secret-val">${val}</span>
        ${note ? `<span class="mcp-secret-note-line">${escapeHtml(note)}</span>` : ''}
        <span class="mcp-secret-actions">
          <button type="button" class="btn-sm" data-secret-edit="${escapeAttr(name)}">${pending ? '填写' : '修改'}</button>
          <button type="button" class="btn-sm mcp-op danger" data-secret-del="${escapeAttr(name)}">删除</button>
        </span>
      </div>`;
    }).join('');
  } catch (e) {
    box.innerHTML = `<div class="mcp-empty">加载失败：${escapeHtml(e.message || String(e))}</div>`;
  }
}

async function mcpSecretSave() {
  const name = (($('#mcp-secret-name') || {}).value || '').trim();
  const value = (($('#mcp-secret-value') || {}).value || '').trim();
  if (!name) { showToast('请填写密钥名字', 'error'); return; }
  try {
    const r = await API.post('/api/mcp/secrets', { key_name: name, value });
    if (r && r.unchanged) {
      showToast('未填写新值，已保留原密钥', 'success');
      return;
    }
    $('#mcp-secret-name').value = '';
    $('#mcp-secret-value').value = '';
    showToast(r && r.updated ? '已覆盖密钥' : '已保存', 'success');
    await mcpSecretLoad();
  } catch (e) {
    showToast('保存失败：' + (e.message || e), 'error');
  }
}

function mcpSecretEdit(name) {
  const nameEl = $('#mcp-secret-name');
  const valueEl = $('#mcp-secret-value');
  if (!nameEl || !valueEl) return;
  nameEl.value = name || '';
  valueEl.value = '';
  valueEl.focus();
  showToast('已填入名字；输入新值保存即可覆盖，留空则保留原值', 'info');
}

async function mcpSecretDelete(name) {
  const ok = typeof showConfirmDialog === 'function'
    ? await showConfirmDialog('删除个人密钥', `删除密钥「${name}」？引用它的 MCP 服务会失效。`, '删除')
    : false;
  if (!ok) return;
  try {
    await API.del(`/api/mcp/secrets/${encodeURIComponent(name)}`);
    await mcpSecretLoad();
  } catch (e) {
    showToast('删除失败：' + (e.message || e), 'error');
  }
}

async function mcpYamlExport() {
  const ta = $('#mcp-yaml-text');
  const status = $('#mcp-yaml-status');
  if (status) status.textContent = '导出中…';
  try {
    const r = await API.get('/api/mcp/export');
    if (ta) ta.value = r.yaml || '';
    if (status) status.textContent = `已导出 ${r.count} 条，含 ${(r.secrets_needed || []).length} 个待填密钥`;
    if (ta) { ta.focus(); ta.select(); }
  } catch (e) {
    if (status) status.textContent = '导出失败：' + (e.message || e);
  }
}

async function mcpYamlImport() {
  const ta = $('#mcp-yaml-text');
  const status = $('#mcp-yaml-status');
  const text = (ta || {}).value || '';
  if (!text.trim()) { showToast('先粘贴 YAML 内容', 'error'); return; }
  if (status) status.textContent = '导入中…';
  try {
    const r = await API.post('/api/mcp/import-yaml', { text, enable: true });
    if (!r.ok) { if (status) status.textContent = '导入失败：' + r.error; return; }
    const skipped = (r.skipped || []).length;
    const refs = (r.secrets_referenced || []).length;
    if (status) status.textContent = `导入 ${r.imported.length} 条${skipped ? '，跳过 ' + skipped + ' 条' : ''}${refs ? '，有 ' + refs + ' 个密钥引用待填' : ''}`;
    showToast('导入完成', 'success');
    await mcpLoad();
  } catch (e) {
    if (status) status.textContent = '导入失败：' + (e.message || e);
  }
}

/* ===== 配置清单 =====
 * 一份整段 JSON：读的时候从库里拼，存的时候跟库里对账（条目全量对齐、字段
 * 部分更新）。所以它同时是「导出」和「批量改」—— 「复制」就是导出，不再单开
 * 一个导出按钮。
 *
 * 密钥不在这份清单里。这是有意的，不是漏了：一旦它在里面，就得处理「显示成
 * 星号、保存时别把星号写回去」这套掩码回写，而那套东西出错的方式是静默把密钥
 * 改成 `***`。
 */

let mcpCfgLines = 0;   // 上次数行号时的行数，没变就不重画

function mcpCfgView(on) {
  const list = $('#mcp-view-list');
  const cfg = $('#mcp-view-config');
  if (list) list.classList.toggle('hidden', !!on);
  if (cfg) cfg.classList.toggle('hidden', !on);
}

function mcpCfgSyncScroll() {
  const ta = $('#mcp-cfg-text');
  const gut = $('#mcp-cfg-gutter');
  if (ta && gut) gut.scrollTop = ta.scrollTop;
}

/** 重画行号。行数没变时直接返回 —— 每敲一个字都重建一遍字符串太浪费，
 *  而且滚动位置会被顺带重置。 */
function mcpCfgNums(force) {
  const ta = $('#mcp-cfg-text');
  const gut = $('#mcp-cfg-gutter');
  if (!ta || !gut) return;
  const n = (ta.value.match(/\n/g) || []).length + 1;
  if (!force && n === mcpCfgLines) { mcpCfgSyncScroll(); return; }
  mcpCfgLines = n;
  const arr = new Array(n);
  for (let i = 1; i <= n; i++) arr[i - 1] = i;
  gut.textContent = arr.join('\n');
  mcpCfgSyncScroll();
}

function mcpCfgStatus(text, kind) {
  const el = $('#mcp-cfg-status');
  if (!el) return;
  el.className = 'mcp-cfg-status' + (kind ? ' ' + kind : '');
  el.textContent = text || '';
}

async function mcpCfgOpen() {
  mcpCfgView(true);
  mcpCfgStatus('读取中…');
  try {
    const res = await API.get('/api/mcp/config');
    const ta = $('#mcp-cfg-text');
    if (ta) {
      // 空清单给一副骨架：进来就能往下写，不用先猜格式
      ta.value = res.count ? res.text : '{\n  "mcpServers": {}\n}';
      ta.scrollTop = 0;
    }
    mcpCfgNums(true);
    if (res.count) {
      const ro = res.readonly ? `，其中 ${res.readonly} 个是平台内置（只读）` : '';
      mcpCfgStatus(`共 ${res.count} 个服务${ro}`);
    } else {
      mcpCfgStatus('还没有服务');
    }
  } catch (e) {
    mcpCfgStatus('读取失败：' + (e.message || e), 'bad');
  }
}

/** 保存：先预演再真写。删除不可逆，所以「要删哪几条」必须先摆出来给人看。 */
async function mcpCfgSave() {
  const ta = $('#mcp-cfg-text');
  const btn = $('#mcp-cfg-save');
  const text = ta ? ta.value : '';
  if (!text.trim()) { showToast('清单是空的', 'error'); return; }

  btn.disabled = true;
  mcpCfgStatus('检查中…');
  try {
    const plan = await API.put('/api/mcp/config', { text, dry_run: true });

    const gone = plan.removed || [];
    if (gone.length) {
      const names = gone.map(r => r.display_name || r.alias).join('、');
      if (!confirm(`清单里没有这几个服务，保存会把它们删掉：\n\n${names}\n\n继续吗？`)) {
        mcpCfgStatus('已取消，什么都没改');
        return;
      }
    }

    mcpCfgStatus('保存中…');
    const res = await API.put('/api/mcp/config', { text, dry_run: false });

    const bits = [];
    if ((res.added || []).length) bits.push(`新增 ${res.added.length} 个`);
    if ((res.updated || []).length) bits.push(`修改 ${res.updated.length} 个`);
    if ((res.removed || []).length) bits.push(`删除 ${res.removed.length} 个`);

    if (res.servers) { mcpServers = res.servers; mcpRender(); }

    // 改过地址/命令的那些，旧工具清单已经作废；这里补测一遍把新的拉回来。
    // 不 await：探活可能各要几秒，用户不该为此等着。
    const touched = res.touched || [];
    touched.forEach(id => { delete mcpDiag[id]; });
    touched.forEach(id => {
      API.post(`/api/mcp/servers/${id}/test`, {})
        .then(r => { if (r && r.diagnosis) { mcpDiag[id] = r.diagnosis; mcpRender(); } })
        .catch(() => {});
    });

    // 存完回读一次：别名清洗、字段顺序这些由服务端说了算，用户看到的
    // 应该就是库里那份，而不是自己刚敲的那份
    const fresh = await API.get('/api/mcp/config');
    if (ta) { ta.value = fresh.count ? fresh.text : '{\n  "mcpServers": {}\n}'; }
    mcpCfgNums(true);

    if (!bits.length) {
      mcpCfgStatus('没有改动');
    } else {
      mcpCfgStatus('已保存：' + bits.join('、') + (touched.length ? '，正在确认连通…' : ''), 'ok');
    }
  } catch (e) {
    mcpCfgStatus('没有保存：' + (e.message || e), 'bad');
  } finally {
    btn.disabled = false;
  }
}

function mcpCfgCopy() {
  const ta = $('#mcp-cfg-text');
  const text = ta ? ta.value : '';
  const done = () => showToast('已复制', 'success');
  const fallback = () => {
    try {
      const tmp = document.createElement('textarea');
      tmp.value = text;
      tmp.style.cssText = 'position:fixed;top:-9999px;opacity:0';
      document.body.appendChild(tmp);
      tmp.select();
      document.execCommand('copy');
      document.body.removeChild(tmp);
      done();
    } catch (err) {
      showToast('复制失败，请手动选择文本', 'error');
    }
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else {
    fallback();
  }
}
