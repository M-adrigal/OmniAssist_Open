"""SSE 事件构造与消息脱敏。

从 server/routes/chat.py 拆出：只放不依赖业务状态的纯函数——
密钥脱敏、长度截断、多模态内容归一、工具参数展示脱敏，以及 SSE 帧构造。
"""
import json
import re


# 参数脱敏：密钥类字段不展示明文，超长字符串截断
_SECRET_KEY_HINTS = ("password", "secret", "key", "token", "api_key", "apikey", "credential")


def _mask_tool_args(name: str, args: dict) -> dict:
    masked = {}
    for k, v in (args or {}).items():
        if any(h in str(k).lower() for h in _SECRET_KEY_HINTS):
            masked[k] = "******"
        elif isinstance(v, str) and len(v) > 300:
            masked[k] = v[:300] + f"... (截断，共 {len(v)} 字符)"
        else:
            masked[k] = v
    return masked


_MAX_THOUGHT = 2000
_MAX_TOOL_RESULT = 3000
_MAX_ANSWER = 20000
_MAX_SEARCH = 1500

_SECRET_PATTERNS = [
    re.compile(r'(?i)(api[_-]?key|secret|token|access[_-]?key|private[_-]?key|authorization|bearer|password|passwd)\s*[:=]\s*["\']?([^\s"\',}{]{6,})'),
    re.compile(r'(?i)\b(sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|glpat-[0-9a-zA-Z_-]{16,}|AKIA[0-9A-Z]{16})\b'),
    re.compile(r'(?i)\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b'),
]


def _redact_secrets(text):
    """将常见密钥形态替换为 ***REDACTED***（幂等，多次调用安全）。"""
    if not isinstance(text, str):
        return text
    for pat in _SECRET_PATTERNS:
        text = pat.sub("***REDACTED***", text)
    return text


def _sanitize_tool_call(t):
    if not isinstance(t, dict):
        return t
    nt = dict(t)
    name = nt.get("name", "")
    if "arguments" in nt:
        nt["arguments"] = _mask_tool_args(name, nt["arguments"]) if isinstance(nt.get("arguments"), dict) else nt["arguments"]
    if "result" in nt:
        nt["result"] = _redact_secrets(str(nt["result"]))[:_MAX_TOOL_RESULT]
    return nt


def _sanitize_search(s):
    if not isinstance(s, dict):
        return s
    ns = dict(s)
    if ns.get("results"):
        ns["results"] = _redact_secrets(str(ns["results"]))[:_MAX_SEARCH]
    if ns.get("query"):
        ns["query"] = _redact_secrets(str(ns["query"]))[:_MAX_SEARCH]
    return ns


def _content_to_text(content) -> str:
    """把消息 content 归一成纯文本（用于脱敏落库与历史渲染）。

    多模态消息的 content 是块数组（[{"type":"text",...},{"type":"image_url",...}]），
    若直接 str(content) 会把整个结构压成一个字符串再被截断——既破坏图片，
    又会生成一堆无意义文本。这里只取文本块；**图片块一律不落库**：
    图片每次请求都从磁盘实时重建，库里不需要留第二份副本。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for seg in content:
            if isinstance(seg, dict) and isinstance(seg.get("text"), str):
                parts.append(seg["text"])
        return "\n".join(parts)
    return str(content)


def _sanitize_messages(messages):
    """返回脱敏 + 截断后的消息副本，不修改入参（内存中的原始消息保持完整用于渲染）。"""
    out = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        nm = dict(m)
        role = m.get("role")
        if role == "assistant":
            if m.get("thought"):
                nm["thought"] = _redact_secrets(str(m["thought"]))[:_MAX_THOUGHT]
            if m.get("reasoning_content"):
                nm["reasoning_content"] = _redact_secrets(str(m["reasoning_content"]))[:_MAX_THOUGHT]
            if isinstance(m.get("thought_steps"), list):
                nm["thought_steps"] = [
                    _redact_secrets(str(x))[:_MAX_THOUGHT] for x in m["thought_steps"][:50]
                ]
            if m.get("content"):
                nm["content"] = _redact_secrets(_content_to_text(m["content"]))[:_MAX_ANSWER]
            if m.get("tools"):
                nm["tools"] = [_sanitize_tool_call(t) for t in m["tools"]]
        elif role == "tool":
            if m.get("content"):
                nm["content"] = _redact_secrets(_content_to_text(m["content"]))[:_MAX_TOOL_RESULT]
        elif role == "user":
            if m.get("content"):
                nm["content"] = _redact_secrets(_content_to_text(m["content"]))[:_MAX_ANSWER]
        if m.get("search"):
            nm["search"] = _sanitize_search(m["search"])
        out.append(nm)
    return out


def sse(event: dict) -> str:
    """把事件字典编码成一帧 SSE。

    统一出口的意义：事件名/字段/版本只需在一处演进，前端契约检查
    （tests/check_contract.py）也能对着同一份定义看。
    """
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
