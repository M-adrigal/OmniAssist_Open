"""把 MCP 服务的工具注册成可调用工具（按用户隔离）。

## 和 user_tools.py 的关系

同一套隔离手法，只是工具来源从「用户技能脚本」换成「外部 MCP 服务」：

1. **注册表键带用户前缀**：`u{db_id}__{alias}__{工具名}`。两个用户接同一个
   server 也不会互相顶掉；也撞不上系统工具。
2. **下发清单时改写**：`chat.py::_filter_disabled_tools` 把 `u12__demo__whoami`
   还原成 `demo__whoami` 交给模型 —— 前缀只是隔离手段，模型不该看见它。
3. **执行前再校验一次归属 + 开关**：模型可能凭记忆直接调一个已经关掉的工具，
   所以每次调用都重新查库确认「这个服务对这个人此刻是开着的」。

## 为什么工具名前要带 `{alias}__`

两个 server 都有 `search` 的时候，模型分不清该调哪个；更要紧的是
`loop_guard` 按工具名统计连续失败 —— 名字撞了会把两个服务的失败算成同一个，
提前把对话掐掉。

## 风险分级

优先级：MCP 的 `annotations`（readOnlyHint / destructiveHint）> 名字里的动词 >
服务级 `risk_level` 兜底。

**认不出的工具按服务级等级处理，不强制升级为 write。** 理由：`whoami`、`get_time`
这类工具名里没有可判定的动词，一律弹审批只会训练用户闭眼点同意。要收紧就在面板里
把那个服务的等级改成 write —— 控制权交回去，而不是藏一个默认值。

`require_approval` 留 None，交给 `ToolRegistry.needs_approval` 按 risk_level 推断，
和内置工具走完全相同的审批链路（信任模式 / 角色权限自动生效）。
"""

import hashlib
import json
import re

from agent.logger import get_logger
from agent.mcp_client import MCPError, open_client
from agent.user_secrets import resolve_user_secrets_in_mapping, resolve_user_secrets_in_template
from server.mcp import store as mcp_store
from server.user_tools import tool_name_for

logger = get_logger(__name__)

# 注册表键 → 归属，用于「开关关掉后把工具摘掉」
_registered = {}   # {user_id: {key: server_id}}

# 注册表键 → 定义指纹。远程服务升级了工具参数、或在面板里改了地址/风险等级时，
# 「键已存在」不代表定义还是对的。只跳过不重注册，结果是模型一直按旧 schema 调用，
# 报错看起来像「对方服务坏了」，用户只能重启进程才能拿到新定义。
_fingerprints = {}  # {key: fingerprint}

_RISK_ORDER = {"read": 0, "write": 1, "exec": 2}

_WRITE_VERBS = (
    "write", "create", "update", "delete", "remove", "send", "post", "put",
    "patch", "insert", "upload", "move", "rename", "drop", "truncate",
    "commit", "push", "merge", "publish", "approve", "invite",
)
_EXEC_VERBS = ("exec", "execute", "run_", "shell", "eval", "spawn", "invoke_command")


def mcp_tool_key(user_id: int, alias: str, tool: str) -> str:
    """注册表里的键。中间的双下划线就是给模型看的命名空间分隔符。"""
    return tool_name_for(user_id, f"{alias}__{tool}")


def clean_name(alias: str, tool: str) -> str:
    """模型看到的工具名。"""
    return f"{alias}__{tool}"


def _risk_of(tool: dict, server_risk: str) -> str:
    """单个工具的风险等级。"""
    floor = mcp_store.normalize_risk(server_risk)
    ann = tool.get("annotations") or {}
    if isinstance(ann, dict):
        if ann.get("destructiveHint") is True:
            return "write" if _RISK_ORDER[floor] < 1 else floor
        if ann.get("readOnlyHint") is True:
            return floor if _RISK_ORDER[floor] > 0 else "read"

    name = (tool.get("name") or "").lower()
    if any(v in name for v in _EXEC_VERBS):
        return "exec"
    if any(name.startswith(v) or f"_{v}" in name or f" {v}" in name for v in _WRITE_VERBS):
        return "write"
    return floor


def _coerce_schema(tool: dict) -> dict:
    """MCP 的 inputSchema 直接能当 OpenAI 参数用，但缺字段会让部分模型调用报错。"""
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    if schema.get("type") != "object":
        schema = dict(schema)
        schema["type"] = "object"
    schema.setdefault("properties", {})
    return schema


def _invoke(user_id: int, server_id: int, tool: str, args: dict) -> str:
    """真正发起一次 MCP 调用。所有失败都返回人话，不抛给上层。"""
    server = mcp_store.get_server(server_id)
    if not server:
        return "Error: 这个 MCP 服务已被删除，请让对话重新开始后再试"

    # 第二道防线：注册过不等于此刻仍然可用（开关可能在注册之后被关掉）
    state = [s for s in mcp_store.list_servers(user_id) if s["id"] == server_id]
    if not state or not state[0]["active"]:
        return f"Error: MCP 服务 {server['alias']} 已关闭，未执行该调用"

    is_stdio = (server.get("transport") or "http") == "stdio"
    # 凭据里可能写的是 {secret:名字} 引用（密钥只存个人密钥那一份），按当前用户解析。
    # 解析后为空说明引用了不存在的密钥，等价于没填，走下面的缺凭据提示。
    token = "" if is_stdio else resolve_user_secrets_in_template(
        mcp_store.get_credential(user_id, server_id), user_id)
    if not is_stdio and server.get("auth_type") == "bearer" and not token:
        return (f"Error: 还没有为 {server['alias']} 配置凭据，"
                f"请在设置 → MCP 服务里填写自己的 token（或填 {{secret:名字}} 引用个人密钥）")

    # 自定义请求头（X-Api-Key 这类）也按人取：它和 token 一样是身份，
    # 不是共享定义的一部分。环境变量则属于定义侧（本地命令型是单租户的）。
    if is_stdio:
        server["env"] = resolve_user_secrets_in_mapping(mcp_store.get_env(server_id), user_id)
        # 命令里的 -a {secret:xx} 这类引用，和探测时走同一套解析，避免
        # 「测试通了、真调用却把 {secret:xx} 当明文发给对方」。
        server["args"] = [resolve_user_secrets_in_template(str(a), user_id)
                          for a in (server.get("args") or [])]
    headers = None if is_stdio else resolve_user_secrets_in_mapping(
        mcp_store.get_headers(user_id, server_id), user_id)
    client = open_client(server, token=token, extra_headers=headers)
    try:
        text, is_error = client.call_tool(tool, args or {})
    except MCPError as e:
        mcp_store.note_probe(server_id, user_id, ok=False, error=str(e))
        logger.warning(f"MCP 调用失败 {server['alias']}__{tool}: {e}")
        return f"Error: 调用 {server['alias']}__{tool} 失败：{e}"
    finally:
        try:
            client.close()
        except Exception:
            pass

    mcp_store.note_probe(server_id, user_id, ok=True)
    if is_error:
        # 工具自己报的错要原样交给模型：它需要据此改参数或换办法，而不是被吞掉
        return f"Error: {text or '（工具未返回错误详情）'}"
    return text or "（工具执行成功，但没有返回内容）"


def _make_caller(user_id: int, server_id: int, alias: str, tool: str):
    def _call(**kwargs):
        caller = kwargs.pop("_user_id", None)
        kwargs.pop("_public_id", None)
        if caller is not None and int(caller) != int(user_id):
            logger.warning(f"拒绝跨用户调用 MCP 工具: owner={user_id} caller={caller}")
            return "Error: 无权调用该工具（它属于其他用户的连接）"
        return _invoke(user_id, server_id, tool, kwargs)

    return _call


def _fingerprint(server: dict, tool: dict, risk: str) -> str:
    """这个工具「模型看到什么、调起来打到哪儿」的全部决定因素。"""
    payload = {
        # 服务实例 id 必须进指纹：删掉重建后 alias/命令/工具定义可能一字不变，
        # 但旧注册闭包抓的是已删除的旧 id，调用时报「服务已被删除」且重开对话前
        # 一直失效。id 变了就重新注册，闭包自然指向新实例。
        "server_id": server.get("id"),
        "alias": server.get("alias"),
        "display": server.get("display_name"),
        "where": server.get("url") or server.get("command"),
        "transport": server.get("transport"),
        "risk": risk,
        "tool": {
            "name": tool.get("name"),
            "description": tool.get("description") or "",
            "inputSchema": tool.get("inputSchema") or {},
            "annotations": tool.get("annotations") or {},
        },
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _register(registry, user_id: int, server: dict, tool: dict, attempted: dict) -> str:
    alias, name = server["alias"], tool["name"]
    key = mcp_tool_key(user_id, alias, name)
    risk = _risk_of(tool, server.get("risk_level", "read"))
    fp = _fingerprint(server, tool, risk)

    if key in registry.list_tools():
        # 已经注册过 ≠ 现在的定义还对：服务端换了参数、面板里改了地址或风险等级，
        # 全局注册表里那份还是旧的 —— 只跳过不重注册，等于「改了要重启才生效」。
        if _fingerprints.get(key) == fp:
            attempted[key] = server["id"]
            return key
        registry.unregister_tool(key)
        logger.info(f"MCP 工具定义变化，重新注册: {key}")

    desc = (tool.get("description") or "").strip()
    registry.register_tool(
        name=key,
        description=f"[{server.get('display_name') or alias}] {desc}"[:900],
        parameters=_coerce_schema(tool),
        func=_make_caller(user_id, server["id"], alias, name),
        risk_level=risk,
        risk_description=f"调用外部服务 {alias} 的工具 {name}",
    )
    _fingerprints[key] = fp
    attempted[key] = server["id"]
    logger.info(f"已注册 MCP 工具: {key} (server={alias}, risk={risk})")
    return key


def invalidate(user_id: int, server_id: int, registry=None) -> None:
    """把某个服务的工具从注册表里摘掉（工具清单刷新 / 定义变更后调用）。

    不摘掉的话，旧 schema 会一直生效：用户在服务端升级了工具参数，这边模型
    仍按老参数调，报错长得像「服务端坏了」。
    """
    if registry is None:
        try:
            from server.main import get_tool_registry
            registry = get_tool_registry()
        except Exception:
            registry = None
    keys = {k for k, sid in (_registered.get(int(user_id)) or {}).items()
            if int(sid) == int(server_id)}
    if registry is not None:
        for key in keys:
            try:
                registry.unregister_tool(key)
            except Exception:
                pass
    for key in keys:
        _fingerprints.pop(key, None)
    if keys:
        _registered[int(user_id)] = {
            k: v for k, v in (_registered.get(int(user_id)) or {}).items()
            if int(v) != int(server_id)
        }


def ensure_mcp_tools(registry, user_id: int) -> set:
    """同步当前用户的 MCP 工具：该开的注册、该关的摘掉。

    名字里带 `ensure` 是跟着 user_tools 的叫法，但它做的是**对账**：
    只增不删会让「关掉开关」变成只管清单不管调用。
    """
    if registry is None or not user_id:
        return set()

    try:
        servers = mcp_store.list_servers(user_id)
    except Exception as e:
        logger.warning(f"读取 MCP 服务列表失败（不影响对话）: {e}")
        return set()

    before = dict(_registered.get(user_id) or {})
    attempted = {}
    for server in servers:
        if not server["active"]:
            continue
        tools = server.get("tools") or []
        if not tools:
            # 没有工具清单就没有可注册的东西。这里不主动联网探活：
            # 每轮对话都为一批死服务超时 10s，用户会以为整个应用卡住。
            # 清单由「测试连通」按钮或添加时拉取并缓存。
            continue
        for tool in tools:
            try:
                _register(registry, user_id, server, tool, attempted)
            except Exception as e:
                logger.warning(f"注册 MCP 工具失败 {server['alias']}/{tool.get('name')}: {e}")

    # 摘掉已经不该存在的键（服务被停用 / 用户关掉 / 被删除 / 工具清单变了）
    removed = 0
    for key in set(before) - set(attempted):
        try:
            registry.unregister_tool(key)
            _fingerprints.pop(key, None)
            removed += 1
        except Exception:
            pass
    if removed:
        logger.info(f"已摘掉 {removed} 个失效的 MCP 工具 (user={user_id})")

    _registered[user_id] = attempted
    return set(attempted)


def registered_keys(user_id: int) -> set:
    return set(_registered.get(int(user_id)) or {})
