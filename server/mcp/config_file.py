"""MCP 配置清单：把一个人的服务列表渲染成一份可编辑的 JSON，改完再对账落库。

## 它不是配置文件，是配置的视图

盘上没有一个 `mcp.json` 当真相源，真相在库里。因为这里是多账号：「这个服务是谁的」
「这把密钥是谁填的」每一条都得回答，而一份文件回答不了 —— 两个人同时编辑，后保存
的把先保存的覆盖掉且没有任何提示；密钥还得明文躺在盘上。

所以这份清单是**渲染出来的**：读的那一刻从库里拼出来，存的那一刻跟库里对账。用户
看到的是一整个配置文件，系统里仍然是一条一条独立记录。

## 两个层级的语义不一样，别混

- **条目**（`mcpServers` 下的每一个键）：全量对齐。清单里没出现的，就是要删掉。
- **条目里的字段**：部分更新。没出现的字段保持原样。

第二条是为了不把密钥卷进来：密钥不进这份清单（不显示、也不在这里填），所以「没
出现」必须等于「别动它」。否则用户只是改了个地址，密钥会被一并抹掉。

## 验证在前，写库在后

任何一条认不出来，整份都不写。半途写库最难查：用户看到报错以为没生效，实际上前
三条已经改了。

## 改名等于删了重建

键就是服务的名字，工具名也由它拼出来。改键不会「重命名」，而是老的消失、新的出现
—— 密钥跟着老的那条一起没了。这是有意的：静默迁移名字，用户就失去了「我改了什么」
的可见性。
"""

import json

from agent.logger import get_logger
from server.mcp import config_parse as cfg
from server.mcp import store as mcp_store

logger = get_logger(__name__)

# 变更明细里给用户看的字段名。集中在这里，避免三处各写一份然后漂。
_FIELD_TEXT = {
    "url": "地址",
    "command": "启动命令",
    "args": "启动命令",
    "display_name": "显示名",
    "risk_level": "风险等级",
    "enabled": "开关",
}

_RISK_VALUES = ("read", "write", "exec")


def _field_list(changed: set) -> list:
    """把内部字段名翻成人话，保持稳定顺序（前端直接按顺序显示）。"""
    order = ["url", "command", "args", "display_name", "risk_level", "enabled"]
    names = []
    for key in order:
        if key in changed:
            text = _FIELD_TEXT.get(key, key)
            if text not in names:
                names.append(text)
    return names


# ===== 渲染 =====

def dump_config(user_id: int) -> dict:
    """把这个人看得到的服务渲染成一份标准 mcpServers 清单。

    不含密钥、不含请求头、不含环境变量值 —— 只留一个都不留：这几样都属于
    「不显示也不在这里改」，少一个字段比多一个占位符干净。

    形状跟 Claude Desktop / Cursor 认的那份一致，所以「复制」出去粘到别的客户端
    就能用，反过来粘回来也能认（导入走粘贴配置那条路）。
    """
    servers = mcp_store.list_servers(user_id)
    out = {}
    readonly = 0

    for s in servers:
        alias = (s.get("alias") or "").strip()
        if not alias:
            continue
        is_stdio = (s.get("transport") or "http") == "stdio"
        item = {}
        if is_stdio:
            item["command"] = s.get("command") or ""
            # 空数组也要写出来。省掉它，读回来时会被当成「对方把整行塞进了
            # command」，于是带空格的可执行文件路径被 shlex 拆成两半。
            item["args"] = list(s.get("args") or [])
        else:
            # 显式写 type：别的客户端靠它选传输方式，省得它们去猜
            item["type"] = "http"
            item["url"] = s.get("url") or ""

        name = (s.get("display_name") or "").strip()
        if name and name != alias:
            item["name"] = name

        # 默认值不写出来。「只读」占大多数，每个都写一行会让清单全是噪音，
        # 真正需要看见的（可写 / 可执行）反而淹掉。
        risk = s.get("risk_level") or "read"
        if risk != "read":
            item["risk"] = risk

        item["enabled"] = bool(s.get("active"))

        if s.get("is_builtin"):
            item["readonly"] = True
            readonly += 1

        out[alias] = item

    text = json.dumps({"mcpServers": out}, ensure_ascii=False, indent=2)
    return {
        "text": text,
        "count": len(out),
        "readonly": readonly,
        # 有本地命令型时说明一句：这类会在这台机器上跑命令，普通用户改不了
        "has_stdio": any((s.get("transport") or "http") == "stdio" for s in servers),
    }


# ===== 对账 =====

def _same_args(a, b) -> bool:
    return [str(x) for x in (a or [])] == [str(x) for x in (b or [])]


def _plan_item(key: str, raw: dict, is_admin: bool) -> tuple:
    """一条配置 → (条目信息, 错误原因)。复用粘贴导入的归一化，不另写一套。"""
    item, meta = cfg._normalize(0, key, raw)
    if item["status"] != "ready":
        return None, item["reason"] or "这条配置认不出来"
    if item["transport"] == "stdio" and not is_admin:
        return None, "本地命令型（会在这台机器上执行命令）只对管理员开放"
    return {"item": item, "meta": meta}, ""


def _read_risk(raw: dict, current: str) -> tuple:
    """读 risk 字段。返回 (值, 错误)。没写就表示不改。"""
    val = cfg._get_ci(raw, ("risk", "risklevel", "risk_level"))
    if not val:
        return current, ""
    val = str(val).strip().lower()
    if val not in _RISK_VALUES:
        return "", f"risk 只能填 {' / '.join(_RISK_VALUES)}，收到的是 {val}"
    return val, ""


def apply_config(text: str, user_id: int, is_admin: bool = False,
                 dry_run: bool = False) -> dict:
    """解析清单并跟库里对账。`dry_run=True` 只算不写，用来让用户确认要删哪些。

    返回：
      ok        整体是否通过（有任何一条错误就是 False，此时一条都没写）
      added     [{alias, display_name}]        将要新增
      updated   [{alias, display_name, fields}] 将要修改
      removed   [{alias, display_name}]        将要删除
      errors    [{alias, reason}]              哪条不认、为什么
      applied   是否真的写进了库（dry_run 恒为 False）
    """
    result = {"ok": False, "added": [], "updated": [], "removed": [],
              "errors": [], "applied": False, "error": ""}

    body = cfg._strip_fences((text or "").strip())
    if not body:
        result["error"] = "清单是空的"
        return result
    if len(body) > cfg.MAX_TEXT_CHARS:
        result["error"] = f"内容太长了（超过 {cfg.MAX_TEXT_CHARS} 字符）"
        return result

    try:
        data = json.loads(body)
    except ValueError as e:
        result["error"] = f"不是合法 JSON：{e}"
        return result

    fmt, entries = cfg._entries_from(data)
    if not fmt:
        result["error"] = ('没找到 MCP 配置。要写成 {"mcpServers": {"名字": {...}}}，'
                           '或者直接 {"名字": {"url": "..."}}')
        return result
    if len(entries) > cfg.MAX_ITEMS:
        result["error"] = f"一次最多 {cfg.MAX_ITEMS} 条，现在有 {len(entries)} 条"
        return result

    current = {s["alias"]: s for s in mcp_store.list_servers(user_id) if s.get("alias")}

    # ---- 第一步：把清单解析成「想变成什么样」，认不出来的都记下来 ----
    wanted = {}         # alias -> {raw, item, meta, risk}
    for key, raw in entries:
        alias = mcp_store.sanitize_alias(key)
        if not alias:
            result["errors"].append({
                "alias": str(key) or "（没有名字）",
                "reason": "名字只能用小写字母、数字、下划线",
            })
            continue
        if alias in wanted:
            result["errors"].append({"alias": alias, "reason": "清单里出现了两次"})
            continue

        parsed, why = _plan_item(alias, raw, is_admin)
        if not parsed:
            result["errors"].append({"alias": alias, "reason": why})
            continue

        item = parsed["item"]
        # 键名就是名字：别让 _normalize 猜出来的名字盖掉用户写的那一行
        item["alias"] = alias
        risk, why = _read_risk(raw, (current.get(alias) or {}).get("risk_level", "read"))
        if why:
            result["errors"].append({"alias": alias, "reason": why})
            continue

        wanted[alias] = {
            "item": item,
            "meta": parsed["meta"],
            "risk": risk,
            "raw": raw if isinstance(raw, dict) else {},
        }

    # ---- 第二步：跟现状比，算出要做什么 ----
    for alias, want in wanted.items():
        item = want["item"]
        raw = want["raw"]
        cur = current.get(alias)

        if not cur:
            result["added"].append({"alias": alias,
                                    "display_name": item["display_name"] or alias})
            continue

        if cur["is_builtin"]:
            # 内置条目原样比一遍：一个字都没动就放过，动了就整体拒绝。
            # 静默跳过最坏 —— 用户以为改了，下一轮打开发现还是老样子。
            if not _builtin_untouched(cur, item, want, raw):
                result["errors"].append({
                    "alias": alias,
                    "reason": "这是平台内置的服务，只能看不能改；要改请在列表里加一个自己的",
                })
            continue

        changed = set()
        if item["transport"] != cur["transport"]:
            changed.update({"url", "command", "args"})
        elif item["transport"] == "stdio":
            if (item["command"] or "") != (cur.get("command") or ""):
                changed.update({"command", "args"})
            elif not _same_args(item["args"], cur.get("args")):
                changed.add("args")
        else:
            if (item["url"] or "") != (cur.get("url") or ""):
                changed.add("url")

        if "name" in raw:
            name = str(raw.get("name") or "").strip() or alias
            if name != (cur.get("display_name") or alias):
                changed.add("display_name")

        if want["risk"] != (cur.get("risk_level") or "read"):
            changed.add("risk_level")

        enabled = raw.get("enabled", None)
        if enabled is not None and bool(enabled) != bool(cur.get("active")):
            changed.add("enabled")

        if changed:
            result["updated"].append({
                "alias": alias,
                "display_name": cur.get("display_name") or alias,
                "fields": _field_list(changed),
                "_changed": changed,
            })

    # ---- 第三步：库里有的、清单里没有的 = 要删 ----
    for alias, cur in current.items():
        if alias in wanted:
            continue
        if cur["is_builtin"]:
            result["errors"].append({
                "alias": alias,
                "reason": "平台内置的服务不能从清单里删掉；不需要它把 enabled 改成 false",
            })
            continue
        result["removed"].append({"alias": alias,
                                  "display_name": cur.get("display_name") or alias})

    if result["errors"]:
        return result

    result["ok"] = True
    if dry_run:
        # 预演的结果直接回给界面，`_changed` 这种内部字段不能带出去。
        # 落库分支要读它，所以只能在这一支里单独清。
        for entry in result["updated"]:
            entry.pop("_changed", None)
        return result

    # ---- 第四步：落库。到这一步已经没有「认不出来」的条目了 ----
    touched = []
    try:
        for entry in result["added"]:
            alias = entry["alias"]
            item = wanted[alias]["item"]
            meta = wanted[alias]["meta"]
            server_id = mcp_store.add_server(
                alias=alias,
                url=item["url"],
                owner_user_id=user_id,
                display_name=item["display_name"] or alias,
                risk_level=wanted[alias]["risk"],
                auth_type=("none" if item["transport"] == "stdio"
                           else ("bearer" if meta.get("token")
                                 else ("header" if meta.get("headers") else "none"))),
                transport=item["transport"],
                command=item["command"],
                args=item["args"],
            )
            if meta.get("env"):
                mcp_store.set_env(server_id, meta["env"])
            if meta.get("token"):
                mcp_store.set_credential(user_id, server_id, meta["token"])
            if meta.get("headers"):
                mcp_store.set_headers(user_id, server_id, meta["headers"])
            # 清单里没写 enabled 的新条目：开着。用户把它列进来就是想用。
            enabled = wanted[alias]["raw"].get("enabled", True)
            mcp_store.set_user_enabled(user_id, server_id, bool(enabled))
            entry["id"] = server_id
            touched.append(server_id)

        for entry in result["updated"]:
            alias = entry["alias"]
            cur = current[alias]
            item = wanted[alias]["item"]
            changed = entry.pop("_changed", set())
            fields = {}
            if "url" in changed:
                fields["url"] = item["url"]
            if "command" in changed:
                fields["command"] = item["command"]
            if "args" in changed:
                fields["args"] = item["args"]
            if "display_name" in changed:
                fields["display_name"] = (str(wanted[alias]["raw"].get("name") or "").strip()
                                          or alias)
            if "risk_level" in changed:
                fields["risk_level"] = wanted[alias]["risk"]
            if "url" in changed or "command" in changed or "args" in changed:
                fields["auth_type"] = cur.get("auth_type") or "none"
            if fields:
                mcp_store.update_server(cur["id"], **fields)
            if "enabled" in changed:
                mcp_store.set_user_enabled(
                    user_id, cur["id"],
                    bool(wanted[alias]["raw"].get("enabled", True)),
                )
            entry["id"] = cur["id"]
            # 地址或命令变了，旧工具清单属于旧的服务，先清掉；
            # 前端保存完会立刻重测一遍，把新的填回来。
            if changed & {"url", "command", "args"}:
                mcp_store.clear_tools(cur["id"])
                _invalidate(user_id, cur["id"])
            touched.append(cur["id"])

        for entry in result["removed"]:
            cur = current[entry["alias"]]
            mcp_store.delete_server(cur["id"], user_id)
            _invalidate(user_id, cur["id"])
    except Exception as e:
        logger.error(f"MCP 清单落库失败(user={user_id}): {e}")
        result["ok"] = False
        result["error"] = f"写入失败：{e}"
        return result

    # 落库用完了，内部字段不带出去
    for entry in result["updated"]:
        entry.pop("_changed", None)

    result["applied"] = True
    result["touched"] = touched
    logger.info(f"MCP 清单已保存 user={user_id} 新增{len(result['added'])} "
                f"修改{len(result['updated'])} 删除{len(result['removed'])}")
    return result


def _builtin_untouched(cur: dict, item: dict, want: dict, raw: dict) -> bool:
    """内置条目是否一个字都没改。改了就返回 False（调用方据此报错）。"""
    if item["transport"] != cur["transport"]:
        return False
    if item["transport"] == "stdio":
        if (item["command"] or "") != (cur.get("command") or ""):
            return False
        if not _same_args(item["args"], cur.get("args")):
            return False
    else:
        if (item["url"] or "") != (cur.get("url") or ""):
            return False
    if "name" in raw:
        name = str(raw.get("name") or "").strip() or cur["alias"]
        if name != (cur.get("display_name") or cur["alias"]):
            return False
    if want["risk"] != (cur.get("risk_level") or "read"):
        return False
    enabled = raw.get("enabled", None)
    if enabled is not None and bool(enabled) != bool(cur.get("active")):
        return False
    return True


def _invalidate(user_id: int, server_id: int) -> None:
    try:
        from server.mcp.tools import invalidate
        invalidate(user_id, server_id)
    except Exception as e:
        logger.debug(f"摘除 MCP 工具失败（下一轮对账会兜底）: {e}")
