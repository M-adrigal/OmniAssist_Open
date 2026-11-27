"""会话上下文用量统计（状态栏数据源）。

口径对齐 Claude Code 那类「上下文已用 45%」：
  system_tokens   —— 本轮拼好的系统提示词（含技能说明、记忆、文档索引）
  tools_tokens    —— 本轮实际下发的工具定义
  messages_tokens —— 真正送进模型的对话消息（/reset 之前的会被 _context_messages 摘掉）
  context_limit   —— 当前生效模型的上下文窗口

真实值：chat.py 在组装好 chat_messages 后调 record_context_usage() 写入请求级
session store（不落库，重启即散 —— 它只是「最近一次请求长什么样」的快照）。
兜底值：没有实时数据时（会话刚加载、服务刚重启）按库里原文估算，不显示假数字。

token 估算复用 SimpleAgent._estimate_tokens —— 与压缩阈值同一把尺子，
避免「状态栏说 45%、压缩却按另一套口径触发」。
"""

import json
import threading

from agent.agent import SimpleAgent

# {session_id: {system_tokens, tools_tokens, messages_tokens, ...}}
_store: dict = {}
_lock = threading.Lock()


def record_context_usage(session_id: str, chat_messages: list, tools: list = None,
                         context_limit: int = 0, model: str = "") -> dict:
    """记录本轮真实发送的上下文构成。chat.py 在 LLM 调用前调用。"""
    if not session_id:
        return {}
    if not isinstance(chat_messages, list) or not chat_messages:
        return {}
    system_tokens = 0
    history = []
    for i, m in enumerate(chat_messages):
        t = SimpleAgent._estimate_tokens([m])
        if i == 0 and m.get("role") == "system":
            system_tokens = t
        else:
            history.append(m)
    tool_tokens = 0
    if tools:
        try:
            tool_tokens = len(json.dumps(tools, ensure_ascii=False)) // 4 + 1
        except (TypeError, ValueError):
            tool_tokens = 0
    data = {
        "system_tokens": system_tokens,
        "tools_tokens": tool_tokens,
        "messages_tokens": SimpleAgent._estimate_tokens(history),
        "context_limit": int(context_limit or 0),
        "model": model or "",
        "real": True,
    }
    with _lock:
        _store[session_id] = data
    return data


def get_context_usage(session_id: str, messages: list = None, context_limit: int = 0,
                      model: str = "") -> dict:
    """读取状态快照；没有快照时用库里原文估算（real=False，前端据此标注「估算」）。"""
    with _lock:
        data = dict(_store.get(session_id) or {})
    if data:
        return data
    limit = int(context_limit or 0)
    history = [m for m in (messages or []) if m.get("role") != "system"]
    return {
        "system_tokens": 0,
        "tools_tokens": 0,
        "messages_tokens": SimpleAgent._estimate_tokens(history),
        "context_limit": limit,
        "model": model or "",
        "real": False,
    }


def clear_context_usage(session_id: str = None):
    """会话删除/新建时清理，避免上下文快照串到复用同一 id 的新会话。"""
    with _lock:
        if session_id:
            _store.pop(session_id, None)
        else:
            _store.clear()
