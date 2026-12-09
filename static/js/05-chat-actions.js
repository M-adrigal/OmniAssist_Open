/* 05-chat-actions.js
 * 对话动作：任务订阅、发送消息、重新生成、停止生成
 *
 * 由 static/app.js 拆分而来（原第 2012-2299 行，共 4980 行）。
 * 拆分方式：连续切分 + 按原顺序加载，行为与拆分前等价。
 * ⚠️ 本文件与其它 js/ 文件共享全局作用域（无模块系统），
 *    新增符号前请确认不与其它文件重名（可用 scripts/check_static.py 的 JS 重名检查）。
 */
async function subscribeToTask(sessionId) {
  const taskInfo = state.taskStatuses[sessionId];
  if (!taskInfo) return;

  // 添加用户消息到 DOM。刷新重连时历史里已经有这条用户消息，不能再补一条。
  const sc = state.sessionContainers[sessionId];
  if (sc) {
    const welcome = sc.element.querySelector('.welcome-message');
    if (welcome) welcome.remove();
    const _msg = String(taskInfo.user_message || '').slice(0, 100);
    const _already = Array.from(sc.element.querySelectorAll('.message.user'))
      .some(el => String(el.dataset.rawMessage || '').slice(0, 100) === _msg);
    if (!taskInfo.hidden && !_already) appendMessage('user', taskInfo.user_message, null, sc.element);
  }

  // 创建助手容器（确保 currentSessionId 正确）
  const prevSessionId = state.currentSessionId;
  state.currentSessionId = sessionId;
  const stream = createAssistantContainer();
  state.currentSessionId = prevSessionId;

  // 不设置 state.isStreaming — 允许用户在其他 session 发送消息
  // 仅标记当前正在订阅任务
  state.subscribingSessionId = sessionId;
  if (typeof previewDockSetStreaming === 'function') previewDockSetStreaming(true);
  if (state.currentSessionId === sessionId) {
    $('#btn-send').classList.add('streaming');
    $('#btn-send').title = '\u4efb\u52a1\u6267\u884c\u4e2d';
  }

  try {
    const res = await fetch(`/api/chat/subscribe/${sessionId}`);
    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || res.statusText);
    }

    await readSSEStream(res, stream);

    // 后续处理：本地立即落状态
    if (state.taskStatuses[sessionId]) {
      state.taskStatuses[sessionId].status = 'completed';
    }
    if (state.currentSessionId !== sessionId) {
      state.completedBgSessions.add(sessionId);
    } else {
      state.acknowledgedTasks.add(sessionId);
      _saveAcknowledged();
      state.completedBgSessions.delete(sessionId);
    }
    await loadSessions();
    if (state.sessionContainers[sessionId]) {
      state.sessionContainers[sessionId].stream = null;
    }
  } catch (e) {
    console.error('\u8ba2\u9605\u4efb\u52a1\u5931\u8d25:', e);
    stream.answerEl.textContent = '\u8ba2\u9605\u5931\u8d25: ' + e.message;
    stream.answerEl.classList.remove('streaming-cursor');
  } finally {
    state.subscribingSessionId = null;
    if (typeof previewDockSetStreaming === 'function') previewDockSetStreaming(false);
    if (state.currentSessionId === sessionId) {
      $('#btn-send').classList.remove('streaming');
      $('#btn-send').title = '\u53d1\u9001';
    }
  }
}

// 发送锁：新建会话、append 气泡、真正进入流式之前有 await，双击/回车+点击
// 会在 state.isStreaming 还没置位时各进来一次，造成同一条消息发两遍。
let _sendLock = false;

async function sendMessage() {
  if (_sendLock) return;
  _sendLock = true;
  try {
    await _sendMessageInner();
  } finally {
    _sendLock = false;
  }
}

async function _sendMessageInner() {
  const input = $('#chat-input');
  const message = input.value.trim();
  // 允许「只发附件」：截图/文档本身就是一轮消息，不强制用户再敲文字。
  const _pendingAttachments = [...(state.attachedFiles || [])].filter(f => f && f.filename);
  if (!message && _pendingAttachments.length === 0) return;
  // 发新消息就停朗读：否则上一条回答还在念，和新的流式输出抢注意力
  ttsStop();
  // 只阻止在当前正在流式输出的 session 发送消息（允许在其他 session 发送）
  if (state.isStreaming && state.streamingSessionId === state.currentSessionId) {
    showToast('当前任务正在执行中，请等待完成或点击发送按钮暂停', 'warning');
    return;
  }
  // 检查当前 session 是否有后台运行的任务
  const _taskInfo = state.taskStatuses[state.currentSessionId];
  if (_taskInfo && _taskInfo.status === 'running') {
    showToast('该会话有正在执行的任务，请等待完成', 'warning');
    return;
  }

  if (/^\/agent\s+thought\s+(on|off)/i.test(message)) {
    showToast('请使用模型菜单里的「深度思考」切换', 'info');
    return;
  }

  input.value = '';
  input.style.height = 'auto';
  hideCommandSuggestions();

  // 草稿态（点了「新建对话」但还没说话）：直到这一刻才真正建会话。
  // 标题先用这句话顶着，后端拿到第一轮问答后会归纳成 15 字以内的短标题，
  // 侧栏随后由 _scheduleTitleRefresh 刷新过来。
  if (!state.currentSessionId) {
    try {
      const _attachTitle = _pendingAttachments.some(f => f.type === 'image') ? '图片对话' : '文件对话';
      const s = await API.post('/api/sessions', { title: message ? _titleFromMessage(message) : _attachTitle, workspace_id: state.draftWorkspaceId || null });
      if (s.workspace_id) state.currentWorkspaceId = s.workspace_id;
      // 必须在 appendMessage 之前：把草稿容器直接改挂到新 id，别新建第二个容器
      _adoptDraftContainer(s.id);
      state.currentSessionId = s.id;
      if (typeof applyDefaultPermissionForSession === 'function') {
        await applyDefaultPermissionForSession(s.id);
      }
      refreshChatModelBadge();
      // 草稿落库了：从这一刻起底部才显示 token 统计（新建会话时是空的）
      tokenUsageRefresh(false);
      _saveCurrentSessionId();
      await loadSessions();
      if (typeof loadWorkspaces === 'function') await loadWorkspaces();
      updateChatTitle();
      refreshTrustState();
    } catch (e) {
      showToast('创建会话失败: ' + e.message, 'error');
      // 输入框内容已经清空过一次，这里放回去 —— 否则用户敲的字随创建失败一起没了
      if (!input.value.trim()) {
        input.value = message;
        // 重新派发 input：自动增高与命令补全都挂在它上面，只赋值高度不会跟上
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
      return;
    }
  }

  appendMessage('user', message);

  // 【单一来源】气泡里画什么、请求体里报什么，必须是同一个数组。
  // 之前两处各取一次 state.attachedFiles，一旦其中一处多/少了项，就会出现
  // 「气泡上有两个图片、请求里一个都没有」这种情况（用户 2026-10-24 反馈）。
  // 过滤掉没有文件名的项：这类项既画不出 chip，也给不出请求体，留着只会制造错觉。
  const currentAttachments = _pendingAttachments;
  const _isCommand = /^\/(reset|help)\b/i.test((message || '').trim());

  if (_isCommand) {
    // 斜杠命令与附件无关。不清的话附件会在输入框里一直挂着，
    // 下一条普通消息就被"粘"上去了 —— 用户明明没粘贴却带了图。
    if (currentAttachments.length || (state.attachedFiles || []).length) clearAttachedFiles();
    await _runChatTurn(message, []);
    return;
  }

  // 附件（含图片缩略图）直接交给 appendMessage 渲染，不再二次拼接 DOM ——
  // 之前这里和 appendMessage 各写了一份 chip 模板，改一处就会两处不一致。
  if (currentAttachments.length > 0) {
    const lastMsg = getActiveContainer().element.lastElementChild;
    if (lastMsg && lastMsg.classList.contains('user')) {
      const areaEl = lastMsg.querySelector('.answer-area');
      if (areaEl) areaEl.insertAdjacentHTML('beforeend', renderAttachmentChips(currentAttachments));
    }
    clearAttachedFiles();
  }
  console.info('[ATTACH] 本轮上报', currentAttachments.map(f => f.filename));

  await _runChatTurn(message, currentAttachments);
}

// ===== 一轮「提问 → 流式回答」 =====
// 发新消息和重新生成共用这一段：两者只差"调用前要不要先插一条用户气泡"。
// 重新生成时气泡已经在页面上（后端也把这条用户消息重新追加了一次），所以不能再插。
// attachments：本轮上传的文件（含图片）。重新生成时没有"本轮上传"，传空数组即可
// ——历史消息不记录原轮上传清单，全发就会回到"图片叠加上传"的老 bug。
async function _runChatTurn(message, attachments = []) {
  // 这一轮是不是该会话的第一轮 —— 决定结束时要不要等后端归纳出的标题。
  // 判据是「容器里只有一条用户消息、还没有任何回答」：调用方已经把用户气泡插好了，
  // 所以不能用「消息数为 0」。重新生成单轮会话也命中这条，标题确实会重新归纳。
  const _box = getActiveContainer().element;
  const _firstTurn = _box.querySelectorAll('.message.user').length === 1
    && !_box.querySelector('.message.assistant');
  const stream = createAssistantContainer();
  _sessionFiles = new Map();  // 新一轮对话，清空会话文件映射
  state.isStreaming = true;
  state.streamingSessionId = state.currentSessionId;
  if (typeof previewDockSetStreaming === 'function') previewDockSetStreaming(true);
  $('#btn-send').classList.add('streaming');
  $('#btn-send').title = '停止生成';
  // 标题栏下的悬浮头像：一开跑就浮出来，之后的姿态由 SSE 事件接管
  botAvatarFloatShow('thinking');
  // 这一轮怎么结束的：finally 里据此决定是庆祝、示警还是直接收
  let _turnEnd = 'done';

  abortController = new AbortController();
  const streamSessionId = state.currentSessionId;
  if (state.pendingFinalSync) state.pendingFinalSync.delete(streamSessionId);

  // 乐观标记为运行中：立刻切走时也能看到转圈，不用等轮询
  state.taskStatuses[streamSessionId] = {
    status: 'running',
    user_message: message,
    started_at: Date.now() / 1000,
  };
  state.acknowledgedTasks.delete(streamSessionId);
  state.completedBgSessions.delete(streamSessionId);
  _saveAcknowledged();

  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: state.currentSessionId,
        message: message,
        web_search: state.webSearch,
        show_thought: thinkShowsContent(),
        selected_skills: state.selectedSkills || [],
        selected_agents: state.selectedAgents || [],
        // 本轮新上传的文件名（发完清空）。后端据此只把本轮图片送入多模态，
        // 避免会话上传目录里历史图片被反复重发（叠加）。
        uploaded_files: (attachments || []).map(f => f.filename).filter(Boolean),
      }),
      signal: abortController.signal,
    });

    if (res.status === 409) {
      const err = await res.json();
      showToast(err.detail || '该会话有正在执行的任务', 'warning');
      // 移除空的助手容器
      stream.container.remove();
      _turnEnd = 'abort';   // 没开始跑，别给"完成"的庆祝动画
      return;
    }

    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || res.statusText);
    }

    const _streamResult = await readSSEStream(res, stream);
    // 没收到 done 就 EOF：任务可能还在后台跑，先登记；由轮询/完成兜底同步历史。
    if (_streamResult === null && state.pendingFinalSync) {
      state.pendingFinalSync.add(streamSessionId);
    }

    // 操作行等流结束才补：内容还在长的时候挂上去，会被每一帧顶一次位置
    if (stream.answerContent) {
      ttsRememberText(stream.container, stream.answerContent);
      attachMsgActions(stream.container);
      syncMsgActions(stream.container.parentElement);
    }

    // 后续处理：本地立即落状态，不等轮询
    if (state.taskStatuses[streamSessionId]) {
      state.taskStatuses[streamSessionId].status = 'completed';
    }
    if (streamSessionId === state.currentSessionId) {
      // 用户就在这个 session，结果已可见，不留气泡
      state.acknowledgedTasks.add(streamSessionId);
      _saveAcknowledged();
      state.completedBgSessions.delete(streamSessionId);
    } else {
      state.completedBgSessions.add(streamSessionId);
    }
    if (state.backgroundStreamSessionId === streamSessionId) {
      state.backgroundStreamSessionId = null;
    }
    await loadSessions();
    if (_firstTurn) _scheduleTitleRefresh(streamSessionId);
    if (state.sessionContainers[streamSessionId]) {
      state.sessionContainers[streamSessionId].stream = null;
    }
  } catch (e) {
    if (e.name === 'AbortError') {
      _turnEnd = 'abort';
      stream.answerEl.classList.remove('streaming-cursor');
      if (!stream.answerContent) {
        stream.answerEl.textContent = '(\u5df2\u505c\u6b62\u751f\u6210)';
      }
      return;
    }
    _turnEnd = 'error';
    stream.answerEl.textContent = '\u8bf7\u6c42\u5931\u8d25: ' + e.message;
    stream.answerEl.classList.remove('streaming-cursor');
    showToast('\u53d1\u9001\u5931\u8d25: ' + e.message, 'error');
  } finally {
    // 本轮若改了技能/MCP，已打开的面板就地刷新（不用 F5）
    try { refreshPanelsAfterTurn(stream); } catch (e) { /* 刷新失败不影响收尾 */ }
    botAvatarFloatSettle(_turnEnd);
    // 本轮已把上下文快照写进后端，刷新底部状态栏；只刷当前会话，后台任务不抢显示
    if (state.currentSessionId === streamSessionId) {
      ctxUsageRefresh();
      // 本轮用量已落库，累计数字要跟着涨一次
      tokenUsageRefresh(false);
    }
    state.isStreaming = false;
    state.streamingSessionId = null;
    if (typeof previewDockSetStreaming === 'function') previewDockSetStreaming(false);
    // 任务有产出就自动展开右侧预览坞，直接看到成品（2026-12-08）。
    // 坞已经开着时不抢用户正在看的内容；只有关着才自动开。
    try {
      if (stream && stream.pendingPreview && state.currentSessionId === streamSessionId) {
        const _pf = stream.pendingPreview;
        stream.pendingPreview = null;
        if (typeof previewDockAutoOpen === 'function') previewDockAutoOpen(_pf);
      }
    } catch (e) { /* 自动预览失败不影响收尾 */ }
    $('#btn-send').classList.remove('streaming');
    $('#btn-send').title = '\u53d1\u9001';
    abortController = null;
  }
}

// ===== 本轮改过配置类数据后，把已打开的面板就地刷新 =====
// 模型/技能/MCP 的增删改是 Agent 在对话里做的（create_user_skill、mcp_add…），
// 面板数据是打开时拉的快照，不刷新的话用户得按 F5 才看得到变化 ——
// 2026-12-03 反馈里的「新增/删除后要刷新页面」。这里在每轮结束时按本轮
// 实际调用过的工具决定要不要重拉，代价只有真的是这类操作时才发请求。
const _SKILL_PANEL_TOOLS = new Set([
  'create_user_skill', 'update_user_skill', 'delete_user_skill',
  'restore_user_skill', 'install_skill_template', 'sync_skills_to_db',
  'cleanup_trashed_skills',
]);

function refreshPanelsAfterTurn(stream) {
  const names = new Set(((stream && stream.tools) || [])
    .map(t => String((t && t.name) || '')).filter(Boolean));
  if (!names.size) return;

  const skillTouched = Array.from(names).some(n => _SKILL_PANEL_TOOLS.has(n));
  if (skillTouched) {
    const modal = $('#modal-skills');
    if (modal && !modal.classList.contains('hidden') && typeof loadSkills === 'function') {
      loadSkills();
    }
    if (_skillPanelOpen && typeof loadSkillPanel === 'function') loadSkillPanel();
    // 删掉的技能不能继续挂在「本轮选用」上，否则下一句会带一个不存在的名字
    if (Array.isArray(state.selectedSkills) && state.selectedSkills.length) {
      const alive = new Set([
        ...(_skillPanelData.user || []), ...(_skillPanelData.system || []),
      ].map(s => s.name || s.skill_name));
      const before = state.selectedSkills.length;
      state.selectedSkills = state.selectedSkills.filter(n => alive.has(n));
      if (state.selectedSkills.length !== before && typeof renderFileChips === 'function') {
        renderFileChips();
      }
    }
  }

  if (names.has('mcp_add') && typeof mcpLoad === 'function') {
    mcpLoad();
  }
}

// 重新生成是"先删后写"，并发点两次会把上一轮也删掉，所以加锁，连点只认一次
let _regenerating = false;

async function regenerateLastTurn() {
  const sid = state.currentSessionId;
  if (!sid || _regenerating) return;
  ttsStop();
  if (state.isStreaming && state.streamingSessionId === sid) {
    showToast('正在生成中，请等待完成', 'warning');
    return;
  }
  const taskInfo = state.taskStatuses[sid];
  if (taskInfo && taskInfo.status === 'running') {
    showToast('该会话有正在执行的任务，请等待完成', 'warning');
    return;
  }

  _regenerating = true;
  try {
    // 重新生成不携带图片：会话上传目录跨轮累积，历史消息也不记录"原轮上传了哪些图"，
    // 无法安全还原（全发就回到叠加 bug）。原消息带图时明确告知，绝不静默降级。
    const _lastUserAttach = Array.from(
      document.querySelectorAll('.message.user .msg-attachments')
    ).pop();
    if (_lastUserAttach && Array.from(_lastUserAttach.querySelectorAll('.msg-attach-tag'))
        .some(t => /\.(png|jpe?g|gif|webp|bmp)$/i.test(t.textContent || ''))) {
      showToast('重新生成不携带原消息中的图片，如需模型看图请在新消息里重新上传', 'warning');
    }
    // 先让后端把「最后一条用户消息之后的回复」从历史里删掉，再拿回那条消息重跑。
    // 顺序不能反：万一请求失败，历史还是完整的，页面上也不该已经少了一条回答。
    let payload;
    try {
      payload = await API.post(`/api/chat/regenerate/${sid}`, {});
    } catch (e) {
      showToast('重新生成失败: ' + e.message, 'error');
      return;
    }

    const container = getActiveContainer().element;
    const msgs = Array.from(container.querySelectorAll('.message'));
    let lastUser = -1;
    msgs.forEach((el, idx) => { if (el.classList.contains('user')) lastUser = idx; });
    msgs.slice(lastUser + 1).forEach(el => el.remove());
    syncMsgActions(container);

    await _runChatTurn(payload.message);
  } finally {
    _regenerating = false;
  }
}

async function stopGeneration() {
  const sessionId = state.streamingSessionId || state.subscribingSessionId;
  // 1. 中止前端 fetch 读取
  if (abortController) {
    abortController.abort();
  }
  // 2. 通知后端取消后台任务
  if (sessionId) {
    // 以前这里不看 res.ok：后端因为「等审批中不算 running」返回 400 时，
    // 前端照样把本地状态改成 failed、转圈消失，下一轮轮询又变回 running ——
    // 用户看到的现象就是「点了停止没用，任务还在跑」，而且没有任何提示。
    let _stopOk = true;
    try {
      const res = await fetch(`/api/chat/stop/${sessionId}`, { method: 'POST' });
      // 404 = 后端已经没有这个任务了，等价于「已停止」
      if (!res.ok && res.status !== 404) {
        _stopOk = false;
        const err = await res.json().catch(() => ({}));
        showToast('停止失败：' + (err.detail || ('HTTP ' + res.status)), 'error');
      }
    } catch (e) {
      _stopOk = false;
      showToast('停止请求没有送达后端：' + e.message, 'error');
    }
    if (!_stopOk) {
      // 没停下就别动本地状态，否则界面显示"已停"而任务还在后台执行
      renderSessions();
      return;
    }
    // 3. 立即更新前端状态，隐藏运行指示器
    if (state.taskStatuses[sessionId]) {
      state.taskStatuses[sessionId].status = 'failed';
    }
    state.acknowledgedTasks.add(sessionId);
    _saveAcknowledged();
    state.completedBgSessions.delete(sessionId);
    renderSessions();
  }
}

// ===== 文件上传 =====
