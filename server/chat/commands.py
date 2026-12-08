"""斜杠命令（/help、/reset、/model、/agent thought）。

命令不走模型，因此也不经过分诊与工具筛选；/reset 只打上下文边界标记，
不删历史。
"""
import json

from agent.logger import get_logger

from server.chat.deps import get_dependencies, get_session_store
from server.chat.persistence import _load_session_messages, _persist_messages

logger = get_logger("chat")


async def _handle_command(message: str, session_id: str, user_id: int):
    agent, llm, registry, config, skill_registry = get_dependencies()
    store = get_session_store()

    if agent is None:
        yield f"data: {json.dumps({'type': 'error', 'content': '服务正在初始化中，请稍后再试'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    msg = message.strip()

    if msg == "/help" or msg == "help":
        help_text = """**可用命令：**

| 命令 | 说明 |
|------|------|
| `/help` | 显示此帮助信息 |
| `/reset` | 重置当前对话上下文 |

> 技能管理（创建/更新/删除/查看）已支持自然语言交互，直接在对话中描述需求即可。"""
        yield f"data: {json.dumps({'type': 'token', 'content': help_text})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    if msg == "/reset" or msg == "reset":
        agent.reset()
        # 【不删历史】早期实现是 store[...]["messages"] = [] 直接清空 —— 用户的
        # 对话记录会连同上下文一起消失，翻不回去（2026-10-24 反馈「重置后之前的
        # 上下文丢失」）。现在改成在最后一条 /reset 消息上打标记：界面保留完整历史，
        # 送模型时只取最后一个标记之后的消息（见 below 的 _ctx_start）。
        if session_id:
            try:
                _msgs = _load_session_messages(session_id) or []
                _marked = False
                for _m in reversed(_msgs):
                    if (isinstance(_m, dict) and _m.get("role") == "user"
                            and (_m.get("content") or "").strip().lower() in ("/reset", "reset")):
                        _m["context_reset"] = True
                        _marked = True
                        break
                if not _marked:
                    # 立即持久化线程可能还没把 /reset 这条写进去，兜底加一条边界标记
                    _msgs.append({"role": "system", "content": "上下文已重置",
                                  "context_reset": True})
                _persist_messages(session_id, _msgs, user_id=user_id)
                if session_id in store:
                    store[session_id]["messages"] = _msgs
            except Exception as e:
                logger.warning(f"/reset 标记上下文边界失败 (session={session_id}): {e}")
        yield f"data: {json.dumps({'type': 'token', 'content': '上下文已重置。历史记录仍保留在会话里，之后的对话不会再引用它。'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    if msg == "/model show":
        from server.database import resolve_model_config
        cfg = resolve_model_config(user_id)
        text = (
            f"**当前模型配置：**\n\n"
            f"- 模型名称：`{cfg.get('model_name', '(未设置)')}`\n"
            f"- Base URL：`{cfg.get('base_url', '(未设置)')}`\n"
            f"- API Key：{cfg.get('api_key_masked', '(未设置)')}\n"
            f"- 上下文限制：{cfg.get('context_limit') or '使用模型最大上下文'}\n"
            f"- 配置类型：{cfg.get('config_type', 'none')}"
        )
        yield f"data: {json.dumps({'type': 'token', 'content': text})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    if msg.startswith("/model set") or msg.startswith("/model update"):
        yield f"data: {json.dumps({'type': 'token', 'content': '请在左侧设置面板 → **模型配置** 中配置模型参数。'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    if msg.startswith("/agent thought"):
        parts = msg.split(maxsplit=2)
        arg = parts[2].strip().lower() if len(parts) > 2 else ""
        if arg in ("on", "off"):
            mode = "high" if arg == "on" else "low"
            agent.set_thinking_mode(mode)
            try:
                from server.database import save_model_config
                save_model_config(user_id, thinking_mode=mode)
            except Exception:
                pass
            status = "开启" if arg == "on" else "关闭"
            yield f"data: {json.dumps({'type': 'token', 'content': f'思考过程显示已{status}。'})}\n\n"
        else:
            yield f"data: {json.dumps({'type': 'token', 'content': '用法：`/agent thought on` 或 `/agent thought off`'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return

    return
