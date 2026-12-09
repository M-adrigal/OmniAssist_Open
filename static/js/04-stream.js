/* 04-stream.js
 * 流式对话渲染：流容器、工具摘要、产出文件预览、审批卡片、搜索区、思考区、SSE 读取
 *
 * 由 static/app.js 拆分而来（原第 1314-2011 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
let abortController = null;

function createAssistantContainer() {
  const container = getActiveContainer().element;
  const welcome = container.querySelector('.welcome-message');
  if (welcome) welcome.remove();

  const div = document.createElement('div');
  div.className = 'message assistant';
  div.innerHTML = `
    <div class="avatar">AI</div>
    <div class="message-body">
      <div class="think-area hidden">
        <div class="think-header">
          <span class="think-status">思考中</span>
          <span class="think-time"></span>
          <span class="think-toggle">▸</span>
        </div>
        <div class="think-content"><div class="think-steps"></div></div>
      </div>
      <div class="tool-summary hidden"></div>
      <div class="stream-status hidden"></div>
      <div class="answer-area streaming-cursor"></div>
      <div class="human-action-slot"></div>
      <div class="assistant-images hidden"></div>
      <div class="output-files hidden"></div>
    </div>
  `;
  container.appendChild(div);
  scrollToBottom();

  const stream = {
    container: div,
    // 一行「当前在干什么」的状态提示（后端 status 事件）。普通进度提示在正文
    // 开始输出后自动收起；带 warn 的（异常/提前结束/重试）会一直留着。
    statusEl: div.querySelector('.stream-status'),
    thinkEl: div.querySelector('.think-area'),
    thinkContentEl: div.querySelector('.think-content'),
    thinkStepsEl: div.querySelector('.think-steps'),
    thinkHeaderEl: div.querySelector('.think-header'),
    thinkStatusEl: div.querySelector('.think-status'),
    thinkTimeEl: div.querySelector('.think-time'),
    thinkToggleEl: div.querySelector('.think-toggle'),
    thinkStartTime: null,
    thinkDone: false,
    thinkSteps: 0,
    reactSteps: [],
    currentStep: null,
    currentIteration: 0,
    _reactPaintTimer: null,
    thinkPaintAt: 0,
    toolSummaryEl: div.querySelector('.tool-summary'),
    answerEl: div.querySelector('.answer-area'),
    imagesEl: div.querySelector('.assistant-images'),
    outputFilesEl: div.querySelector('.output-files'),
    answerContent: '',
    hasImages: false,
    tools: [],
    hasTools: false,
  };

  stream.thinkHeaderEl.addEventListener('click', () => {
    const content = stream.thinkContentEl;
    const isHidden = content.classList.toggle('collapsed');
    stream.thinkToggleEl.textContent = isHidden ? '▸' : '▾';
  });

  if (thinkShowsContent()) {
    // 先只计时，不提前露出空白轨迹；第一段思考/第一个工具到了再显示
    stream.thinkStartTime = Date.now();
  }

  // 保存 stream 引用到 session 容器，以便切换时保持状态
  const sid = state.currentSessionId || '__default__';
  if (state.sessionContainers[sid]) {
    state.sessionContainers[sid].stream = stream;
  }

  return stream;
}

function renderToolSummary(stream, tools) {
  if (!tools || tools.length === 0) return;
  stream.hasTools = true;
  stream.tools = tools;

  // 实时思考区已经按「工具一行」展示过；这里仍渲染一份紧凑摘要供回归/无障碍
  // 使用，但视觉上隐藏，避免同一次工具调用出现两套列表。
  const hideSummary = !!(stream.thinkStepsEl && stream.thinkStepsEl.children.length > 0);

  const errorCount = tools.filter(t => t.error).length;
  const errorBadge = errorCount > 0 ? ` <span class="tool-error-badge">${errorCount} 个错误</span>` : '';

  stream.toolSummaryEl.innerHTML = `
    <div class="tool-summary-header">
      <span class="tool-summary-title">工具调用 (${tools.length} 个)${errorBadge}</span>
      <span class="tool-summary-toggle">▸</span>
    </div>
      <div class="tool-summary-body collapsed">
        ${tools.map((t, i) => `
          <div class="tool-item${t.error ? ' error' : ''}${t.skipped ? ' skipped' : ''}">
            <div class="tool-item-header">
              <span class="tool-item-name">${escapeHtml(t.name)}</span>
              <span class="tool-item-index">#${i + 1}</span>
            </div>
            <div class="tool-item-args">
              <span class="tool-item-label">参数：</span>
              <code>${escapeHtml(thinkToolArgsSummary(t.arguments || {}))}</code>
            </div>
            <div class="tool-item-result">
              <span class="tool-item-label">结果：</span>
              <span class="tool-result-text${t.error ? ' error' : ''}${t.skipped ? ' skipped' : ''}">${escapeHtml((t.result || '').length > 200 ? (t.result || '').substring(0, 200) + '...' : (t.result || ''))}</span>
              ${(t.result || '').length > 200 ? `<button class="tool-result-expand" data-tool-idx="${i}">展开全部</button>` : ''}
            </div>
          </div>
        `).join('')}
      </div>
  `;

  stream.toolSummaryEl.classList.toggle('hidden', hideSummary);

  const header = stream.toolSummaryEl.querySelector('.tool-summary-header');
  const body = stream.toolSummaryEl.querySelector('.tool-summary-body');
  const toggle = stream.toolSummaryEl.querySelector('.tool-summary-toggle');

  header.addEventListener('click', () => {
    const isCollapsed = body.classList.toggle('collapsed');
    toggle.textContent = isCollapsed ? '▸' : '▾';
  });

  stream.toolSummaryEl.querySelectorAll('.tool-result-expand').forEach(btn => {
    const t = tools[Number(btn.dataset.toolIdx)] || {};
    bindExpandButton(btn, btn.previousElementSibling, t.result || '', 200);
  });
}

// ===== 产出文件卡片（对话内可见可下载）=====
const OUTPUT_TEXT_EXTS = ['txt','md','csv','json','xml','html','css','js','py','log','yaml','yml','ini','cfg','toml'];
// Word / Excel / PPT 走本地组件预览，别再只给「下载」
const OUTPUT_PREVIEW_EXTS = [...OUTPUT_TEXT_EXTS, 'png','jpg','jpeg','gif','bmp','svg','webp','ico','pdf','docx','xlsx','pptx'];

// 产出卡片只列交付物（与后端 server/chat/files.py::_is_deliverable_output 保持一致）。
// 后端已过滤实时事件；这里再挡一次是为了历史消息 —— 老会话里存下来的脚本清单
// 不该在新版本界面里继续刷屏。
const OUTPUT_DELIVERABLE_EXTS = new Set([
  'docx','doc','xlsx','xls','pptx','ppt','pdf','odt','ods','odp','rtf','epub',
  'md','txt','csv','html','htm','zip',
]);
const OUTPUT_SKIP_DIRS = new Set([
  'vendor','node_modules','__pycache__','.git','.svn','.hg','.scratch',
  '_skill_build','tmp','.cache','.venv','venv','dist','build','tool_sandbox',
]);

function isDeliverableOutput(f) {
  const raw = String((f && (f.path || f.name)) || '').replace(/\\/g, '/');
  const parts = raw.split('/').filter(p => p && p !== '.');
  if (!parts.length) return false;
  if (parts.slice(0, -1).some(p => OUTPUT_SKIP_DIRS.has(p.toLowerCase()))) return false;
  const name = parts[parts.length - 1];
  if (name.startsWith('.')) return false;
  const ext = (name.split('.').pop() || '').toLowerCase();
  return OUTPUT_DELIVERABLE_EXTS.has(ext);
}

function outputFileIcon(ext) {
  const map = {
    txt:'📄', md:'📝', csv:'📊', json:'🔧', xml:'📄', html:'🌐', css:'🎨', js:'📜', py:'🐍',
    pdf:'📕', png:'🖼️', jpg:'🖼️', jpeg:'🖼️', gif:'🖼️', bmp:'🖼️', svg:'🖼️', webp:'🖼️', ico:'🖼️',
    doc:'📘', docx:'📘', xls:'📗', xlsx:'📗', ppt:'📙', pptx:'📙'
  };
  return map[ext] || '📄';
}

function formatFileSize(bytes) {
  if (!bytes && bytes !== 0) return '';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1024 / 1024).toFixed(1) + ' MB';
}

// 将正则特殊字符转义，用于构建安全的正则
function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// 将聊天文本中出现的「已产出文件名」转为可点击下载链接。
// 仅处理纯文本节点，跳过 <a>/<code>/<pre>/<table> 等内部文本，避免破坏代码块或已有链接。
function _linkifyFileNames(root) {
  if (!root || !(_sessionFiles instanceof Map) || _sessionFiles.size === 0) return;
  const map = _sessionFiles;
  // 原始文件名（用于后缀匹配），按长度降序避免子串优先
  const rawNames = [...map.keys()].sort((a, b) => b.length - a.length);
  const escapedNames = rawNames.map(escapeRegExp);
  if (rawNames.length === 0) return;
  // 匹配：（可选的 document_output/.../ 前缀）+ 已知文件名。
  // 替换为仅显示文件名的下载链接，隐藏真实目录路径（含 public_id），避免泄露用户目录结构。
  const alts = escapedNames.map(n => '(?:document_output[/\\\\][^\\s\'"]*?)?(' + n + ')');
  const re = new RegExp(alts.join('|'), 'g');
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const p = node.parentElement;
      if (!p) return NodeFilter.FILTER_REJECT;
      if (p.closest('a, code, pre, table, script, style, .output-files-header')) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  const textNodes = [];
  let n;
  while ((n = walker.nextNode())) textNodes.push(n);
  for (const tn of textNodes) {
    const txt = tn.nodeValue;
    if (!re.test(txt)) continue;
    re.lastIndex = 0;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = re.exec(txt))) {
      const full = m[0];
      // 从 m[0] 后缀判定命中的文件名（escaped 版无法直接做后缀比对）
      let name = null;
      for (const cand of rawNames) {
        if (full.endsWith(cand)) { name = cand; break; }
      }
      if (!name) { last = m.index + full.length; continue; }
      if (m.index > last) frag.appendChild(document.createTextNode(txt.slice(last, m.index)));
      const path = map.get(name);
      const a = document.createElement('a');
      a.href = '/api/files/download?path=' + encodeURIComponent(path);
      a.target = '_blank';
      a.rel = 'noopener';
      a.className = 'inline-file-link';
      a.title = '点击预览';
      a.textContent = name;  // 仅展示文件名，不暴露 document_output/.../public_id 路径
      // 正文里的文件名也走预览；下载仍可从卡片上的「下载」按钮走
      a.addEventListener('click', (e) => {
        if (!path) return;
        e.preventDefault();
        previewOutputFile(path, name);
      });
      frag.appendChild(a);
      last = m.index + full.length;
    }
    if (last < txt.length) frag.appendChild(document.createTextNode(txt.slice(last)));
    tn.parentNode.replaceChild(frag, tn);
  }
}

function renderAssistantImages(stream, images) {
  if (!stream || !stream.imagesEl || !images || !images.length) return;
  stream.imagesEl.innerHTML = assistantImagesHtml(images);
  stream.imagesEl.classList.remove('hidden');
  stream.hasImages = true;
  scrollToBottom();
}

function renderOutputFiles(stream, files) {
  files = (files || []).filter(isDeliverableOutput);
  if (!files.length) return;
  const el = stream.outputFilesEl;
  if (!el) return;
  stream.hasOutputFiles = true;

  const cards = files.map(f => {
    const ext = f.ext || '';
    const previewable = OUTPUT_PREVIEW_EXTS.includes(ext);
    const previewBtn = previewable
      ? `<button type="button" class="of-preview" data-path="${escapeAttr(f.path)}" data-name="${escapeAttr(f.name)}" title="预览">预览</button>` : '';
    const sizeStr = formatFileSize(f.size);
    const meta = [ext ? ext.toUpperCase() : 'FILE', sizeStr].filter(Boolean).join(' · ');
    return `<div class="output-file-card of-card-clickable" data-path="${escapeAttr(f.path)}" data-name="${escapeAttr(f.name)}"
      role="button" tabindex="0" title="点击预览">
      <span class="of-icon" aria-hidden="true">${outputFileIcon(ext)}</span>
      <div class="of-info">
        <a class="of-name of-name-link" href="/api/files/download?path=${encodeURIComponent(f.path)}" target="_blank" rel="noopener" title="点击预览">${escapeHtml(f.name)}</a>
        <span class="of-meta">${escapeHtml(meta)}</span>
      </div>
      <div class="of-actions">
        ${previewBtn}
        <a class="of-download" href="/api/files/download?path=${encodeURIComponent(f.path)}" target="_blank" rel="noopener" title="下载">下载</a>
      </div>
    </div>`;
  }).join('');

  // 单个文件不出标题行 —— 文件名本身已经说明一切；多文件才需要「这是一组」的提示
  const head = files.length > 1
    ? `<div class="output-files-head"><span class="of-title">产出文件</span><span class="of-count">${files.length}</span></div>`
    : '';
  el.innerHTML = head + cards;
  el.classList.remove('hidden');

  el.querySelectorAll('.of-preview').forEach(btn => {
    btn.addEventListener('click', () => previewOutputFile(btn.dataset.path, btn.dataset.name));
  });

  // 整张卡片都可点：点了就预览。下载按钮是唯一例外 —— 用户明确点「下载」时
  // 不能被他手指落在卡片上这件事改写成预览（事件冒泡会走到这里）。
  el.querySelectorAll('.output-file-card.of-card-clickable').forEach(card => {
    const path = card.dataset.path || '';
    const name = card.dataset.name || '';
    if (!path) return;
    const hitAction = (target) => !!(target && target.closest('.of-actions'));
    const openPreview = (e) => {
      if (hitAction(e.target)) return;
      if (e.type === 'click') e.preventDefault();   // 文件名是 <a href=download>，别让它跳下载
      previewOutputFile(path, name);
    };
    card.addEventListener('click', openPreview);
    card.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      if (hitAction(e.target)) return;
      e.preventDefault();
      previewOutputFile(path, name);
    });
  });
}

async function previewOutputFile(path, filename, sessionId, owner) {
  // 预览只依赖文件路径：/api/files/preview 按项目根解析，跟"当前会话"无关。
  // 旧实现会先 switchSession(文件所属会话) 再开坞，副作用是：
  //   · 那个会话正在跑任务时，切换会把用户从当前上下文拽走，还可能因为
  //     切换/重订阅互相干扰，预览压根没打开（2026-12-08 用户反馈）；
  //   · 同一会话/同一工作区本来就能直接预览，跨会话也没必要替用户切走。
  // 现在一律原地预览：不切会话、不动流式状态，只关掉文件库弹窗。
  const modal = $('#modal-cloud-files');
  if (modal && !modal.classList.contains('hidden')) closeModal('modal-cloud-files');
  // 优先用右侧预览坞：聊天区收窄、可多开标签；没有坞（旧页面缓存）时退回弹窗
  if (typeof previewDockOpen === 'function' && $('#preview-dock')) {
    previewDockOpen(path, filename);
    return;
  }
  if (!modal) {
    showToast('预览组件未加载', 'error');
    return;
  }
  const body = modal.querySelector('.modal-body');
  if (body) body.innerHTML = '<p class="loading-text">加载预览...</p>';
  // 预览模式：放大弹窗
  modal.querySelector('.modal-content').classList.add('preview-mode');
  openModal('modal-cloud-files');
  try {
    const res = await fetch(`/api/files/preview?path=${encodeURIComponent(path)}`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (!body) return;

    // 返回按钮独占一行（置于标题上方），标题独立一行，内容区自适应填充并滚动
    const backBtn = `<button id="preview-back-btn" class="btn-preview-back">← 返回文件列表</button>`;
    const titleRow = `<div class="cloud-preview-head"><strong>${escapeHtml(filename)}</strong></div>`;
    const wrap = (inner) => `<div class="cloud-preview-panel">${backBtn}${titleRow}<div class="cloud-preview-content">${inner}</div></div>`;

    // ---- 模型产出的 HTML：同源 iframe 交互渲染（脚本可跑、可访问主站接口） ----
    if (data.type === 'html_interactive') {
      // 路径按段编码但保留 '/' 分隔，交给 artifact 路由逐段还原
      const rel = (data.path || '').split('/').map(encodeURIComponent).join('/');
      body.innerHTML = wrap(
        `<iframe src="/api/files/artifact/${rel}" class="preview-html-frame" title="${escapeAttr(filename)}"></iframe>`
      );
    }
    // ---- 文本预览（txt/md/json/py 等） ----
    else if (data.type === 'text') {
      body.innerHTML = wrap(`<pre class="preview-code">${escapeHtml(data.content)}</pre>`);
    }
    // ---- CSV 表格预览 ----
    else if (data.type === 'csv_table') {
      body.innerHTML = wrap(`<p class="preview-meta">${data.rows} 行 × ${data.cols} 列</p><div class="preview-csv-scroll">${data.html}</div>`);
    }
    // ---- Word / Excel / PPT：本地组件渲染（失败退回服务端摘要） ----
    else if (data.type === 'docx' || data.type === 'xlsx' || data.type === 'pptx') {
      body.innerHTML = wrap(`<div class="pd-office-host cloud-office-host">
        <div class="pd-state">正在渲染文档…</div></div>`);
      const host = body.querySelector('.pd-office-host');
      if (typeof renderOfficePreview === 'function') {
        renderOfficePreview(host, data, path, filename);
      } else if (host) {
        host.innerHTML = '<div class="pd-state">预览组件未加载，请下载文件查看</div>';
      }
    }
    // ---- docx 文本提取预览 ----
    else if (data.type === 'docx_text') {
      body.innerHTML = wrap(`<span class="badge-source badge-source-generated">Word 文档</span><pre class="preview-code">${escapeHtml(data.content)}</pre>`);
    }
    // ---- xlsx 字符串预览 ----
    else if (data.type === 'xlsx_preview') {
      body.innerHTML = wrap(`<span class="badge-source badge-source-generated">Excel 表格</span><pre class="preview-code" style="white-space:pre-wrap;">${escapeHtml(data.content)}</pre><p class="preview-meta">提示：仅显示文本内容，完整数据请下载文件查看</p>`);
    }
    // ---- 图片预览 ----
    else if (data.type === 'image') {
      body.innerHTML = wrap(`<div class="preview-image-wrap"><img src="/api/files/download?path=${encodeURIComponent(path)}&inline=true" class="preview-image"></div>`);
    }
    // ---- PDF 预览 ----
    else if (data.type === 'pdf') {
      body.innerHTML = wrap(`<iframe src="/api/files/download?path=${encodeURIComponent(path)}&inline=true" class="preview-pdf"></iframe>`);
    }
    // ---- 不支持（带提示） ----
    else {
      const hint = data.hint ? escapeHtml(data.hint) : '该文件类型暂不支持在线预览';
      body.innerHTML = `<div class="cloud-preview-panel">${backBtn}
        <div class="preview-unsupported">
          <strong>${escapeHtml(filename)}</strong><br><br>
          <span style="color:var(--text-muted);font-size: var(--fs-lg);">${hint}</span><br><br>
          <a class="btn-download" href="/api/files/download?path=${encodeURIComponent(path)}" target="_blank" rel="noopener"
             style="display:inline-flex;padding:8px 20px;font-size: var(--fs-lg);">下载文件</a>
        </div></div>`;
    }
  } catch (e) {
    if (body) body.innerHTML = `<p style="color:var(--danger)">预览失败: ${escapeHtml(e.message)}</p>`;
  }
}

/** 从预览状态返回文件列表 */
function returnToFileList() {
  const modal = $('#modal-cloud-files');
  if (modal) {
    const content = modal.querySelector('.modal-content');
    if (content) content.classList.remove('preview-mode');
  }
  loadCloudFiles();
}

// ===== 敏感操作审批卡片 =====
const RISK_LABELS = { safe: '安全', read: '只读', write: '写入', exec: '执行', admin: '管理员' };

function markApprovalBarEnded(text) {
  const bar = $('#approval-bar');
  if (!bar) return;
  bar.querySelectorAll('.approval-card').forEach(card => {
    card.classList.add('approval-expired');
    card.querySelectorAll('.approval-actions button').forEach(x => { x.disabled = true; });
    const status = card.querySelector('.approval-status');
    if (status) status.textContent = text || '任务已结束，审批已作废';
    const close = card.querySelector('.approval-close');
    if (close) close.textContent = '关闭';
  });
  // 保留卡片让用户看到原因，但不再接受任何审批提交。
}

/** 连接断了但任务还活着：卡片保持可点，只补一句说明。
 *  默认配置（AGENT_STREAM_STOP_GRACE=0）下任务与 SSE 已经解耦，
 *  断的往往只是「看的那根线」，审批在后台照旧等着。
 */
function markApprovalBarWaiting(text) {
  const bar = $('#approval-bar');
  if (!bar) return;
  bar.querySelectorAll('.approval-card').forEach(card => {
    if (card.classList.contains('approval-expired')) return;
    card.classList.add('approval-stale');
    const status = card.querySelector('.approval-status');
    if (status && !status.textContent) status.textContent = text || '连接中断，审批仍然有效';
  });
}

function renderApprovalCard(stream, parsed) {
  // 渲染到底部操作栏 #approval-bar（而非消息内）
  const bar = $('#approval-bar');
  if (!bar) return;
  // 防止重连重放时重复渲染同一分组
  const existingCard = bar.querySelector('.approval-card[data-group="' + parsed.group_id + '"]');
  if (existingCard) {
    // 断线重连/刷新重放：之前可能被 EOF 标成「已作废」或「连接中断」，
    // 这里恢复可操作状态，并把那条临时提示擦掉（否则会一直挂着吓人）。
    existingCard.classList.remove('approval-expired');
    existingCard.classList.remove('approval-stale');
    const _st = existingCard.querySelector('.approval-status');
    if (_st && /连接中断/.test(_st.textContent || '')) _st.textContent = '';
    existingCard.querySelectorAll('.approval-actions button').forEach(x => { x.disabled = false; });
    return;
  }

  bar.classList.remove('hidden');

  const card = document.createElement('div');
  card.className = 'approval-card';
  card.dataset.group = parsed.group_id;
  card.dataset.session = parsed.session_id || '';

  let itemsHtml = '';
  (parsed.items || []).forEach(it => {
    const risk = it.risk || 'write';
    const argKeys = Object.keys(it.args || {});
    // 参数以「键: 值」逐行展示，比压缩成一坨 JSON 好读；无参数时不做折叠区
    // （空折叠区点开是空的，比没有更让人困惑）
    const argsStr = argKeys.map(k => {
      const v = it.args[k];
      const val = (v !== null && typeof v === 'object') ? JSON.stringify(v) : String(v);
      return `${k}: ${val}`;
    }).join('\n');
    const argsBlock = argKeys.length
      ? `<details class="approval-args"><summary>参数</summary><pre>${escapeHtml(argsStr)}</pre></details>`
      : '';
    itemsHtml += `
      <div class="approval-item" data-item="${escapeAttr(it.item_id)}">
        <div class="approval-item-head">
          <span class="approval-tool">${escapeHtml(it.tool)}</span>
          <span class="risk-badge risk-${escapeHtml(risk)}">${RISK_LABELS[risk] || risk}</span>
        </div>
        ${it.skill ? `<div class="approval-skill">Skill：${escapeHtml(it.skill.name || '')} v${escapeHtml(String(it.skill.version || 1))}${it.skill_summary ? ' · ' + escapeHtml(it.skill_summary) : ''}</div>` : ''}
        ${it.detail ? `<div class="approval-detail">${escapeHtml(it.detail)}</div>`
          : `<div class="approval-desc">${escapeHtml(it.desc || '')}</div>`}
        ${argsBlock}
        <div class="approval-actions">
          <button class="btn-reject" data-dec="reject">拒绝</button>
          <button class="btn-skip" data-dec="skip">跳过</button>
          <button class="btn-approve" data-dec="approve">允许</button>
        </div>
        <div class="approval-status"></div>
      </div>`;
  });

  const skillItems = (parsed.items || []).filter(it => it.skill && it.skill.name);
  const skillName = skillItems.length ? skillItems[0].skill.name : '';
  card.innerHTML = `
    <div class="approval-card-header">
      <span class="approval-icon" aria-hidden="true">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="10" width="16" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>
      </span>
      <span>需要你的确认</span>
      <button type="button" class="approval-close" title="关闭并结束本轮" aria-label="关闭并结束本轮">×</button>
    </div>
    <div class="approval-items">${itemsHtml}</div>
    ${skillItems.length ? `<label class="approval-followup">
      <input type="checkbox" id="approval-trust-${escapeAttr(parsed.group_id || '')}" data-approval-trust="1" checked>
      <span>信任「${escapeHtml(skillName)}」当前版本<span class="approval-followup-note">（之后不再逐次询问；代码更新后重新确认）</span></span>
    </label>` : ''}
    ${((parsed.items || []).some(it => !String(it.tool || '').startsWith('terminal_')
        && !/^(delete_|install_|restart_)/.test(String(it.tool || ''))))
      ? `<label class="approval-followup">
      <input type="checkbox" id="approval-scope-${escapeAttr(parsed.group_id || '')}" data-approval-scope="1">
      <span>后续同类操作也允许<span class="approval-followup-note">（删除/安装/联网/终端/密钥除外）</span></span>
    </label>` : ''}`;
  bar.appendChild(card);

  const sid = parsed.session_id;
  const gid = parsed.group_id;

  function dismissApprovalCard() {
    const anyCard = /** @type {any} */ (card);
    if (anyCard._expireTimer) clearTimeout(anyCard._expireTimer);
    card.remove();
    if (!bar.querySelector('.approval-card')) bar.classList.add('hidden');
  }

  function endTask() {
    if (!sid) { dismissApprovalCard(); return; }
    fetch(`/api/chat/stop/${encodeURIComponent(sid)}`, { method: 'POST' })
      .catch(() => {})
      .finally(dismissApprovalCard);
  }

  const closeBtn = card.querySelector('.approval-close');
  if (closeBtn) closeBtn.addEventListener('click', endTask);

  // 每项三个按钮：点击即单项提交并执行
  card.querySelectorAll('.approval-item').forEach(item => {
    const itemId = item.dataset.item;
    const status = item.querySelector('.approval-status');
    const btns = item.querySelectorAll('.approval-actions button');
    btns.forEach(b => b.addEventListener('click', async () => {
      const dec = b.dataset.dec;
      // 立即禁用该项所有按钮，防止重复点击
      btns.forEach(x => { x.disabled = true; x.classList.remove('chosen'); });
      b.classList.add('chosen');
      if (status) status.textContent = '提交中...';
      try {
        const res = await fetch(`/api/chat/${sid}/approve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            group_id: gid,
            decisions: [{ item_id: itemId, decision: dec }],
            scope: !!(card.querySelector('[data-approval-scope]') && card.querySelector('[data-approval-scope]').checked),
            trust_skill: !!(card.querySelector('[data-approval-trust]') && card.querySelector('[data-approval-trust]').checked),
          }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          if (status) status.textContent = '提交失败：' + (err.detail || res.status);
          if (res.status === 404 || res.status === 409) {
            card.classList.add('approval-expired');
            card.querySelectorAll('.approval-actions button').forEach(x => { x.disabled = true; });
            const close = card.querySelector('.approval-close');
            if (close) close.textContent = '关闭';
          } else {
            btns.forEach(x => { x.disabled = false; });
          }
          return;
        }
        const label = dec === 'skip' ? '已跳过' : dec === 'approve' ? '已允许' : '已拒绝';
        if (status) {
          status.textContent = label + '，正在执行...';
          status.className = 'approval-status dec-' + dec;
        }
        item.classList.add('decided', 'dec-' + dec);
      } catch (e) {
        if (status) status.textContent = '提交异常：' + e.message;
        btns.forEach(x => { x.disabled = false; });
      }
    }));
  });
}

/** 「参考了 N 条记忆」：默认收起，点开看具体条目。
 *  这是记忆唯一在对话里可见的痕迹 —— 没有它，用户只能猜记忆到底有没有生效。 */
function buildMemoryTraceNode(trace) {
  const used = Number((trace && trace.used) || 0);
  if (!used) return null;
  const wrap = document.createElement('div');
  wrap.className = 'mem-trace';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'mem-trace-toggle';
  btn.innerHTML = `<span>参考了 ${used} 条记忆</span><span class="mem-trace-arrow">▸</span>`;
  const list = document.createElement('div');
  list.className = 'mem-trace-list hidden';
  (trace.items || []).forEach(it => {
    const row = document.createElement('div');
    row.className = 'mem-trace-item';
    const tag = document.createElement('span');
    tag.className = 'mem-trace-tag';
    tag.textContent = it.section || '记忆';
    const txt = document.createElement('span');
    txt.className = 'mem-trace-text';
    txt.textContent = it.content || '';
    row.appendChild(tag);
    row.appendChild(txt);
    list.appendChild(row);
  });
  btn.addEventListener('click', () => {
    const hidden = list.classList.toggle('hidden');
    const arrow = btn.querySelector('.mem-trace-arrow');
    if (arrow) arrow.textContent = hidden ? '▸' : '▾';
  });
  wrap.appendChild(btn);
  wrap.appendChild(list);
  return wrap;
}

function mountMemoryTrace(bodyEl, trace) {
  if (!bodyEl || bodyEl.querySelector('.mem-trace')) return;
  const node = buildMemoryTraceNode(trace);
  if (!node) return;
  const before = bodyEl.querySelector('.assistant-images, .output-files');
  bodyEl.insertBefore(node, before || null);
}

function updateApprovalCardResolved(stream, parsed) {
  // 底部审批栏：**只收起这一组自己的卡片**。
  //
  // 旧实现是 `bar.innerHTML = ''` 整栏清空 + 600ms 延时。断线重连/刷新时
  // 事件是整段回放的：先渲染 A 组的卡片、A 组 resolved（挂一个 600ms 后清空
  // 整栏的定时器），紧接着回放到 B 组的 approval_required 把 B 的卡片建出来，
  // 600ms 后定时器一响，B 的卡片被一起抹掉 —— 用户看到的就是「审批弹出来，
  // 我什么都没点，它自己消失了」，而后台其实还在等 B 组确认。
  const bar = $('#approval-bar');
  const card = bar?.querySelector('.approval-card[data-group="' + parsed.group_id + '"]');
  if (card) {
    setTimeout(() => {
      if (card.parentNode) card.parentNode.removeChild(card);
      if (bar && !bar.querySelector('.approval-card')) bar.classList.add('hidden');
    }, 600);
    return;
  }
  // 兜底：历史消息内嵌卡片（只更新状态，不隐藏）
  const legacyCard = stream.container?.querySelector('.approval-card[data-group="' + parsed.group_id + '"]');
  if (!legacyCard) return;
  legacyCard.classList.add('resolved');
  const decisions = parsed.decisions || {};
  legacyCard.querySelectorAll('.approval-item').forEach(item => {
    const dec = decisions[item.dataset.item];
    if (dec) {
      const head = item.querySelector('.approval-item-head');
      if (head && !head.querySelector('.resolved-badge')) {
        const badge = document.createElement('span');
        badge.className = 'resolved-badge ' + (dec === 'approve' ? 'ok' : 'no');
        badge.textContent = dec === 'approve' ? '已允许' : '已拒绝';
        head.appendChild(badge);
      }
    }
  });
  const hint = legacyCard.querySelector('.approval-hint');
  if (hint) hint.textContent = '已确认，正在继续...';
  // 注意：这里原来写的是 card.querySelectorAll(...)，但走这条分支时 card 是
  // 上面那个 null（说明底部栏里没有这张卡）—— 一进历史卡片分支就抛
  // TypeError，后面的状态更新全废。禁用按钮的对象应该是 legacyCard 自己。
  legacyCard.querySelectorAll('button').forEach(b => { b.disabled = true; });
}



// 思考/执行过程用「分步摘要」渲染，不把整段代码/工具参数塞进 DOM。
// 旧实现每来一个 thought token 就 split 全量文本并重建 innerHTML，20KB 的页面代码
// 会产生几十万个节点，Chrome 渲染进程能涨到数 GB —— 这就是卡死的直接原因。
function thinkToolLabel(name) {
  const n = String(name || '');
  if (n === 'run_command' || n === 'terminal_run' || n === 'terminal_write') return '运行命令';
  if (n === 'read_text') return '读取文件';
  if (n.startsWith('save_')) return '写入文件';
  if (n === 'web_search') return '搜索';
  return '调用工具';
}

/** 小图标统一用内联 SVG：不依赖字体，深浅色都能跟着 currentColor 走。 */
function thinkIconSvg(kind) {
  const paths = {
    thought: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/>',
    terminal: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3M13 15h4"/>',
    read: '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/>',
    save: '<path d="M12 3v12m0 0l-4-4m4 4l4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
    tool: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 0 0 5.4-5.4l-2.2 2.2-2.8-2.8z"/>',
  };
  return `<svg class="think-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" `
    + `stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">`
    + `${paths[kind] || paths.tool}</svg>`;
}

function thinkToolIcon(name) {
  const n = String(name || '');
  if (n === 'run_command' || n === 'terminal_run' || n === 'terminal_write') return thinkIconSvg('terminal');
  if (n === 'read_text') return thinkIconSvg('read');
  if (n.startsWith('save_')) return thinkIconSvg('save');
  if (n === 'web_search') return thinkIconSvg('search');
  return thinkIconSvg('tool');
}

function thinkToolArgsSummary(args) {
  const a = args || {};
  if (a.filename) {
    return String(a.filename) + (a.content ? ` · ${String(a.content).length} 字符` : '');
  }
  if (a.command) {
    const c = String(a.command).replace(/\s+/g, ' ').trim();
    return c.length > 120 ? c.slice(0, 120) + '…' : c;
  }
  const s = JSON.stringify(a);
  return s.length > 160 ? s.slice(0, 160) + '…' : s;
}

function thinkStepHtml(label, summary, detail, state, icon) {
  const hasDetail = !!(detail && detail.trim());
  return `<div class="think-step${hasDetail ? ' has-detail' : ''}">
    <span class="think-step-icon">${icon || (label === '思考' ? thinkIconSvg('thought') : thinkIconSvg('tool'))}</span>
    <span class="think-step-text"><b>${escapeHtml(label)}</b>${summary ? ' · ' + escapeHtml(summary) : ''}</span>
    <span class="think-step-state">${escapeHtml(state || '')}</span>
    ${hasDetail ? `<div class="think-step-detail">${escapeHtml(detail)}</div>` : ''}
  </div>`;
}

function renderCompactThinkRows(thought, tools) {
  let html = '';
  const first = String(thought || '').split('\n').find(l => l.trim());
  if (first) html += thinkStepHtml('思考', first.length > 180 ? first.slice(0, 180) + '…' : first.trim(), '', '');
  (tools || []).forEach(t => {
    const detail = thinkToolArgsSummary(t.arguments || {}) + (t.result ? '\n\n结果：' + String(t.result).slice(0, 400) : '');
    html += thinkStepHtml(thinkToolLabel(t.name), thinkToolArgsSummary(t.arguments || {}),
      detail, t.error ? '失败' : '完成');
  });
  return html;
}

const REACT_STEP_TEXT_CAP = 12000;

function markReactStepStart(stream, iteration) {
  const n = Number(iteration) > 0 ? Number(iteration) : 0;
  if (!n) return;
  if (stream.currentStep && stream.currentStep.iteration !== n) {
    const prevState = stream.currentStep.el.querySelector('.react-step-state');
    if (prevState && prevState.textContent === '思考中') prevState.textContent = '已完成';
  }
  stream.currentIteration = n;
}

function ensureReactStep(stream, iteration) {
  const n = Number(iteration) > 0 ? Number(iteration) : (stream.currentIteration || (stream.currentStep && stream.currentStep.iteration) || 1);
  const found = (stream.reactSteps || []).find(s => s.iteration === n);
  if (found) return found;

  if (stream.currentStep && stream.currentStep.iteration !== n) {
    const prevState = stream.currentStep.el.querySelector('.react-step-state');
    if (prevState && prevState.textContent === '思考中') prevState.textContent = '已完成';
  }
  const el = document.createElement('section');
  el.className = 'react-step';
  el.dataset.iteration = String(n);
  el.innerHTML = `
    <div class="react-step-head">
      <span class="react-step-icon">${thinkIconSvg('thought')}</span>
      <span class="react-step-no">思考</span>
      <span class="react-step-state">思考中</span>
      <span class="react-step-toggle" aria-hidden="true"></span>
    </div>
    <div class="react-thought"></div>
    <div class="react-tools"></div>`;
  stream.thinkStepsEl.appendChild(el);
  const step = {
    iteration: n,
    el,
    thoughtEl: el.querySelector('.react-thought'),
    toolsEl: el.querySelector('.react-tools'),
    stateEl: el.querySelector('.react-step-state'),
    text: '',
    tools: [],
  };
  stream.reactSteps.push(step);
  stream.currentStep = step;
  stream.thinkSteps = stream.reactSteps.length;
  if (!stream.thinkStartTime) stream.thinkStartTime = Date.now();
  // 第一帧把消息带进视口；之后只在轨迹框内部滚动，不再拽动整个会话。
  if (stream.reactSteps.length === 1) scrollToBottom();
  stream.thinkEl.classList.remove('hidden');
  stream.thinkStatusEl.textContent = '执行中';
  stream.thinkTimeEl.textContent = stream.thinkSteps + ' 步';
  return step;
}

/** 轨迹自己的滚动条滚到底，不碰会话滚动条。 */
function scrollThinkToBottom(stream) {
  const el = stream && stream.thinkContentEl;
  if (!el || el.classList.contains('collapsed')) return;
  el.scrollTop = el.scrollHeight;
}

function paintReactThought(step) {
  if (!step || !step.thoughtEl) return;
  const text = step.text.length > REACT_STEP_TEXT_CAP
    ? '…' + step.text.slice(-REACT_STEP_TEXT_CAP)
    : step.text;
  step.thoughtEl.textContent = text;
}

/** 思考不再是「一行一条摘要」：同一轮的 reasoning token 追加到同一个步骤的正文里。 */
/**
 * 历史消息的 ReAct 轨迹：按 iteration 把「该轮思考 + 工具调用」归到同一步。
 * 旧消息没有 thought_steps / tools.iteration 时仍走 renderCompactThinkRows。
 */
function renderReactTraceHtml(thoughtSteps, tools) {
  const map = new Map();
  const get = (n) => {
    const key = Number(n) > 0 ? Number(n) : 1;
    if (!map.has(key)) map.set(key, { n: key, text: '', tools: [] });
    return map.get(key);
  };
  (thoughtSteps || []).forEach((text, i) => {
    get(i + 1).text = String(text || '');
  });
  (tools || []).forEach(t => {
    get(t && t.iteration).tools.push(t || {});
  });
  return Array.from(map.values()).sort((a, b) => a.n - b.n).map(step => {
    const failed = step.tools.some(t => t.error);
    const text = step.text.length > REACT_STEP_TEXT_CAP
      ? '…' + step.text.slice(-REACT_STEP_TEXT_CAP)
      : step.text;
    const rows = step.tools.map(t => {
      const summary = thinkToolArgsSummary(t.arguments || {});
      const detail = summary + (t.result ? '\n\n结果：' + String(t.result).slice(0, 400) : '');
      return thinkStepHtml(thinkToolLabel(t.name), summary, detail, t.error ? '失败' : '完成', thinkToolIcon(t.name));
    }).join('');
    return `<section class="react-step">
      <div class="react-step-head">
        <span class="react-step-icon">${thinkIconSvg('thought')}</span>
        <span class="react-step-no">思考</span>
        <span class="react-step-state">${failed ? '有失败' : '已完成'}</span>
        <span class="react-step-toggle" aria-hidden="true"></span>
      </div>
      ${text ? `<div class="react-thought">${escapeHtml(text)}</div>` : ''}
      ${rows ? `<div class="react-tools">${rows}</div>` : ''}
    </section>`;
  }).join('');
}

function appendThoughtChunk(stream, chunk, iteration) {
  if (!thinkShowsContent()) return;
  const step = ensureReactStep(stream, iteration);
  step.text += String(chunk || '');
  if (step.text.length > REACT_STEP_TEXT_CAP * 2) {
    step.text = step.text.slice(-REACT_STEP_TEXT_CAP * 2);
  }
  const now = Date.now();
  stream.thinkPaintAt = stream.thinkPaintAt || 0;
  if (now - stream.thinkPaintAt < 120) {
    if (!stream._reactPaintTimer) {
      stream._reactPaintTimer = setTimeout(() => {
        stream._reactPaintTimer = null;
        paintReactThought(stream.currentStep);
        stream.thinkPaintAt = Date.now();
        scrollThinkToBottom(stream);
      }, 120);
    }
    return;
  }
  stream.thinkPaintAt = now;
  paintReactThought(step);
  scrollThinkToBottom(stream);
}

function addReactTool(stream, parsed) {
  const step = ensureReactStep(stream, parsed.iteration);
  const tool = {
    id: parsed.id || '',
    name: parsed.name,
    arguments: parsed.arguments || {},
    result: null,
    error: false,
  };
  const summary = thinkToolArgsSummary(tool.arguments);
  const detail = summary;
  const row = document.createElement('div');
  row.className = 'think-step react-tool has-detail';
  row.dataset.toolName = tool.name;
  if (tool.id) row.dataset.toolId = tool.id;
  row.innerHTML = `<span class="think-step-icon">${thinkToolIcon(tool.name)}</span>
    <span class="think-step-text"><b>${escapeHtml(thinkToolLabel(tool.name))}</b>${summary ? ' · ' + escapeHtml(summary) : ''}</span>
    <span class="think-step-state">运行中</span>
    <div class="think-step-detail">${escapeHtml(detail)}</div>`;
  step.toolsEl.appendChild(row);
  step.tools.push(tool);
  tool._el = row;
  if (step.stateEl) step.stateEl.textContent = '调用工具';
  stream.tools.push(tool);
  stream.hasTools = true;
  stream.thinkSteps = stream.reactSteps.length;
  scrollThinkToBottom(stream);
  return tool;
}

function updateReactTool(stream, parsed) {
  let tool = null;
  if (parsed.id) {
    tool = (stream.tools || []).find(t => t.id === parsed.id) || null;
  }
  if (!tool) {
    // 旧后端不带 id：按「同名且尚未完成」匹配，至少不会把所有同名调用都改掉
    for (let i = (stream.tools || []).length - 1; i >= 0; i--) {
      const t = stream.tools[i];
      if (t.name === parsed.name && t.result === null) { tool = t; break; }
    }
  }
  if (!tool || !tool._el) return;
  tool.result = parsed.content || '';
  tool.skipped = !!parsed.skipped;
  tool.error = !tool.skipped && (tool.result.startsWith('[沙箱执行失败]') ||
               tool.result.startsWith('[沙箱执行超时]') ||
               tool.result.startsWith('[沙箱异常]') ||
               tool.result.startsWith('[工具执行异常]'));
  const state = tool._el.querySelector('.think-step-state');
  const detail = tool._el.querySelector('.think-step-detail');
  if (state) state.textContent = tool.skipped ? '已跳过' : (tool.error ? '失败' : '完成');
  tool._el.classList.toggle('error', !!tool.error);
  tool._el.classList.toggle('skipped', !!tool.skipped);
  if (detail) {
    detail.textContent = thinkToolArgsSummary(tool.arguments || {})
      + (tool.result ? '\n\n结果：' + String(tool.result).slice(0, 400) : '');
  }
  const step = (stream.reactSteps || []).find(s => s.tools.indexOf(tool) >= 0);
  if (step && step.stateEl) {
    const failed = step.tools.some(t => t.error);
    step.stateEl.textContent = failed ? '有失败' : '已完成';
  }
}

function finalizeThinkArea(stream) {
  if (!stream.thinkStartTime || stream.thinkDone) return;
  stream.thinkDone = true;
  if (stream._reactPaintTimer) {
    clearTimeout(stream._reactPaintTimer);
    stream._reactPaintTimer = null;
  }
  (stream.reactSteps || []).forEach(step => {
    paintReactThought(step);
    if (step.stateEl && step.stateEl.textContent === '思考中') step.stateEl.textContent = '已完成';
  });

  const elapsed = ((Date.now() - stream.thinkStartTime) / 1000).toFixed(2);
  const toolCount = (stream.tools || []).length;
  stream.thinkStatusEl.textContent = toolCount
    ? `已执行 ${stream.reactSteps.length} 步（${elapsed}s）`
    : `已思考（${elapsed}s）`;
  stream.thinkTimeEl.textContent = toolCount ? `${toolCount} 次工具调用` : '';
  stream.thinkContentEl.classList.add('collapsed');
  stream.thinkToggleEl.textContent = '▸';
}

function updateAnswerArea(stream) {
  // 每次刷新都是整块重建 DOM，来源区的展开状态会被一起冲掉 ——
  // 用户在流式过程中点开来源，下一个 token 就折回去，看起来像"点了没反应"。
  // 所以先记下旧节点是否展开，重建后补回同一个 class。
  const prevRef = stream.answerEl.querySelector('.ref-sources');
  const refOpen = !!(prevRef && prevRef.classList.contains('open'));
  stream.answerEl.innerHTML = renderContent(stream.answerContent);
  if (refOpen) setRefSourcesOpen(stream.answerEl.querySelector('.ref-sources'), true);
  stream.answerEl.classList.add('streaming-cursor');
  scrollToBottom();
  // 正文在长高，浮标的「是否贴底」判断和刻度位置都变了。
  // 走到这里已在外层节流范围内，内部还会再合并一帧，不会每个 token 量一次 DOM。
  scheduleMsgNavRefresh();
}

// ===== 可复用的 SSE 事件处理 =====

function handleStreamEvent(stream, parsed) {
  // 返回: 'done' | 'error' | null
  // 悬浮头像只关心「在干什么」这一层，翻译在 11c-bot-avatar.js 里
  botAvatarFloatFromEvent(parsed);
  if (parsed.type === 'error') {
    markApprovalBarEnded('任务异常结束，审批已作废');
    // 不要把已输出的正文覆盖掉 —— 用户最在意的往往不是"出错了"，
    // 而是"我刚看到的回答没了"。有正文就在后面追加一段中断说明；
    // 正文为空时才把说明当正文显示。
    const _hadContent = (stream.answerEl.textContent || '').trim().length > 0;
    if (_hadContent) {
      const notice = document.createElement('div');
      notice.className = 'stream-notice';
      notice.textContent = parsed.content;
      stream.answerEl.appendChild(notice);
    } else {
      stream.answerEl.textContent = parsed.content;
    }
    stream.answerEl.classList.remove('streaming-cursor');
    showToast(parsed.content, 'error');
    return 'error';
  }
  // 「正在干什么」的进度提示。后端 status 事件有 6 处：正在处理 / 正在调用工具 /
  // 正在并行调用 N 个工具 /「x」将在本轮回复后执行 / 模型调用异常正在重试 /
  // 检测到工具调用异常提前结束。
  // 以前这个事件**前端完全不处理**，于是循环防护把任务掐断时，用户看到的是
  // 回答戛然而止且没有任何解释。普通提示随正文出现即收起，warn 类常驻。
  if (parsed.type === 'human_action') {
    // 兼容旧连接：不再渲染操作卡，正文就是全部信息。
    return null;
  }
  if (parsed.type === 'heartbeat') {
    // 模型长时间不吐 token 时后端每 10s 发一条；只更新进度提示，不碰正文。
    const text = (parsed.content || '').trim();
    if (text && !stream.answerContent && !stream.statusWarn) {
      stream.statusEl.textContent = text;
      stream.statusEl.classList.remove('hidden', 'warn');
      scrollToBottom();
    }
    return null;
  }
  if (parsed.type === 'status') {
    const text = (parsed.content || '').trim();
    if (text) {
      const warn = /异常|提前结束|重试|失败|中断/.test(text);
      stream.statusEl.textContent = text;
      stream.statusEl.classList.toggle('warn', warn);
      stream.statusEl.classList.remove('hidden');
      stream.statusWarn = warn;
      scrollToBottom();
    }
    return null;
  }
  if (parsed.type === 'step_start') {
    markReactStepStart(stream, parsed.iteration);
    return null;
  }
  if (parsed.type === 'thought') {
    appendThoughtChunk(stream, parsed.content, parsed.iteration);
    return null;
  }
  if (parsed.type === 'tool_call') {
    addReactTool(stream, parsed);
    return null;
  }
  if (parsed.type === 'tool_result') {
    updateReactTool(stream, parsed);
    scrollThinkToBottom(stream);
    return null;
  }
  if (parsed.type === 'approval_required') {
    renderApprovalCard(stream, parsed);
    return null;
  }
  if (parsed.type === 'approval_resolved') {
    updateApprovalCardResolved(stream, parsed);
    return null;
  }
  if (parsed.type === 'approval_skipped') {
    // 完全访问权限只跳过审批，不生成提示卡；后端事件保留用于审计。
    return null;
  }
  if (parsed.type === 'tool_summary') {
    renderToolSummary(stream, parsed.tools);
    return null;
  }
  if (parsed.type === 'files_created') {
    renderAssistantImages(stream, parsed.images);
    renderOutputFiles(stream, parsed.files);
    // 记下本轮主交付物：任务结束时自动展开右侧预览坞给用户看成品
    if (parsed.files && parsed.files.length) stream.pendingPreview = parsed.files[0];
    // 记录本会话已产出文件：文件名 -> 路径，用于把助手消息中的文件名转成下载链接
    (parsed.files || []).forEach(f => { if (f && f.name && f.path) _sessionFiles.set(f.name, f.path); });
    if (typeof previewDockOnFilesChanged === 'function') previewDockOnFilesChanged(parsed.files);
    _linkifyFileNames(stream.answerEl);
    return null;
  }
  if ((parsed.type === 'content' || parsed.type === 'token') && parsed.content) {
    if (!stream.thinkDone && stream.thinkStartTime) {
      finalizeThinkArea(stream);
    }
    // 正文开始输出了，进度提示（「正在调用工具…」之类）就没用了；warn 留着
    if (!stream.statusWarn) {
      stream.statusEl.classList.add('hidden');
    }
    stream.answerContent += parsed.content;
    updateAnswerArea(stream);
    return null;
  }
  if (parsed.type === 'done') {
    markApprovalBarEnded('任务已结束，审批已作废');
    if (parsed.memory) {
      try { mountMemoryTrace(stream.container.querySelector('.message-body'), parsed.memory); }
      catch (e) { /* 记忆痕迹渲染失败不影响收尾 */ }
    }
    stream.answerEl.classList.remove('streaming-cursor');
    if (!stream.answerContent && !stream.hasImages) {
      stream.answerEl.textContent = parsed.content || '(\u65e0\u54cd\u5e94)';
    }
    if (stream.thinkStartTime && !stream.thinkDone) {
      finalizeThinkArea(stream);
    }
    // 普通的进度提示到这儿收掉；warn（异常/提前结束）必须留着，
    // 否则用户永远不知道这轮为什么断在半截
    if (!stream.statusWarn) {
      stream.statusEl.classList.add('hidden');
    }
    return 'done';
  }
  return null;
}

async function readSSEStream(res, stream) {
  // 读取 SSE 流，返回 'done' | 'error' | null
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';

    for (const line of lines) {
      if (!line.startsWith('data: ')) continue;
      const data = line.slice(6).trim();
      if (!data || data === '[DONE]') continue;

      try {
        const parsed = JSON.parse(data);
        const result = handleStreamEvent(stream, parsed);
        if (result === 'done' || result === 'error') {
          return result;
        }
      } catch (e) {
        // ignore parse errors
      }
    }
  }

  // 流结束但没有显式 done 事件：先看任务还在不在，别一律判「审批作废」。
  // 默认 AGENT_STREAM_STOP_GRACE=0 时后台任务与这条 SSE 是解耦的 ——
  // 断的经常只是连接（切会话、代理断流、刷新），任务还在等用户点确认。
  // 旧实现无条件 markApprovalBarEnded，用户切回来看到的是一张灰掉/失效的卡片，
  // 提交按钮全禁用，只能刷新页面才有机会恢复。
  const _sid = state.streamingSessionId || state.subscribingSessionId;
  const _info = _sid ? state.taskStatuses[_sid] : null;
  const _alive = !!(_info && (_info.status === 'running' || _info.status === 'waiting_approval'));
  if (_alive) {
    markApprovalBarWaiting('连接中断，正在重连；审批仍然有效');
  } else {
    markApprovalBarEnded('连接已结束，审批已作废');
  }
  stream.answerEl.classList.remove('streaming-cursor');
  if (!stream.answerContent) {
    stream.answerEl.textContent = '(\u65e0\u54cd\u5e94)';
  }
  return null;
}

// ===== 订阅正在运行的后台任务（用于切换 session 后重连） =====



// 思考/执行步骤用事件委托：实时行和历史行共用同一套展开逻辑。
document.addEventListener('click', (e) => {
  // 点「思考」这一行：只收这一轮的推理正文，工具行留着（工具本身还有用）
  const head = e.target && e.target.closest ? e.target.closest('.react-step-head') : null;
  if (head) {
    const step = head.closest('.react-step');
    if (step) {
      const collapsed = step.classList.toggle('collapsed');
      head.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    }
    return;
  }
  const row = e.target && e.target.closest ? e.target.closest('.think-step.has-detail') : null;
  if (row) row.classList.toggle('expanded');
});
