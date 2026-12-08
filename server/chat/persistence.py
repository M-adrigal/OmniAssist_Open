"""会话消息持久化、标题生成、压缩与轮末后处理。

写入有三条路径：即时保存（流开始/结束）、后处理（标题/复盘）、兜底（异常中断）。
三者共用 _persist_messages，脱敏只在那一处做。
"""
from agent.logger import get_logger

from server.chat.deps import get_session_store
from server.chat.events import _sanitize_messages

logger = get_logger("chat")


def _persist_messages(session_id, messages, title=None, user_id=None):
    """脱敏 + 截断后持久化会话消息（内存中的原始消息不受影响）。"""
    _save_session_messages(session_id, _sanitize_messages(messages), title, user_id)


def _load_session_messages(session_id: str) -> list:
    from server.database import get_session as db_get_session
    s = db_get_session(session_id)
    if s and s.get("messages"):
        return s["messages"]
    return []


def _save_session_messages(session_id: str, messages: list, title: str = None, user_id: int = None):
    from server.database import update_session_messages
    update_session_messages(session_id, messages, title, user_id)


def _save_user_message_immediate(session_id: str, message: str, user_id: int,
                                 uploaded_files: list = None):
    """立即将用户消息持久化到 DB（流开始时调用，不等待 LLM 响应完成）。

    刷新/断连后用户消息不丢失。后续 _post_process_done 会追加助手消息并更新标题。

    uploaded_files：本轮上传/引用的文件名清单，随消息落库。
    它是「按需注入文档」的依据 —— 没有这份清单，后端无法区分
    哪份文档是哪一轮传的，只能全量注入所有历史文档（token 随文档数线性增长）。
    _sanitize_messages 用 dict(m) 拷贝，该字段会被保留。
    """
    try:
        store = get_session_store()
        existing_msgs = _load_session_messages(session_id)
        _round_files = [str(f).strip() for f in (uploaded_files or []) if f]
        # 防重必须同时比附件清单：连续两张截图都可以没有文字，
        # 只比 content 会把第二张当成重复消息直接丢掉。
        if (existing_msgs and existing_msgs[-1].get("role") == "user"
                and existing_msgs[-1].get("content") == message
                and (existing_msgs[-1].get("uploaded_files") or []) == _round_files):
            logger.debug(f"[IMMEDIATE_SAVE] 用户消息已存在，跳过 (session={session_id})")
            return
        msg = {"role": "user", "content": message}
        if _round_files:
            msg["uploaded_files"] = _round_files
        existing_msgs.append(msg)
        _persist_messages(session_id, existing_msgs, user_id=user_id)
        logger.info(f"[IMMEDIATE_SAVE] 用户消息已立即持久化 (session={session_id}, len={len(existing_msgs)}, files={_round_files})")
    except Exception as e:
        logger.warning(f"[IMMEDIATE_SAVE] 用户消息立即持久化失败 (session={session_id}): {e}")


def _save_assistant_message_immediate(
    session_id: str, answer: str, full_content: str,
    search_info: dict = None, all_thoughts: list = None,
    all_tool_calls: list = None, user_id: int = None, files: list = None,
    images: list = None, human_action: str = None, memory: dict = None,
):
    """立即将助手回复持久化到 DB（流结束时、发 done 之前同步调用）。

    确保用户刷新后助手消息不丢失。标题生成等非关键后处理仍由 _post_process_done 异步完成。
    返回 True 表示已保存（_post_process_done 应跳过重复写入）。
    """
    try:
        existing_msgs = _load_session_messages(session_id)
        # 防重：如果最后一条已是同内容助手消息，跳过
        content = answer or full_content
        if existing_msgs and existing_msgs[-1].get("role") == "assistant" and existing_msgs[-1].get("content") == content:
            logger.debug(f"[IMMEDIATE_SAVE_AST] 助手消息已存在，跳过 (session={session_id})")
            return True
        assistant_msg = {"role": "assistant", "content": content}
        if search_info:
            assistant_msg["search"] = search_info
        if all_thoughts:
            assistant_msg["thought"] = "\n\n".join(all_thoughts)
            # 分步思考：前端按步骤渲染 ReAct 轨迹；旧字段 thought 继续保留兼容
            assistant_msg["thought_steps"] = [str(x)[:8000] for x in all_thoughts[:50]]
        if all_tool_calls:
            assistant_msg["tools"] = all_tool_calls
        if files:
            # 本轮产出的文件（name/path/size/ext）随消息持久化，刷新/重登录后可在对话中还原下载卡片
            assistant_msg["files"] = files
        if memory and memory.get("used"):
            # 这一轮参考了哪几条记忆（前端在回答底部显示，可展开）
            assistant_msg["memory"] = memory
        if images:
            # 图片单独存，前端渲染成气泡内图片（不是下载卡片）
            assistant_msg["images"] = images
        if human_action:
            # 模型明确要求人类操作时，随消息保存，刷新后仍能看到操作卡
            assistant_msg["human_action"] = human_action[:3000]
        existing_msgs.append(assistant_msg)
        _persist_messages(session_id, existing_msgs, user_id=user_id)
        logger.info(f"[IMMEDIATE_SAVE_AST] 助手消息已立即持久化 (session={session_id}, len={len(existing_msgs)}, files={len(files or [])})")
        return True
    except Exception as e:
        logger.warning(f"[IMMEDIATE_SAVE_AST] 助手消息立即持久化失败 (session={session_id}): {e}")
        return False


def _post_process_done(
    session_id: str, store: dict, message: str,
    answer: str, full_content: str,
    search_info: dict, all_thoughts: list,
    all_tool_calls: list, llm, user_id: int, iteration: int,
    _assistant_already_saved: bool = False, human_action: str = "",
):
    """后台任务：保存消息、生成标题、记录任务日志

    若 _assistant_already_saved=True（助手消息已在发 done 前同步写入），
    则仅做标题生成和日志，不再重复写消息。
    """
    if session_id:
        # 以 DB 为权威来源，避免内存 store 与 DB 不同步导致回写时覆盖已保存的助手消息（刷新丢内容）。
        # 即时保存（_save_assistant_message_immediate）只写 DB、不更新内存 store，
        # 故后台后处理绝不能直接用 store[session_id]["messages"] 整体覆盖写回。
        _db_msgs = _load_session_messages(session_id)
        if _db_msgs is None:
            _db_msgs = []

        # 助手消息兜底追加：仅当即时保存未写入 DB 时（避免重复）
        _assistant_content = answer or full_content
        _last = _db_msgs[-1] if _db_msgs else None
        _need_persist = False
        if not _assistant_already_saved and not (
            _last and _last.get("role") == "assistant" and _last.get("content") == _assistant_content
        ):
            assistant_msg = {"role": "assistant", "content": _assistant_content}
            if search_info:
                assistant_msg["search"] = search_info
            if all_thoughts:
                assistant_msg["thought"] = "\n\n".join(all_thoughts)
                assistant_msg["thought_steps"] = [str(x)[:8000] for x in all_thoughts[:50]]
            if all_tool_calls:
                assistant_msg["tools"] = all_tool_calls
            if human_action:
                assistant_msg["human_action"] = human_action[:3000]
            _db_msgs.append(assistant_msg)
            _need_persist = True

        # 标题生成（首两条消息时）并落库
        title = None
        if len(_db_msgs) <= 2:
            title = _generate_title(message, answer or full_content, llm)
            store[session_id]["title"] = title
            _need_persist = True
        if _need_persist:
            for i, m in enumerate(_db_msgs):
                if m.get("role") == "assistant":
                    logger.debug(f"保存消息 msg[{i}] has_thought={bool(m.get('thought'))} has_tools={bool(m.get('tools'))} thought_len={len(m.get('thought',''))} content_len={len(m.get('content',''))}")
            _persist_messages(session_id, _db_msgs, title, user_id)

        if all_tool_calls:
            from agent.task_reviewer import log_task_execution
            failed_tools = [t["name"] for t in all_tool_calls if t.get("error")]
            success = len(failed_tools) == 0
            log_task_execution(
                user_id, message, success,
                tools_used=[t["name"] for t in all_tool_calls],
                tools_failed=failed_tools,
                iterations=iteration + 1,
            )

        # 自动长期记忆：只做异步排队，任何失败都不得影响已完成的回答。
        try:
            from server.memory_auto import schedule_extraction
            schedule_extraction(user_id, session_id)
        except Exception as e:
            logger.debug(f"自动记忆调度失败（已忽略）: {e}")


def _generate_title(user_message: str, assistant_response: str, llm_client) -> str:
    prompt = (
        "请根据以下对话内容，生成一个简短的标题（不超过15个字），"
        "直接返回标题文本，不要加引号或其他修饰：\n\n"
        f"用户: {user_message[:200]}\n"
        f"助手: {assistant_response[:200]}"
    )
    try:
        resp = llm_client.chat(
            [{"role": "user", "content": prompt}], tools=None, source="title"
        )
        title = resp.get("content", "").strip().strip('"').strip("'").strip("。").strip("，")
        if not title:
            return (user_message[:30] + ("..." if len(user_message) > 30 else "")
                    if user_message.strip() else "附件对话")
        return title[:30]
    except Exception:
        return (user_message[:30] + ("..." if len(user_message) > 30 else "")
                if user_message.strip() else "附件对话")


def _compress_if_needed(messages: list, llm_client, config) -> list:
    from agent.agent import SimpleAgent
    context_limit_str = config.get("context_limit", "")
    context_limit_tokens = SimpleAgent._parse_context_limit(context_limit_str)
    if context_limit_tokens == 0:
        return messages
    return SimpleAgent.compress_messages(
        messages, llm_client, context_limit_tokens, source="compress"
    )
