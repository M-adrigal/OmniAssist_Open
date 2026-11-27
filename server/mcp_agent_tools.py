"""让 agent 自己看得见、探得动、加得上 MCP 服务。

## 为什么需要这组工具

用户把一份 MCP 服务的说明文档丢进对话时，模型手上没有任何关于「这个平台的 MCP 配在
哪、改了要不要重启」的信息，只能照着文档里的通用说法回答「改完重启客户端」。而这个
平台的配置全在数据库里、每轮对话对账一次，**根本不需要重启**。信息缺口不补，模型就
会用别家的常识回答我们的产品。

## 权限边界（三件事只做一半）

- `mcp_list`：只列**自己的**服务
- `mcp_probe`：给地址或命令，连一次看它有什么工具。**不落库、不注册、不收凭据**
- `mcp_add`：可以建一条，但**建出来是关闭的**，且不接受凭据。启用和填密钥留给用户

理由和评审结论一致：探测是信息查询，可以放开；「让模型自己安装新工具并启用」等于让
它自己扩权，这条线不能碰。

## 本地命令型只对管理员

`command` 型会在这台机器上执行命令，和 `sandbox` 的隔离模型是两回事。所以工具层也
要拦一道 —— 路由层已经拦了，但模型可能绕过界面直接调工具。
"""

import shlex

from agent.mcp_client import probe_server
from agent.logger import get_logger
from server import mcp_diagnose, mcp_store

logger = get_logger(__name__)

_PROBE_TIMEOUT = 15.0
_MAX_TOOLS_IN_REPLY = 40


def _is_admin(user_id) -> bool:
    try:
        from server.database import get_user_role
        return get_user_role(int(user_id)) == "admin"
    except Exception:
        return False


def _where(server: dict) -> str:
    """一行能看懂的「连的是什么」。"""
    if (server.get("transport") or "http") == "stdio":
        parts = [server.get("command") or ""] + [str(a) for a in (server.get("args") or [])]
        return shlex.join([p for p in parts if p]) or "（没填命令）"
    return server.get("url") or ""


def mcp_list(_user_id=None) -> str:
    """列出当前用户能看到的 MCP 服务及其状态。"""
    uid = int(_user_id or 0)
    if not uid:
        return "Error: 无法确定当前用户"
    try:
        servers = mcp_store.list_servers(uid)
    except Exception as e:
        return f"Error: 读取 MCP 服务失败：{e}"
    if not servers:
        return "当前没有任何 MCP 服务（用户还没有添加过）。"

    lines = []
    for s in servers:
        state = "已开启" if s.get("active") else ("未开启" if not s.get("mine_enabled") else "平台已停用")
        kind = "本地命令" if (s.get("transport") or "http") == "stdio" else "远程地址"
        lines.append(f"- {s['alias']}｜{kind}｜{state}｜{s['tool_count']} 个工具｜{_where(s)}")
        if s.get("last_error"):
            lines.append(f"  最近一次问题：{s['last_error']}")
    lines.append("")
    lines.append("开关、密钥、地址都在界面的「MCP 服务」里改，改完下一句话就生效，不需要重启。")
    return "\n".join(lines)


def mcp_probe(target: str = "", _user_id=None, **_kw) -> str:
    """探一个地址或一行本地命令，回报它能提供哪些工具。不写库、不注册。"""
    uid = int(_user_id or 0)
    text = (target or "").strip()
    if not text:
        return "Error: 需要给一个地址（http/https）或一行本地命令"

    if text.lower().startswith(("http://", "https://")):
        server = {"transport": "http", "url": mcp_store.sanitize_url(text)}
        if not server["url"]:
            return "Error: 地址必须以 http:// 或 https:// 开头"
    else:
        if not _is_admin(uid):
            return ("Error: 本地命令型服务只对管理员开放（它会在这台机器上执行命令）。"
                    "如果你只是想知道这个服务提供什么工具，可以让管理员来探测。")
        try:
            parts = shlex.split(text)
        except ValueError as e:
            return f"Error: 命令写法有问题：{e}"
        if not parts:
            return "Error: 命令不能为空"
        server = {"transport": "stdio", "command": parts[0], "args": parts[1:]}

    try:
        result = mcp_diagnose.classify(probe_server(server, timeout=_PROBE_TIMEOUT))
    except Exception as e:
        return f"Error: 探测失败：{e}"

    if not result.get("ok"):
        hint = result.get("hint") or {}
        parts = [f"没连上：{hint.get('title') or result.get('error') or '未知原因'}"]
        if hint.get("detail"):
            parts.append(hint["detail"])
        return "\n".join(parts)

    tools = result.get("tools") or []
    if not tools:
        return "连上了，但对方没有提供任何工具（可能只是个资料型服务）。"

    lines = [f"连上了，共 {len(tools)} 个工具："]
    for t in tools[:_MAX_TOOLS_IN_REPLY]:
        desc = (t.get("description") or "").strip().replace("\n", " ")[:120]
        lines.append(f"- {t.get('name')}：{desc}" if desc else f"- {t.get('name')}")
    if len(tools) > _MAX_TOOLS_IN_REPLY:
        lines.append(f"（还有 {len(tools) - _MAX_TOOLS_IN_REPLY} 个未列出）")
    lines.append("")
    lines.append("要接入的话，用 mcp_add 建一条，或者让用户自己在「MCP 服务」里加。")
    return "\n".join(lines)


def mcp_add(alias: str = "", target: str = "", risk_level: str = "read",
            _user_id=None, **_kw) -> str:
    """新增一条 MCP 服务，**默认关闭**，不接受凭据。"""
    uid = int(_user_id or 0)
    if not uid:
        return "Error: 无法确定当前用户"

    clean_alias = mcp_store.sanitize_alias(alias)
    if not clean_alias:
        return "Error: 名字不能为空，只能用字母、数字、下划线"
    if mcp_store.alias_taken(clean_alias, uid):
        return f"Error: 已经有一个叫 {clean_alias} 的服务了"

    text = (target or "").strip()
    if not text:
        return "Error: 需要给地址或一行本地命令"

    if text.lower().startswith(("http://", "https://")):
        url = mcp_store.sanitize_url(text)
        if not url:
            return "Error: 地址必须以 http:// 或 https:// 开头"
        transport, command, args = "http", "", []
    else:
        if not _is_admin(uid):
            return "Error: 本地命令型服务只对管理员开放"
        try:
            parts = shlex.split(text)
        except ValueError as e:
            return f"Error: 命令写法有问题：{e}"
        transport, command, args = "stdio", parts[0], parts[1:]

    try:
        server_id = mcp_store.add_server(
            alias=clean_alias, url=url, owner_user_id=uid,
            display_name=clean_alias,
            risk_level=risk_level,
            auth_type="none",
            transport=transport, command=command, args=args,
        )
    except Exception as e:
        return f"Error: 写入失败：{e}"

    logger.info(f"agent 新增 MCP 服务: {clean_alias} ({transport}) id={server_id}")
    tail = "这个服务是关闭状态。打开方式：界面里的「MCP 服务」→ 这一行右侧的开关。"
    extra = ("如果它需要密钥，在同一行的「密钥」里填；密钥只有用户本人能提供，模型不代填。"
             if transport == "http" else "")
    return f"已添加 {clean_alias}（{transport}）。{tail}{extra}"
