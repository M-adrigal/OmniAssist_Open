/* 13b-skill-hub.js — 技能市场（SkillHub）
 *
 * 入口：技能弹窗 →「技能市场」tab（07-skills.js::switchSkillTab('hub')）。
 * 数据来自服务端 /api/skills/hub/*（server/skill_hub.py 负责抓取与缓存），
 * 前端不直连 skillhub.cn —— 既避免 CSP/跨域，也不把第三方接口地址写进页面。
 *
 * 安装走与「上传技能」完全相同的校验链路（server/skill_install.py）：
 *   installed / needs_confirm（P1 展示清单，确认后带 acknowledge 重试）/ P0 拦截。
 * 付费技能（labels.pricing_type）后端直接拒绝，前端按钮置灰并说明原因。
 *
 * ⚠️ 与其它 js 共享全局作用域；新增顶层符号前先跑 tests/check_static.py。
 */

const HUB_PAGE_SIZE = 20;

const _hubState = {
  q: '', sort: 'score', cat: '', page: 0, total: 0,
  items: [], loading: false, inited: false, catsLoaded: false,
  detail: null, // 当前详情（安装按钮用）
};

function _hubEl(id) { return document.getElementById(id); }

/** 统一的请求封装：把后端 detail 对象拆成可展示的 Error（带 code / findings）。 */
async function skillHubFetch(url, opts) {
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch (e) { /* 非 JSON 错误页 */ }
  if (!res.ok) {
    const d = (data && data.detail) || {};
    const msg = typeof d === 'string' ? d : (d.message || res.statusText || ('HTTP ' + res.status));
    throw Object.assign(new Error(msg), {
      code: (d && d.code) || ('http_' + res.status),
      findings: (d && d.findings) || [],
      status: res.status,
    });
  }
  return data;
}

function skillHubOpen() {
  const panel = _hubEl('skill-hub-panel');
  if (!panel) return;
  panel.classList.remove('hidden');
  if (!_hubState.inited) {
    _hubState.inited = true;
    skillHubBind();
  }
  if (!_hubState.catsLoaded) skillHubLoadCategories();
  if (!_hubState.items.length && !_hubState.loading) skillHubSearch(true);
}

function skillHubBind() {
  const go = _hubEl('skill-hub-go');
  if (go) go.addEventListener('click', () => skillHubSearch(true));
  const q = _hubEl('skill-hub-q');
  if (q) {
    q.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') { ev.preventDefault(); skillHubSearch(true); }
    });
  }
  const sort = _hubEl('skill-hub-sort');
  if (sort) sort.addEventListener('change', () => skillHubSearch(true));
  const cat = _hubEl('skill-hub-cat');
  if (cat) cat.addEventListener('change', () => skillHubSearch(true));
  const more = _hubEl('skill-hub-more');
  if (more) more.addEventListener('click', () => skillHubSearch(false));

  const list = _hubEl('skill-hub-list');
  if (list) {
    list.addEventListener('click', (ev) => {
      const t = /** @type {HTMLElement} */ (ev.target);
      const detailBtn = t.closest('[data-hub-detail]');
      if (detailBtn) {
        skillHubDetail(detailBtn.dataset.slug, detailBtn.dataset.ns || '');
        return;
      }
      const installBtn = t.closest('[data-hub-install]');
      if (installBtn) {
        skillHubInstall(installBtn.dataset.slug, installBtn.dataset.ns || '', installBtn);
        return;
      }
      const card = t.closest('.skill-hub-card');
      if (card) skillHubDetail(card.dataset.slug, card.dataset.ns || '');
    });
    list.addEventListener('error', (ev) => {
      const img = /** @type {HTMLImageElement} */ (ev.target);
      if (img && img.tagName === 'IMG') {
        img.style.visibility = 'hidden';
        const host = img.closest('.skill-hub-icon');
        if (host) host.textContent = 'S';
      }
    }, true);
  }

  const closeDetail = _hubEl('btn-skill-hub-detail-close');
  if (closeDetail) closeDetail.addEventListener('click', () => closeModal('modal-skill-hub-detail'));
  const installDetail = _hubEl('btn-skill-hub-detail-install');
  if (installDetail) {
    installDetail.addEventListener('click', () => {
      const d = _hubState.detail;
      if (d) skillHubInstall(d.slug, d.namespace, installDetail);
    });
  }
}

async function skillHubLoadCategories() {
  try {
    const r = await skillHubFetch('/api/skills/hub/categories');
    const sel = _hubEl('skill-hub-cat');
    if (!sel) return;
    (r.items || []).forEach((c) => {
      const opt = document.createElement('option');
      opt.value = c.key;
      opt.textContent = c.name;
      sel.appendChild(opt);
    });
    _hubState.catsLoaded = true;
  } catch (e) {
    // 分类拉不到不影响搜索（默认全部分类）
  }
}

function _hubFmt(n) {
  const v = Number(n) || 0;
  if (v >= 100000000) return (v / 100000000).toFixed(1).replace(/\.0$/, '') + '亿';
  if (v >= 10000) return (v / 10000).toFixed(1).replace(/\.0$/, '') + '万';
  return String(v);
}

async function skillHubSearch(reset) {
  // 同一时刻只跑一个请求：切 tab 会先自动搜一次，用户再点搜索/加载更多时
  // 直接等那一份结果，而不是因为 loading 就静默返回（否则列表会空白）。
  if (_hubState.loading) {
    if (_hubState.pending) await _hubState.pending;
    return;
  }
  _hubState.loading = true;
  _hubState.pending = _hubSearchRun(reset);
  try {
    await _hubState.pending;
  } finally {
    _hubState.loading = false;
    _hubState.pending = null;
  }
}

async function _hubSearchRun(reset) {
  const status = _hubEl('skill-hub-status');
  if (reset) {
    _hubState.page = 0;
    _hubState.items = [];
    _hubState.total = 0;
    _hubState.q = ((_hubEl('skill-hub-q') || {}).value || '').trim();
    _hubState.sort = (_hubEl('skill-hub-sort') || {}).value || 'score';
    _hubState.cat = (_hubEl('skill-hub-cat') || {}).value || '';
  }
  const nextPage = _hubState.page + 1;
  if (status) status.textContent = '正在从 SkillHub 读取…';
  try {
    const url = `/api/skills/hub/search?q=${encodeURIComponent(_hubState.q)}`
      + `&category=${encodeURIComponent(_hubState.cat)}`
      + `&sort=${encodeURIComponent(_hubState.sort)}`
      + `&page=${nextPage}&page_size=${HUB_PAGE_SIZE}`;
    const r = await skillHubFetch(url);
    _hubState.page = nextPage;
    _hubState.total = Number(r.total || 0);
    _hubState.items = reset ? (r.items || []) : _hubState.items.concat(r.items || []);
    if (status) {
      status.textContent = _hubState.total
        ? `共 ${_hubFmt(_hubState.total)} 个技能 · 已显示 ${_hubState.items.length} 个`
        : '没有找到匹配的技能，换个关键词或分类试试';
    }
  } catch (e) {
    if (status) status.textContent = `读取失败：${e.message}`;
    if (reset) _hubState.items = [];
  }
  skillHubRender();
}

function _hubCardHtml(it) {
  const icon = it.icon
    ? `<img src="/api/skills/hub/icon?slug=${encodeURIComponent(it.slug)}&namespace=${encodeURIComponent(it.namespace || '')}" alt="" loading="lazy">`
    : escapeHtml((it.name || 'S').slice(0, 1));
  const tags = [];
  if (it.installed) tags.push('<span class="hub-tag ok">已安装</span>');
  if (it.paid) tags.push('<span class="hub-tag paid">付费</span>');
  if (it.requires_api_key) tags.push('<span class="hub-tag key">需 API Key</span>');
  if (it.verified) tags.push('<span class="hub-tag verified">已认证</span>');
  const desc = it.description || '';
  return `
    <div class="skill-hub-card" data-slug="${escapeAttr(it.slug)}" data-ns="${escapeAttr(it.namespace || '')}">
      <div class="skill-hub-card-head">
        <span class="skill-hub-icon">${icon}</span>
        <span class="skill-hub-titlebox">
          <span class="skill-hub-name">${escapeHtml(it.name || it.slug)}</span>
          <span class="skill-hub-pub">${escapeHtml(it.canonical || '')}${it.publisher ? ' · ' + escapeHtml(it.publisher) : ''}</span>
        </span>
      </div>
      <p class="skill-hub-desc">${escapeHtml(desc.length > 140 ? desc.slice(0, 140) + '…' : desc)}</p>
      <div class="skill-hub-meta">
        ${it.version ? `<span>v${escapeHtml(it.version)}</span>` : ''}
        <span>↓ ${_hubFmt(it.downloads)}</span>
        <span>★ ${_hubFmt(it.stars)}</span>
        ${tags.join('')}
      </div>
      <div class="skill-hub-actions">
        <button type="button" class="btn-sm" data-hub-detail="1"
                data-slug="${escapeAttr(it.slug)}" data-ns="${escapeAttr(it.namespace || '')}">详情</button>
        <button type="button" class="btn-sm btn-accent" data-hub-install="1"
                data-slug="${escapeAttr(it.slug)}" data-ns="${escapeAttr(it.namespace || '')}"
                ${it.installed ? 'disabled' : ''}>${it.installed ? '已安装' : (it.paid ? '付费不可装' : '安装')}</button>
      </div>
    </div>`;
}

function skillHubRender() {
  const list = _hubEl('skill-hub-list');
  if (!list) return;
  if (!_hubState.items.length) {
    list.innerHTML = '';
  } else {
    list.innerHTML = _hubState.items.map(_hubCardHtml).join('');
  }
  const more = _hubEl('skill-hub-more');
  if (more) {
    const hasMore = _hubState.items.length < _hubState.total;
    more.classList.toggle('hidden', !hasMore);
  }
}

async function skillHubDetail(slug, ns) {
  openModal('modal-skill-hub-detail');
  const title = _hubEl('skill-hub-detail-title');
  const body = _hubEl('skill-hub-detail-body');
  const install = _hubEl('btn-skill-hub-detail-install');
  if (title) title.textContent = '技能详情';
  if (body) body.innerHTML = '<p class="loading-text">加载中…</p>';
  if (install) { install.disabled = true; install.textContent = '安装到用户技能'; }
  try {
    const d = await skillHubFetch(`/api/skills/hub/detail?slug=${encodeURIComponent(slug)}&namespace=${encodeURIComponent(ns || '')}`);
    _hubState.detail = d;
    if (title) title.textContent = d.name || d.slug;
    if (body) body.innerHTML = _hubDetailHtml(d);
    if (install) {
      install.disabled = !!d.paid;
      install.textContent = d.paid ? '付费技能不可安装' : '安装到用户技能';
      install.dataset.disabledReason = d.paid
        ? '这是付费技能，平台没有完成支付流程，不能直接安装'
        : '';
    }
  } catch (e) {
    if (body) body.innerHTML = `<p class="loading-text" style="color:var(--danger);">读取失败：${escapeHtml(e.message)}</p>`;
  }
}

function _hubDetailHtml(d) {
  const sec = (d.security || []).map(r =>
    `<li><b>${escapeHtml(r.vendor)}</b>：${escapeHtml(r.text || r.status || '—')}</li>`).join('');
  const files = (d.files || []).slice(0, 12).map(f =>
    `<li><code>${escapeHtml(f.path)}</code> <span class="hub-size">${_hubFmtSize(f.size)}</span></li>`).join('');
  const pageUrl = `https://skillhub.cn/skills/${encodeURIComponent(d.namespace || '')}/${encodeURIComponent(d.slug || '')}`;
  return `
    <div class="hub-detail">
      <p class="hub-detail-canonical">${escapeHtml(d.canonical || '')}${d.publisher ? ' · ' + escapeHtml(d.publisher) : ''}</p>
      <div class="hub-detail-meta">
        ${d.version ? `<span>版本 v${escapeHtml(d.version)}</span>` : ''}
        <span>下载 ${_hubFmt(d.downloads)}</span>
        <span>收藏 ${_hubFmt(d.stars)}</span>
        ${d.paid ? '<span class="hub-tag paid">付费</span>' : ''}
        ${d.requires_api_key ? '<span class="hub-tag key">需 API Key</span>' : ''}
        ${d.verified ? '<span class="hub-tag verified">已认证</span>' : ''}
      </div>
      <p class="hub-detail-desc">${escapeHtml(d.description || '（没有简介）')}</p>
      ${sec ? `<h4>安全报告</h4><ul class="hub-detail-list">${sec}</ul>` : ''}
      <h4>文件（${d.files_count || 0} 个）</h4>
      <ul class="hub-detail-list hub-file-list">${files || '<li>（列表不可用）</li>'}</ul>
      ${(d.files_count || 0) > 12 ? `<p class="hub-detail-more">另有 ${d.files_count - 12} 个文件未显示</p>` : ''}
      <p class="hub-detail-src">
        来源：<a href="${escapeAttr(pageUrl)}" target="_blank" rel="noopener noreferrer">在 SkillHub 打开</a>
      </p>
    </div>`;
}

function _hubFmtSize(n) {
  const v = Number(n) || 0;
  if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + 'MB';
  if (v >= 1024) return Math.round(v / 1024) + 'KB';
  return v + 'B';
}

async function skillHubInstall(slug, ns, btn) {
  if (btn && btn.disabled) return;
  const oldText = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '安装中…'; }
  try {
    let r = await skillHubFetch('/api/skills/hub/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slug, namespace: ns || '' }),
    });
    if (r.status === 'needs_confirm') {
      const findings = (r.scan && r.scan.findings) || [];
      const lines = findings.slice(0, 6).map(f =>
        `· ${f.message}${f.file ? `（${f.file}${f.line ? ':' + f.line : ''}）` : ''}`).join('\n');
      const ok = await showConfirmDialog(
        '这个技能需要敏感能力',
        `${(r.scan && r.scan.summary) || '技能包含敏感操作。'}\n\n${lines}\n\n确认后才会安装，运行时仍会逐次审批。`,
        '确认安装'
      );
      if (!ok) {
        if (btn) { btn.disabled = false; btn.textContent = oldText; }
        return;
      }
      r = await skillHubFetch('/api/skills/hub/install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slug, namespace: ns || '', acknowledge: true }),
      });
    }
    if (r.status === 'installed') {
      showToast(`已安装「${r.name}」，可在「用户技能」里查看`, 'success');
      // 用户技能列表与广场的「已安装」标记都刷新
      if (typeof loadSkills === 'function') loadSkills();
      _hubState.items.forEach(it => {
        if (it.slug === slug && (it.namespace || '') === (ns || '')) it.installed = true;
      });
      skillHubRender();
      closeModal('modal-skill-hub-detail');
    }
  } catch (e) {
    if (e.code === 'blocked') {
      const lines = (e.findings || []).slice(0, 6).map(f => `· ${f.message}`).join('\n');
      showToast(`已阻止安装：${e.message}`, 'error');
      if (lines) {
        await showConfirmDialog('该技能包含高风险操作', `${e.message}\n\n${lines}`, '知道了');
      }
    } else if (e.code === 'paid') {
      showToast(e.message, 'warning');
    } else {
      showToast(`安装失败：${e.message}`, 'error');
    }
    if (btn) { btn.disabled = false; btn.textContent = oldText; }
  }
}
