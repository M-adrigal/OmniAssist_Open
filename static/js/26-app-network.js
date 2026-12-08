/* 26-app-network.js — 设置 · 应用联网白名单（管理员）
 *
 * 生成应用跑在同源 iframe 里，CSP 默认只允许 connect-src 'self'。
 * 这里只维护域名名单；保存后服务端下一次响应会把它拼进 CSP。
 */
let _appNetSaving = false;

async function appNetworkLoad() {
  const ta = $('#appnet-domains');
  const scopesTa = $('#appnet-scopes');
  const status = $('#appnet-status');
  if (!ta) return;
  if (status) status.textContent = '';
  try {
    const [r, sr, ar] = await Promise.all([
      API.get('/api/apps/net/allowlist'),
      API.get('/api/apps/net/scopes'),
      API.get('/api/apps/net/apps'),
    ]);
    ta.value = (r.domains || []).join('\n');
    const appsTa = $('#appnet-apps');
    if (appsTa) {
      appsTa.value = Object.entries(ar.apps || {}).map(([app, domains]) =>
        `${app}: ${(domains || []).join(', ')}`).join('\n');
    }
    if (scopesTa) {
      scopesTa.value = Object.entries(sr.scopes || {}).map(([d, names]) =>
        `${d}: ${(names || []).join(', ')}`).join('\n');
    }
  } catch (e) {
    if (status) status.textContent = '加载失败: ' + e.message;
  }
  appNetworkLoadEgress();
}

function appNetworkParseApps(text) {
  const out = {};
  String(text || '').split('\n').forEach(line => {
    const s = line.trim();
    if (!s || s.startsWith('#')) return;
    const i = s.indexOf(':');
    if (i < 0) throw new Error('app 白名单格式应为 app: 域名1, 域名2');
    const app = s.slice(0, i).trim();
    const domains = s.slice(i + 1).split(',').map(x => x.trim()).filter(Boolean);
    if (app) out[app] = domains;
  });
  return out;
}

function appNetworkParseScopes(text) {
  const out = {};
  String(text || '').split('\n').forEach(line => {
    const s = line.trim();
    if (!s || s.startsWith('#')) return;
    const i = s.indexOf(':');
    if (i < 0) throw new Error('作用域格式应为 域名: 密钥1, 密钥2');
    const domain = s.slice(0, i).trim();
    const names = s.slice(i + 1).split(',').map(x => x.trim()).filter(Boolean);
    if (!domain) return;
    out[domain] = names;
  });
  return out;
}

async function appNetworkSave() {
  const ta = $('#appnet-domains');
  const status = $('#appnet-status');
  if (!ta || _appNetSaving) return;
  const domains = ta.value.split('\n').map(x => x.trim()).filter(Boolean);
  _appNetSaving = true;
  if (status) status.textContent = '保存中…';
  try {
    const r = await API.put('/api/apps/net/allowlist', { domains });
    ta.value = (r.domains || []).join('\n');
    const scopesTa = $('#appnet-scopes');
    if (scopesTa) {
      const scopes = appNetworkParseScopes(scopesTa.value);
      const sr = await API.put('/api/apps/net/scopes', { scopes });
      scopesTa.value = Object.entries(sr.scopes || {}).map(([d, names]) =>
        `${d}: ${(names || []).join(', ')}`).join('\n');
    }
    const appsTa = $('#appnet-apps');
    if (appsTa) {
      const apps = appNetworkParseApps(appsTa.value);
      const ar = await API.put('/api/apps/net/apps', { apps });
      appsTa.value = Object.entries(ar.apps || {}).map(([a, domains]) =>
        `${a}: ${(domains || []).join(', ')}`).join('\n');
    }
    if (status) status.textContent = '已保存。重新打开应用预览后生效。';
    showToast('应用联网白名单已保存', 'success');
  } catch (e) {
    if (status) status.textContent = '保存失败: ' + e.message;
    showToast('保存失败: ' + e.message, 'error');
  } finally {
    _appNetSaving = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const btn = $('#appnet-save');
  if (btn) btn.addEventListener('click', appNetworkSave);
  const ebtn = $('#appnet-egress-refresh');
  if (ebtn) ebtn.addEventListener('click', appNetworkLoadEgress);
});


async function appNetworkLoadEgress() {
  const box = $('#appnet-egress-list');
  const quotaEl = $('#appnet-egress-quota');
  if (!box) return;
  try {
    const r = await API.get('/api/apps/net/egress');
    const q = r.quota || {};
    if (quotaEl) quotaEl.textContent = `配额 ${q.limit || 0}/${q.window || 0}s`;
    const rows = (r.audit || []).slice(-20).reverse();
    if (!rows.length) { box.innerHTML = '<div class="mcp-empty">还没有出口请求</div>'; return; }
    box.innerHTML = rows.map(x => {
      const time = new Date((x.ts || 0) * 1000).toLocaleTimeString();
      const ok = x.allowed ? 'ok' : 'bad';
      return `<div class="appnet-egress-row ${ok}">
        <span>${escapeHtml(time)}</span>
        <span>${escapeHtml(x.user || '-')}</span>
        <span class="appnet-egress-target">${escapeHtml(x.target || '-')}</span>
        <span>${x.allowed ? '放行' : '拒绝'}</span>
        <span>${escapeHtml(x.reason || '')}</span>
      </div>`;
    }).join('');
  } catch (e) {
    box.innerHTML = `<div class="mcp-empty">加载失败：${escapeHtml(e.message || e)}</div>`;
  }
}
