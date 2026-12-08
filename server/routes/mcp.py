"""MCP 服务的目录管理：查看、添加、改、删、开关、测试连通。

## 谁能改什么

- 平台内置条目（`owner_user_id IS NULL`）：普通用户只能开关自己的那份、
  填自己的凭据；只有管理员能改地址 / 停用 / 删。
- 用户自建条目：本人可改可删。删的时候只删自己那一行，不碰共享目录。

## 为什么「测试连通」要带用户凭据

同一份地址、不同人的 token 会得到不同结果（有人没填、有人 token 过期）。
拿管理员凭据去测，测出来「通」对那个人毫无意义 —— 他用的时候照样 401。
"""

from typing import List, Optional

import re
import shlex

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agent.logger import get_logger
from agent.mcp_client import probe_server
from agent import user_secrets
from agent.user_secrets import resolve_user_secrets_in_mapping, resolve_user_secrets_in_template
from server.mcp import (
    config_file as mcp_config_file,
    config_parse as mcp_config_parse,
    diagnose as mcp_diagnose,
    hub as mcp_hub,
    store as mcp_store,
    yaml_config as mcp_yaml,
)
from server.routes.auth import require_login

logger = get_logger(__name__)

router = APIRouter(prefix="/api/mcp", tags=["mcp"])

_MAX_ALIAS = 20
_MAX_NAME = 40


class ServerCreateBody(BaseModel):
    alias: str = Field(default="", max_length=_MAX_ALIAS)
    url: str = Field(default="", max_length=500)
    display_name: str = Field(default="", max_length=_MAX_NAME)
    token: Optional[str] = None
    risk_level: str = Field(default="read")
    # 本地命令型（stdio）：给一个命令和它的参数，平台负责把进程拉起来
    transport: str = Field(default="http")
    command: str = Field(default="", max_length=500)
    args: Optional[List[str]] = None
    env: Optional[dict] = None
    # 界面上给的是**一整行命令**（粘贴就能用），服务端按 shell 规则切分。
    # 让用户在两个框里分别填「命令」和「参数」，等于要求他懂 argv 是什么。
    command_line: str = Field(default="", max_length=2000)


class ServerPatchBody(BaseModel):
    alias: Optional[str] = Field(default=None, max_length=_MAX_ALIAS)
    url: Optional[str] = Field(default=None, max_length=500)
    display_name: Optional[str] = Field(default=None, max_length=_MAX_NAME)
    risk_level: Optional[str] = None
    # None = 不改；"" = 清除；其它 = 覆盖
    token: Optional[str] = None
    headers: Optional[dict] = None
    command: Optional[str] = Field(default=None, max_length=500)
    args: Optional[List[str]] = None
    env: Optional[dict] = None
    command_line: Optional[str] = Field(default=None, max_length=2000)


class ToggleBody(BaseModel):
    enabled: bool


class SecretDeclareBody(BaseModel):
    key_name: str
    description: str = ""
    required_by: str = ""


class SecretBody(BaseModel):
    key_name: str = Field(default="", max_length=100)
    value: Optional[str] = None


class YamlImportBody(BaseModel):
    text: str = Field(default="", max_length=300000)
    enable: bool = True


class ParseBody(BaseModel):
    # 不在这里限长：parse_config 里面有更友好的提示。这里只是防 100MB 请求体
    text: str = Field(default="", max_length=300000)


class ImportBody(BaseModel):
    text: str = Field(default="", max_length=300000)
    # 用户勾选的条目下标；None = 全导
    indices: Optional[List[int]] = None
    risk_level: str = Field(default="read")
    enable: bool = True


class ConfigBody(BaseModel):
    text: str = Field(default="", max_length=300000)
    # 只算不写。界面靠它先问一句「这 N 条会被删掉」，得到同意再真写。
    dry_run: bool = False


def _is_admin(user: dict) -> bool:
    try:
        from server.database import get_user_role
        return get_user_role(user["db_id"]) == "admin"
    except Exception:
        return False


def _split_command_line(text: str):
    """一整行命令 → (命令, 参数列表)。切不开就当你写错了，不当成「空命令」。"""
    try:
        parts = shlex.split(text or "")
    except ValueError as e:  # 引号没闭合
        raise HTTPException(status_code=400, detail=f"命令写法有问题：{e}")
    if not parts:
        raise HTTPException(status_code=400, detail="命令不能为空")
    return parts[0], parts[1:]


def _join_command_line(server: dict) -> str:
    """展示用：把命令和参数拼回可复制的一行（参数里有空格就加引号）。"""
    command = (server.get("command") or "").strip()
    if not command:
        return ""
    try:
        return shlex.join([command] + [str(a) for a in (server.get("args") or [])])
    except Exception:
        return command


def _public(server: dict, admin: bool) -> dict:
    """下发给前端的形态：绝不带凭据，但要说清「有没有」。

    `admin` 没有默认值：默认 False 会让 create / test 这些响应悄悄说「不可删」，
    前端哪天改成用响应里的 can_delete 更新列表，就会莫名其妙少一个按钮。
    """
    return {
        "id": server["id"],
        "alias": server["alias"],
        "display_name": server["display_name"],
        "transport": server.get("transport") or "http",
        "url": server["url"],
        "command": server.get("command") or "",
        "command_line": _join_command_line(server),
        "args": server.get("args") or [],
        "has_env": bool(server.get("has_env")),
        "is_builtin": server["is_builtin"],
        "can_delete": (not server["is_builtin"]) or admin,
        # 跟 can_delete 同一个理由：前端自己判角色会漏——曾经出现「按钮在、
        # 点了 403」和「管理员看不到按钮」两种错
        "can_edit_url": (not server["is_builtin"]) or admin,
        "enabled": server["enabled"],
        "mine_enabled": server["mine_enabled"],
        "active": server["active"],
        "risk_level": server["risk_level"],
        "auth_type": server["auth_type"],
        "has_credential": server["has_credential"],
        "has_headers": server.get("has_headers", False),
        "tool_count": server["tool_count"],
        "tools": [{"name": t.get("name"), "description": (t.get("description") or "")[:160]}
                  for t in (server.get("tools") or [])],
        "tools_at": server["tools_at"],
        "last_ok_at": server["last_ok_at"],
        "last_error": server["last_error"],
    }


def _invalidate(user_id: int, server_id: int) -> None:
    """定义变了就把已注册的旧工具摘掉，下一轮按新清单重新注册。

    不摘的后果是「改了设置要重启才生效」：模型还在按旧参数调，报错看起来像
    服务端坏了。
    """
    try:
        from server.mcp.tools import invalidate
        invalidate(user_id, server_id)
    except Exception as e:
        logger.debug(f"摘除 MCP 工具失败（下一轮对账会兜底）: {e}")


def _load_for_user(server_id: int, user: dict) -> dict:
    """取一个 server 并校验可见性（内置或本人自建）。"""
    server = mcp_store.get_server(server_id)
    if not server:
        raise HTTPException(status_code=404, detail="服务不存在")
    if not server["is_builtin"] and server["owner_user_id"] != user["db_id"]:
        raise HTTPException(status_code=403, detail="无权访问该服务")
    return server


def _probe_and_record(server_id: int, user_id: int,
                      timeout: float = None) -> dict:
    """用**这个人自己的**凭据探一次，归类、记成败、刷新工具缓存。

    四个入口（添加 / 修改 / 开关 / 测试）都走这里。各自写一遍的后果是迟早有
    一处忘了 `note_probe`，症状是「界面说通了，列表里还是红的」，而且是随机一个
    入口才复现。

    **不填凭据也要探** —— 「没凭据就不探」会让我们永远说不清这个服务到底要不要
    凭据：不探就只知道「没填」，不知道「对方要求填」。

    传输类型在这里分流：远程地址直接用，本地命令先把加密的环境变量解出来再交给
    客户端 —— 密钥只活在这一层，不进列表接口。
    """
    server = mcp_store.get_server(server_id)
    if not server:
        return mcp_diagnose.classify({
            "ok": False, "tools": [], "error": "服务不存在", "server_info": {},
            "elapsed_ms": 0, "observe": {"kind": "unknown"},
        })

    kw = {}
    if (server.get("transport") or "http") == "stdio":
        server["env"] = resolve_user_secrets_in_mapping(mcp_store.get_env(server_id), user_id)
        # 命令参数里也能写 {secret:名字}：飞书这类服务的 App ID / Secret 就是
        # 跟在 -a / -s 后面的参数，没这个解析就只能把明文钉在命令里。
        server["args"] = [resolve_user_secrets_in_template(str(a), user_id)
                          for a in (server.get("args") or [])]
    else:
        # 配置里可以写 {secret:名字} 引用个人密钥（只存一份）；探测和实际调用
        # 必须解析成同一个值，否则「测试通了，用起来 401」。
        kw["token"] = resolve_user_secrets_in_template(
            mcp_store.get_credential(user_id, server_id), user_id)
        kw["extra_headers"] = resolve_user_secrets_in_mapping(
            mcp_store.get_headers(user_id, server_id), user_id)
    if timeout is not None:
        kw["timeout"] = timeout
    result = mcp_diagnose.classify(probe_server(server, **kw))

    if result["ok"]:
        mcp_store.cache_tools(server_id, result["tools"])
        mcp_store.note_probe(server_id, user_id, ok=True)
        _invalidate(user_id, server_id)
    else:
        # 存「用户能读懂的那句话」，不存 HTTP 401。列表里直接显示它，
        # 存原始状态码等于让人自己翻译。
        mcp_store.note_probe(server_id, user_id, ok=False,
                             error=result["hint"]["title"])
    return result


def _diagnosis(result: dict) -> dict:
    """下发给界面的诊断结果。字段名固定，前端直接照着渲染。"""
    return {
        "ok": result["ok"],
        "state": result["state"],
        "title": result["hint"]["title"],
        "detail": result["hint"]["detail"],
        "level": result["hint"]["level"],
        "action": result["hint"]["action"],
        "action_label": result["hint"]["action_label"],
        "available": result["hint"]["available"],
        "oauth": result["hint"].get("oauth") or {},
        "elapsed_ms": result["elapsed_ms"],
        "error": result["error"],
    }


@router.get("/servers")
def list_servers(request: Request):
    user = require_login(request)
    admin = _is_admin(user)
    items = [_public(s, admin) for s in mcp_store.list_servers(user["db_id"])]
    return {
        "servers": items,
        "demo_url": mcp_store.DEMO_URL,
    }


@router.get("/config")
def get_config(request: Request):
    """把这个人看得到的服务渲染成一份可编辑的清单。

    不下发密钥。清单能整段复制走（这就是导出），但复制出去的那份不含密钥，
    粘到别的客户端需要各自再填一次。
    """
    user = require_login(request)
    return mcp_config_file.dump_config(user["db_id"])


@router.put("/config")
def put_config(body: ConfigBody, request: Request):
    """保存清单：跟库里对账，条目全量对齐、字段部分更新。

    `dry_run=true` 只返回「将要发生什么」，不写库 —— 删除是不可逆的，界面必须
    先让用户看见要删哪几条。前端拿到结果后确认，再原样发一次 dry_run=false。
    """
    user = require_login(request)
    result = mcp_config_file.apply_config(
        body.text, user["db_id"], is_admin=_is_admin(user), dry_run=body.dry_run,
    )
    if not result["ok"]:
        # 400 而不是 200：这一份没写进去，前端不该当成功处理
        detail = result.get("error") or "；".join(
            f"{e['alias']}：{e['reason']}" for e in result["errors"][:5]
        )
        raise HTTPException(status_code=400, detail=detail or "清单有认不出来的地方")
    result["servers"] = [_public(s, _is_admin(user))
                         for s in mcp_store.list_servers(user["db_id"])]
    return result


@router.post("/parse")
def parse_config_text(body: ParseBody, request: Request):
    """把一段配置文本解析成可导入的条目（预演，不落库）。

    返回值里**没有凭据明文**：只告诉前端「这一条带不带 token、带几个自定义头」。
    导入时服务端拿同一段文本自己再解析一次，凭据从头到尾不经过浏览器。
    """
    user = require_login(request)
    return mcp_config_parse.parse_config(body.text, owner_user_id=user["db_id"],
                                         is_admin=_is_admin(user))


@router.post("/import")
def import_from_text(body: ImportBody, request: Request):
    """按勾选的下标批量导入。

    只建目录行 + 写这个人自己的凭据/请求头，**不在这里探活**：一批里有一条死服务
    就会把整个请求拖到超时，而且用户看不到是哪一个卡住。探活交给导入之后前端
    逐条调 `/test`（可以并行），进度也能显示出来。
    """
    user = require_login(request)
    result = mcp_config_parse.import_items(
        body.text, body.indices, user["db_id"],
        risk_level=body.risk_level, enable=body.enable,
        allow_stdio=_is_admin(user),
    )
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["error"])

    # 新导入的服务没有任何工具，注册表里也没它们；这里 invalidate 是清潜在的旧键
    for item in result["imported"]:
        _invalidate(user["db_id"], item["id"])
    return result


@router.post("/servers")
def create_server(body: ServerCreateBody, request: Request):
    user = require_login(request)
    admin = _is_admin(user)

    alias = mcp_store.sanitize_alias(body.alias)
    if not alias:
        raise HTTPException(status_code=400, detail="名字不能为空（只支持字母、数字、下划线）")
    if mcp_store.alias_taken(alias, user["db_id"]):
        raise HTTPException(status_code=400, detail=f"已经有一个叫 {alias} 的服务了")

    transport = "stdio" if (body.transport or "").lower() == "stdio" else "http"
    url, command, args = "", "", []
    if transport == "stdio":
        # 本地命令型 = 在这台机器上执行任意命令。它没有凭据可隔离、没有租户边界，
        # 所以只对管理员开放：普通用户能建它，等于能把别人的机器当自己的用。
        if not admin:
            raise HTTPException(
                status_code=403,
                detail="本地命令型服务只对管理员开放（它会在这台机器上执行命令）",
            )
        if (body.command_line or "").strip():
            command, args = _split_command_line(body.command_line)
            command = mcp_store.sanitize_command(command)
            args = mcp_store.sanitize_args(args)
        else:
            command = mcp_store.sanitize_command(body.command)
            if not command:
                raise HTTPException(status_code=400, detail="命令不能为空")
            args = mcp_store.sanitize_args(body.args)
    else:
        url = mcp_store.sanitize_url(body.url)
        if not url:
            raise HTTPException(status_code=400, detail="地址必须以 http:// 或 https:// 开头")
        if (body.command or "").strip():
            raise HTTPException(status_code=400, detail="远程地址型服务不需要填命令")

    if transport == "stdio":
        auth_type = "none"
    else:
        auth_type = "bearer" if (body.token or "").strip() else "none"

    server_id = mcp_store.add_server(
        alias=alias, url=url, owner_user_id=user["db_id"],
        display_name=(body.display_name or "").strip() or alias,
        risk_level=body.risk_level,
        auth_type=auth_type,
        transport=transport, command=command, args=args,
    )
    if body.env and transport == "stdio":
        mcp_store.set_env(server_id, body.env)
    if body.token and transport != "stdio":
        mcp_store.set_credential(user["db_id"], server_id, body.token.strip())

    # 建完就是「要用」。不在这里开，工具不会被注册 ——
    # 用户看到「添加并测试」回了 9 个工具，却在对话里用不了，还要再去点一下开关。
    # 界面手填和 agent 的 mcp_add 都是建完即启用，唯一留给人的是密钥。
    mcp_store.set_user_enabled(user["db_id"], server_id, True)

    # 添加时立刻探一次：用户填完地址就能看到「通没通、卡在哪一步」，
    # 而不是等到下一句话才发现白填了
    result = _probe_and_record(server_id, user["db_id"])

    fresh = next((s for s in mcp_store.list_servers(user["db_id"]) if s["id"] == server_id), None)
    return {
        "ok": result["ok"],
        "diagnosis": _diagnosis(result),
        "server": _public(fresh, _is_admin(user)) if fresh else None,
    }


@router.patch("/servers/{server_id}")
def patch_server(server_id: int, body: ServerPatchBody, request: Request):
    user = require_login(request)
    server = _load_for_user(server_id, user)
    admin = _is_admin(user)

    if server["is_builtin"] and not admin:
        # 内置条目的地址是「大家共用的一份定义」，普通用户改了等于替所有人改
        if body.url is not None and body.url != server["url"]:
            raise HTTPException(status_code=403, detail="平台内置服务只能由管理员修改地址")
        if body.command is not None and body.command != server.get("command"):
            raise HTTPException(status_code=403, detail="平台内置服务只能由管理员修改命令")
        if body.alias is not None and mcp_store.sanitize_alias(body.alias) != server["alias"]:
            raise HTTPException(status_code=403, detail="平台内置服务只能由管理员改名")

    is_stdio = (server.get("transport") or "http") == "stdio"

    updates = {}
    if body.alias is not None:
        alias = mcp_store.sanitize_alias(body.alias)
        if not alias:
            raise HTTPException(status_code=400, detail="名字不能为空")
        if alias != server["alias"] and mcp_store.alias_taken(
                alias, None if server["is_builtin"] else server["owner_user_id"], exclude_id=server_id):
            raise HTTPException(status_code=400, detail=f"已经有一个叫 {alias} 的服务了")
        updates["alias"] = alias
    if body.url is not None:
        url = mcp_store.sanitize_url(body.url)
        if not url:
            raise HTTPException(status_code=400, detail="地址必须以 http:// 或 https:// 开头")
        updates["url"] = url
    if body.command_line is not None:
        # 给了整行就以它为准：界面上改的就是这一行，参数跟着一起换掉，
        # 否则「改了命令但旧参数还留着」会让人以为命令没生效
        command, args = _split_command_line(body.command_line)
        updates["command"] = mcp_store.sanitize_command(command)
        updates["args"] = mcp_store.sanitize_args(args)
    elif body.command is not None:
        command = mcp_store.sanitize_command(body.command)
        if not command:
            raise HTTPException(status_code=400, detail="命令不能为空")
        updates["command"] = command
        if body.args is not None:
            updates["args"] = body.args
    elif body.args is not None:
        updates["args"] = body.args
    if body.display_name is not None:
        updates["display_name"] = body.display_name.strip() or server["alias"]
    if body.risk_level is not None:
        updates["risk_level"] = mcp_store.normalize_risk(body.risk_level)

    if updates:
        mcp_store.update_server(server_id, **updates)
        if "url" in updates or "alias" in updates or "command" in updates or "args" in updates:
            # 连的东西变了，旧清单不再代表这个服务；工具名前缀也可能变了，必须重拉
            mcp_store.clear_tools(server_id)

    cred_changed = False
    if body.token is not None and not is_stdio:
        mcp_store.set_credential(user["db_id"], server_id, body.token.strip())
        cred_changed = True
    if body.headers is not None and not is_stdio:
        mcp_store.set_headers(user["db_id"], server_id,
                              {str(k): str(v) for k, v in body.headers.items()})
        cred_changed = True
    if body.env is not None and is_stdio:
        mcp_store.set_env(server_id, body.env)
        cred_changed = True

    # 连的东西或凭据变了就顺手探一次，避免用户以为改完就好、其实连不上
    if (updates.get("url") or updates.get("command") or "args" in updates or cred_changed):
        result = _probe_and_record(server_id, user["db_id"])
        fresh = next((s for s in mcp_store.list_servers(user["db_id"])
                      if s["id"] == server_id), None)
        return {
            "ok": True,
            "diagnosis": _diagnosis(result),
            "server": _public(fresh, admin) if fresh else None,
        }

    fresh = next((s for s in mcp_store.list_servers(user["db_id"]) if s["id"] == server_id), None)
    return {"ok": True, "diagnosis": None, "server": _public(fresh, admin) if fresh else None}


@router.post("/servers/{server_id}/toggle")
def toggle_server(server_id: int, body: ToggleBody, request: Request):
    """用户级开关。开启时如果还没有工具清单，顺手探一次。

    平台级停用（`enabled=0`）时不允许用户单方面打开 —— 否则「下架」形同虚设。
    """
    user = require_login(request)
    server = _load_for_user(server_id, user)

    if body.enabled and not server["enabled"]:
        raise HTTPException(status_code=400, detail="这个服务已被平台停用")

    mcp_store.set_user_enabled(user["db_id"], server_id, body.enabled)
    # 关掉就立刻摘：等下一轮对账再摘，中间这段时间模型照样能调
    _invalidate(user["db_id"], server_id)

    diagnosis = None
    if body.enabled and server["tool_count"] == 0:
        result = _probe_and_record(server_id, user["db_id"], timeout=8.0)
        diagnosis = _diagnosis(result)
        diagnosis["tool_count"] = len(result["tools"])

    fresh = next((s for s in mcp_store.list_servers(user["db_id"]) if s["id"] == server_id), None)
    return {
        "ok": True,
        "server": _public(fresh, _is_admin(user)) if fresh else None,
        "diagnosis": diagnosis,
    }


@router.post("/servers/{server_id}/test")
def test_server(server_id: int, request: Request):
    """用**当前用户自己的凭据**探活，并把工具清单写回缓存。

    没填凭据也照样探：探了才知道对方到底要不要凭据。以前这里「是 bearer 且没填
    就直接返回」，等于放弃了唯一一次能问清楚的机会。
    """
    user = require_login(request)
    server = _load_for_user(server_id, user)
    result = _probe_and_record(server_id, user["db_id"])

    fresh = next((s for s in mcp_store.list_servers(user["db_id"]) if s["id"] == server_id), None)
    return {
        "ok": result["ok"],
        "diagnosis": _diagnosis(result),
        "server": _public(fresh, _is_admin(user)) if fresh else None,
    }


@router.delete("/servers/{server_id}")
def delete_server(server_id: int, request: Request):
    """删除。自建项本人可删；平台内置项只有管理员能删。

    内置项删掉就是所有人都不再看到它（定义只有一份）。
    """
    user = require_login(request)
    server = _load_for_user(server_id, user)
    admin = _is_admin(user)
    if server["is_builtin"] and not admin:
        raise HTTPException(status_code=403, detail="平台内置服务只有管理员能删除")
    if not mcp_store.delete_server(server_id, user["db_id"], any_owner=admin):
        raise HTTPException(status_code=403, detail="只能删除自己添加的服务")
    _invalidate(user["db_id"], server_id)
    return {"ok": True}


# ===== MCP 广场（腾讯云开发者社区）=====
# 只读检索，不需要写权限，任何登录用户都能用。详情返回 README 原文，
# 前端把它塞进现有的「粘贴配置」通道去解析/导入，不另起一套解析逻辑。

@router.get("/hub/search")
def hub_search(q: str = "", category: str = "", force: bool = False, request: Request = None):
    require_login(request)
    return mcp_hub.search(q, category, force=force)


@router.get("/hub/categories")
def hub_categories(request: Request):
    require_login(request)
    return mcp_hub.categories()


@router.get("/hub/detail/{mcp_id}")
def hub_detail(mcp_id: int, request: Request):
    require_login(request)
    return mcp_hub.detail(mcp_id)


@router.get("/hub/icon/{mcp_id}")
def hub_icon(mcp_id: int, request: Request):
    """同源代理广场图标：外链直连会被防盗链/网络策略挡成破图。"""
    require_login(request)
    r = mcp_hub.icon(mcp_id)
    if not r.get("ok"):
        raise HTTPException(status_code=404, detail=r.get("error", "没有图标"))
    return Response(content=r["body"], media_type=r["type"],
                    headers={"Cache-Control": "public, max-age=3600"})


# ===== 个人密钥管理 =====
# 密钥明文只存这里（加密），其它地方一律用 {secret:名字} 引用。
# 原先只有 agent 工具能读写，用户在界面上无处落脚，这里补一组 HTTP 接口。

@router.get("/secrets")
def list_secrets(request: Request):
    user = require_login(request)
    return {"ok": True,
            "secrets": user_secrets.list_user_secrets_masked(user["db_id"]),
            "items": user_secrets.list_user_secret_meta(user["db_id"])}


@router.post("/secrets/declare")
def declare_secret(body: SecretDeclareBody, request: Request):
    """模型只能声明变量名；值必须由用户在「个人密钥」里填写。"""
    user = require_login(request)
    name = (body.key_name or "").strip()
    if not name or not re.match(r"^[A-Za-z0-9_\-]+$", name):
        raise HTTPException(status_code=400, detail="密钥名字只能用字母、数字、下划线、连字符")
    ok = user_secrets.declare_user_secret(
        user["db_id"], name, body.description or "", body.required_by or "")
    return {"ok": ok, "name": name, "pending": True}


@router.post("/secrets")
def save_secret(body: SecretBody, request: Request):
    user = require_login(request)
    name = (body.key_name or "").strip()
    if not name or not re.match(r"^[A-Za-z0-9_\-]+$", name):
        raise HTTPException(status_code=400, detail="密钥名字只能用字母、数字、下划线、连字符")
    value = body.value if body.value is not None else ""
    exists = user_secrets.has_user_secret(user["db_id"], name)
    # 同名再次保存是覆盖更新；空值/纯空白保存不替换已有值。
    if not value.strip():
        if exists:
            return {"ok": True, "name": name, "unchanged": True}
        raise HTTPException(status_code=400, detail="密钥值不能为空")
    ok = user_secrets.set_user_secret(user["db_id"], name, value)
    if not ok:
        raise HTTPException(status_code=500, detail="保存失败")
    return {"ok": True, "name": name, "updated": exists}


@router.delete("/secrets/{key_name}")
def remove_secret(key_name: str, request: Request):
    user = require_login(request)
    return {"ok": user_secrets.delete_user_secret(user["db_id"], key_name)}


# ===== YAML 导出 / 导入 =====
# 文件里只有 {secret:xx} 引用，没有明文——可以随便存、分享、进 git。

@router.get("/export")
def export_yaml(request: Request):
    user = require_login(request)
    servers = [s for s in mcp_store.list_servers(user["db_id"])
               if not s.get("is_builtin") or s.get("mine_cred") or s.get("mine_enabled")]
    return mcp_yaml.export_yaml(servers, user["db_id"])


@router.post("/import-yaml")
def import_yaml(body: YamlImportBody, request: Request):
    user = require_login(request)
    result = mcp_yaml.import_yaml(body.text, user["db_id"], enable=body.enable)
    if result.get("imported"):
        # 新导入的服务下一句对话就该能用，先摘旧注册再按需探测
        for one in result["imported"]:
            _invalidate(user["db_id"], one["id"])
    return result
