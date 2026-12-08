"""把各家客户端里的 MCP 配置文本解析成「可以导入的条目」。

## 为什么要有它

预设表单只能填「一个地址 + 一个 token」。但用户手上真正有的是别人的配置片段：
Claude Desktop 的 `claude_desktop_config.json`、Cursor 的 `mcp.json`、README 里
一段粘出来就能用的 JSON。让人对着这段 JSON 一项项往表单里抄，是这个功能最
没必要的部分。

## 只解析，不落库

解析和导入分成两次调用，因为从一段 JSON 到「写进我的账号」中间要用户看一眼：
里面有哪几条、哪条不支持、哪条会撞名。**凭据明文不经过前端** —— 解析结果只
回报「有没有凭据」，导入时由服务端重新解析同一段文本自己取。

## 只认远程 HTTP

stdio 型（`command` / `args`）是被拉起的子进程，天然单租户，共享给两个人
等于共用一个终端（见 agent/mcp_client.py 开头）。老式 `sse`（GET /sse + POST
/messages 双端点）也不是我们客户端那一种。这两种都**明确标出来并说明原因**，
不静默丢弃 —— 静默少几条，用户会以为配置写错了。
"""

import json
import os
import re
import shlex

from agent.logger import get_logger
from agent.mcp_client import RESERVED_HEADERS
from server.mcp import store as mcp_store

logger = get_logger(__name__)

MAX_ITEMS = 30          # 一次最多解析这么多条，防止有人粘一份超长清单
MAX_TEXT_CHARS = 200000

# 外层容器键。Claude Desktop / Cursor / Cline 用 mcpServers，
# VS Code 的 .vscode/mcp.json 用 servers。
_WRAPPER_KEYS = ("mcpservers", "mcp_servers", "servers", "mcp",
                 "contextservers", "context_servers", "extensions")

_URL_KEYS = ("url", "serverurl", "server_url", "httpurl", "http_url", "endpoint",
             "baseurl", "base_url", "uri", "address", "mcp_url", "mcpurl",
             "streamablehttpurl", "endpointurl")
_TYPE_KEYS = ("type", "transport", "protocol", "transporttype")
_COMMAND_KEYS = ("command", "args", "cmd")
_NAME_KEYS = ("name", "alias", "title", "displayname", "display_name",
              "id", "server_name", "servername")

_HTTP_TYPES = {"http", "https", "streamable-http", "streamablehttp", "http-stream",
               "streamable", "stream", "remote"}
_SSE_TYPES = {"sse", "http-sse", "httpsse", "http-sse-stream"}
_STDIO_TYPES = {"stdio", "process", "local", "subprocess"}

# 请求头名只允许 RFC 7230 的 token 字符；值不许带换行（防 header injection）
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")
_HOST_RE = re.compile(r"^https?://([^/:?#]+)", re.I)


def _parse_text(body: str):
    """把配置文本解析成 Python 对象：JSON 优先，其次 YAML，最后 TOML。

    各家客户端存的不是同一种格式：Claude Desktop / Cursor 用 JSON，
    Codex 的 `~/.codex/config.toml` 是 TOML，有些文档给的是 YAML 片段。
    解析结果不做结构假设，交给 `_entries_from` 统一识别。

    返回 (data, kind)；失败抛 ValueError。
    """
    errors = []

    try:
        return json.loads(body), "json"
    except ValueError as e:
        errors.append(f"JSON: {e}")

    try:
        import yaml
        data = yaml.safe_load(body)
        if isinstance(data, (dict, list)):
            return data, "yaml"
    except Exception as e:
        errors.append(f"YAML: {str(e)[:80]}")

    try:
        import tomllib
        data = tomllib.loads(body)
        if isinstance(data, dict):
            return data, "toml"
    except Exception as e:
        errors.append(f"TOML: {str(e)[:80]}")

    raise ValueError("；".join(errors))


def _strip_fences(text: str) -> str:
    """去掉 Markdown 代码围栏。用户几乎都是从文档里连着 ``` 一起拷的。"""
    s = (text or "").strip()
    m = re.search(r"```[A-Za-z0-9_+-]*\s*\n(.*?)```", s, re.S)
    if m:
        return m.group(1).strip()
    m = re.match(r"^```[A-Za-z0-9_+-]*\s*\n(.*)$", s, re.S)
    if m:
        return m.group(1).strip()
    return s


def _get_ci(raw: dict, keys) -> str:
    """大小写不敏感地取第一个命中的键值（配置里 `serverUrl` / `server_url` 都见过）。"""
    low = {str(k).lower(): v for k, v in raw.items()}
    for k in keys:
        v = low.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _norm_transport(raw: str) -> str:
    s = (raw or "").strip().lower().replace("_", "-")
    if not s:
        return ""
    if s in _HTTP_TYPES:
        return "http"
    if s in _SSE_TYPES:
        return "sse"
    if s in _STDIO_TYPES:
        return "stdio"
    return ""


def _raw_ci(raw: dict, key: str):
    """大小写不敏感地取原始值（`args` 是数组、`env` 是对象，`_get_ci` 只认字符串）。"""
    low = {str(k).lower(): v for k, v in raw.items()}
    return low.get(key)


def _looks_like_entry(d) -> bool:
    if not isinstance(d, dict):
        return False
    return bool(_get_ci(d, _URL_KEYS) or _get_ci(d, _COMMAND_KEYS))


def _guess_alias(url: str) -> str:
    """没有名字时从域名猜一个。

    `https://mcp.github.com/mcp` → 取 `github`（倒数第二段），比取 `mcp` 有意义。
    `http://127.0.0.1:8790/mcp` → `127`，不好看但至少唯一、能用。
    """
    m = _HOST_RE.match(url or "")
    if not m:
        return ""
    host = m.group(1).lower()
    if host in ("localhost",) or re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        return mcp_store.sanitize_alias(host)
    parts = [p for p in host.split(".") if p]
    pick = parts[-2] if len(parts) >= 2 else parts[0]
    return mcp_store.sanitize_alias(pick or host)


def _extract_auth(headers) -> tuple:
    """把 headers 拆成 (bearer token, 其它请求头, 提示列表)。

    只把 `Authorization: Bearer xxx` 当 token —— 我们发出去的固定是
    `Authorization: Bearer <token>`。别的 scheme 硬塞进去只会变成
    `Bearer Basic xxx` 这种谁都不认的东西，所以宁可留着不用并说清楚。
    """
    token, extra, warns = "", {}, []
    if not isinstance(headers, dict):
        return token, extra, warns

    for raw_key, raw_val in headers.items():
        key = str(raw_key or "").strip()
        if not key or not _HEADER_NAME_RE.match(key):
            warns.append(f"请求头名 {key!r} 不是合法字段名，已忽略")
            continue
        val = "" if raw_val is None else str(raw_val)
        val = val.replace("\r", " ").replace("\n", " ").strip()[:1500]
        if not val:
            continue

        if key.lower() == "authorization":
            low = val.lower()
            if low.startswith("bearer "):
                token = val[7:].strip()
            elif " " not in val:
                # 不少人把裸 token 直接放进 Authorization，服务端其实收 Bearer
                token = val
                warns.append("Authorization 没写 Bearer 前缀，导入时按 Bearer 发送")
            else:
                scheme = val.split(" ", 1)[0]
                warns.append(f"Authorization 用的是 {scheme} 认证，当前只支持 Bearer，这条没导入")
            continue

        if key.lower() in RESERVED_HEADERS:
            # 这几个头由客户端自己决定，配置里写了也不会生效。说出来，
            # 免得用户以为「我明明配了 Content-Type」
            if key.lower() in ("content-type", "accept"):
                warns.append(f"{key} 由客户端自己发，配置里的值不生效，已忽略")
            continue

        extra[key] = val

    if extra:
        warns.append("这些请求头会按你个人保存（加密），别人看不到：" + "、".join(sorted(extra)))
    return token, extra, warns


def _normalize(index: int, raw_key: str, raw) -> dict:
    """一条配置 → 统一形态。status 三选一：ready / unsupported / invalid。"""
    item = {
        "index": index,
        "source": str(raw_key or ""),
        "alias": "",
        "display_name": "",
        "url": "",
        "transport": "",
        "command": "",
        "args": [],
        "env_keys": [],
        "has_token": False,
        "header_count": 0,
        "status": "invalid",
        "reason": "",
        "warn": "",
        "disabled": False,
    }
    # 内部字段，不进下发结构（凭据 / 环境变量的值都在这里）
    meta = {"token": "", "headers": {}, "env": {}}

    if isinstance(raw, str):
        raw = {"url": raw}
    if not isinstance(raw, dict):
        item["reason"] = "这条不是对象，认不出来"
        return item, meta

    url = _get_ci(raw, _URL_KEYS)
    command = _get_ci(raw, _COMMAND_KEYS)
    transport = _norm_transport(_get_ci(raw, _TYPE_KEYS))
    warns = []
    # 有些客户端用 disabled / enabled=false 表示「先别启用」。
    # 不是错误：导入但不自动打开，用户之后自己开。
    _disabled = False
    if _raw_ci(raw, "disabled") is True or str(_raw_ci(raw, "disabled")).lower() == "true":
        _disabled = True
    if _raw_ci(raw, "enabled") is False or str(_raw_ci(raw, "enabled")).lower() == "false":
        _disabled = True

    if transport == "stdio" or (not url and _raw_ci(raw, "command")):
        # 本地命令型：配置里给的是「跑什么命令」，不是地址。平台负责把它拉起来，
        # 所以这里必须把命令和参数原样留下（凭据在这类服务里通常写成环境变量）。
        cmd = str(_raw_ci(raw, "command") or "").strip()
        raw_args = _raw_ci(raw, "args")
        if isinstance(raw_args, list):
            args = [str(a) for a in raw_args if str(a).strip()]
        elif raw_args:
            args = [str(raw_args)]
        else:
            args = []
        # 拆整行只在「对方没给 args」时做。显式写了 `"args": []` 就是明确说没参数，
        # 再去拆会把带空格的可执行文件路径（/Applications/My App/x）拆成两半。
        if cmd and not args and not isinstance(raw_args, list):
            # 不少人把整条命令写进 command 一个字段，这在真实配置里很常见
            try:
                parts = shlex.split(cmd)
            except ValueError:
                parts = [cmd]
            cmd, args = parts[0], parts[1:]
        if not cmd:
            item["reason"] = "有参数但没有命令，不知道要运行什么"
            item["alias"] = mcp_store.sanitize_alias(raw_key)
            return item, meta

        raw_env = (_raw_ci(raw, "env") or _raw_ci(raw, "environment")
                   or _raw_ci(raw, "envs") or _raw_ci(raw, "environmentvariables"))
        env = ({str(k): str(v) for k, v in raw_env.items()}
               if isinstance(raw_env, dict) else {})
        alias = (mcp_store.sanitize_alias(raw_key)
                 or mcp_store.sanitize_alias(os.path.basename(cmd)) or "local")
        warns = ["本地命令型：会在这台机器上运行这条命令"]
        if env:
            warns.append("环境变量里有 " + "、".join(sorted(env)) + "（加密保存）")
        if _disabled:
            warns.append("配置里标了未启用，导入后保持关闭")
        item.update({
            "alias": alias,
            "display_name": str(raw_key or "").strip() or alias,
            "transport": "stdio",
            "disabled": _disabled,
            "command": cmd,
            "args": args,
            "env_keys": sorted(env),
            "status": "ready",
            "warn": "；".join(warns),
        })
        meta["env"] = env
        return item, meta

    if not url:
        item["reason"] = "既没有 url 也没有 command，不知道要连哪儿"
        item["alias"] = mcp_store.sanitize_alias(raw_key)
        return item, meta

    clean_url = mcp_store.sanitize_url(url)
    if not clean_url:
        item["reason"] = "地址必须以 http:// 或 https:// 开头"
        item["alias"] = mcp_store.sanitize_alias(raw_key)
        return item, meta

    if transport == "sse":
        item["status"] = "unsupported"
        item["reason"] = ("这是老式 SSE 传输（GET /sse + POST /messages 两个端点），"
                          "客户端只支持 Streamable HTTP（单端点 POST）。"
                          "如果服务其实支持 /mcp，把配置里的 type 去掉或改成 http 再粘一次。")
        item["alias"] = mcp_store.sanitize_alias(raw_key)
        item["display_name"] = str(raw_key or "")
        item["url"] = clean_url
        return item, meta

    alias = mcp_store.sanitize_alias(raw_key) or _guess_alias(clean_url)
    if not alias:
        item["reason"] = "名字压成合法形式后为空，请给这条配置起个英文名"
        return item, meta

    raw_headers = (_raw_ci(raw, "headers") or _raw_ci(raw, "header")
                   or _raw_ci(raw, "httpheaders") or _raw_ci(raw, "http_headers"))
    token, extra, auth_warns = _extract_auth(raw_headers)
    warns.extend(auth_warns)
    if clean_url.rstrip("/").endswith("/sse"):
        warns.append("地址以 /sse 结尾，像是老式端点；连不上就换成同域的 /mcp")

    if _disabled:
        warns.append("配置里标了未启用，导入后保持关闭")
    item.update({
        "alias": alias,
        "display_name": str(raw_key or "").strip() or alias,
        "url": clean_url,
        "transport": "http",
        "disabled": _disabled,
        "has_token": bool(token),
        "header_count": len(extra),
        "status": "ready",
        "warn": "；".join(warns),
    })
    meta["token"] = token
    meta["headers"] = extra
    return item, meta


def _entries_from(data, _depth: int = 0):
    """返回 (格式名, [(key, raw), ...])。认不出来返回 ('', [])。

    支持嵌套容器：`{"mcp": {"servers": {...}}}`、`{"context_servers": {...}}`
    （Zed）、TOML 解析出来的 `{"mcp_servers": {...}}` 等。
    """
    if isinstance(data, list):
        out = []
        for i, entry in enumerate(data):
            key = _get_ci(entry, _NAME_KEYS) if isinstance(entry, dict) else ""
            out.append((key or f"item{i + 1}", entry))
        return "array", out

    if not isinstance(data, dict):
        return "", []

    # 外层容器优先：`{"mcpServers": {...}}`、`{"servers": {...}}`
    low = {str(k).lower(): k for k in data.keys()}
    for name in _WRAPPER_KEYS:
        real = low.get(name)
        if real is None:
            continue
        inner = data[real]
        if isinstance(inner, dict):
            # 先看看它是不是「又一层容器」（mcp: {servers: {...}}）
            if _depth < 2:
                fmt2, entries2 = _entries_from(inner, _depth + 1)
                if entries2:
                    return fmt2, entries2
            return name, list(inner.items())
        if isinstance(inner, list):
            out = []
            for i, entry in enumerate(inner):
                key = _get_ci(entry, _NAME_KEYS) if isinstance(entry, dict) else ""
                out.append((key or f"item{i + 1}", entry))
            return name, out

    # 单条：顶层直接写 url / command
    if _looks_like_entry(data):
        return "single", [(_get_ci(data, _NAME_KEYS), data)]

    # 裸映射：`{"github": {...}, "fs": {...}}`（省掉了外层 mcpServers）
    values = [v for v in data.values() if isinstance(v, (dict, str))]
    if values and any(_looks_like_entry(v) for v in values if isinstance(v, dict)):
        return "map", list(data.items())

    return "", []


def parse_config(text: str, owner_user_id: int = None,
                 is_admin: bool = False) -> dict:
    """解析一段配置文本。

    `owner_user_id` 传了就顺带查重（同一命名空间内已存在同名服务）；
    传 None 就只做结构解析（测试与「只看一眼」场景）。
    `is_admin` 决定本地命令型能不能导入：它会在这台机器上执行命令，
    所以对普通用户直接判为不支持，而不是让他点进去再被拒。
    """
    result = {"ok": False, "format": "", "items": [], "error": "", "note": ""}

    raw_text = (text or "").strip()
    if not raw_text:
        result["error"] = "还没有内容"
        return result
    if len(raw_text) > MAX_TEXT_CHARS:
        result["error"] = f"内容太长了（超过 {MAX_TEXT_CHARS} 字符），请只贴 MCP 配置那一段"
        return result

    body = _strip_fences(raw_text)
    try:
        data, _kind = _parse_text(body)
    except ValueError as e:
        result["error"] = f"不是合法 JSON / YAML / TOML：{str(e)[:200]}"
        return result

    fmt, entries = _entries_from(data)
    if not entries:
        result["error"] = ('没找到 MCP 配置。支持 {"mcpServers": {...}}、{"servers": {...}}、'
                           "数组，或直接写 {\"名字\": {\"url\": \"...\"}}")
        return result

    truncated = False
    if len(entries) > MAX_ITEMS:
        entries = entries[:MAX_ITEMS]
        truncated = True

    items, metas = [], []
    seen = {}
    for i, (key, raw) in enumerate(entries):
        item, meta = _normalize(i, key, raw)
        if item["status"] == "ready" and item["transport"] == "stdio" and not is_admin:
            # 不静默跳过，也不让用户勾了再失败：直接说清为什么不行
            item["status"] = "unsupported"
            item["reason"] = "本地命令型（会在这台机器上执行命令）只对管理员开放"
        if item["status"] == "ready":
            if item["alias"] in seen:
                item["status"] = "invalid"
                item["reason"] = f"和第 {seen[item['alias']] + 1} 条重名（都叫 {item['alias']}），只能留一个"
            elif owner_user_id is not None and mcp_store.alias_taken(item["alias"], owner_user_id):
                item["status"] = "duplicate"
                item["reason"] = f"你已经有一个叫 {item['alias']} 的服务了"
            else:
                seen[item["alias"]] = i
        items.append(item)
        metas.append(meta)

    ready = sum(1 for it in items if it["status"] == "ready")
    result.update({
        "ok": True,
        "format": fmt,
        "items": items,
        "counts": {
            "total": len(items),
            "ready": ready,
            "blocked": len(items) - ready,
        },
    })
    if truncated:
        result["note"] = f"只解析了前 {MAX_ITEMS} 条，其余已忽略"
    # metas 不放进返回值：里面是凭据明文

    return result


def import_items(text: str, indices, owner_user_id: int, risk_level: str = "read",
                 enable: bool = True, allow_stdio: bool = False) -> dict:
    """解析 + 落库。`indices` 是用户勾选的条目下标。

    凭据与自定义请求头都写进**这个人自己的**实例行（加密），
    不写进共享目录 —— 否则一个人粘的 token 会变成所有人的。
    """
    parsed = parse_config(text, owner_user_id=None, is_admin=allow_stdio)
    if not parsed["ok"]:
        return {"ok": False, "error": parsed["error"], "imported": [], "skipped": []}

    # 重新取一遍内部字段（parse_config 的返回值不含凭据明文）
    body = _strip_fences((text or "").strip())
    try:
        data, _kind = _parse_text(body)
    except ValueError:
        return {"ok": False, "error": "不是合法 JSON / YAML / TOML",
                "imported": [], "skipped": []}
    _, entries = _entries_from(data)
    if len(entries) > MAX_ITEMS:
        entries = entries[:MAX_ITEMS]

    want = None
    if indices is not None:
        want = {int(i) for i in indices if isinstance(i, (int, float)) or str(i).isdigit()}

    imported, skipped = [], []
    risk = mcp_store.normalize_risk(risk_level)

    for item in parsed["items"]:
        idx = item["index"]
        if want is not None and idx not in want:
            continue
        if item["status"] != "ready":
            skipped.append({"alias": item["alias"] or item["source"],
                            "reason": item["reason"] or "不支持这种配置"})
            continue

        key, raw = entries[idx]
        _, meta = _normalize(idx, key, raw)

        # 到这里再查一次重名：解析与导入之间可能别处建过同名
        if mcp_store.alias_taken(item["alias"], owner_user_id):
            skipped.append({"alias": item["alias"],
                            "reason": f"你已经有一个叫 {item['alias']} 的服务了"})
            continue

        try:
            if item["transport"] == "stdio":
                if not allow_stdio:
                    skipped.append({"alias": item["alias"],
                                    "reason": "本地命令型只对管理员开放"})
                    continue
                server_id = mcp_store.add_server(
                    alias=item["alias"],
                    url="",
                    owner_user_id=owner_user_id,
                    display_name=item["display_name"] or item["alias"],
                    risk_level=risk,
                    auth_type="none",
                    transport="stdio",
                    command=item["command"],
                    args=item["args"],
                )
                if meta.get("env"):
                    mcp_store.set_env(server_id, meta["env"])
            else:
                server_id = mcp_store.add_server(
                    alias=item["alias"],
                    url=item["url"],
                    owner_user_id=owner_user_id,
                    display_name=item["display_name"] or item["alias"],
                    risk_level=risk,
                    auth_type="bearer" if meta["token"] else ("header" if meta["headers"] else "none"),
                )
        except Exception as e:
            logger.warning(f"导入 MCP 服务失败 {item['alias']}: {e}")
            skipped.append({"alias": item["alias"], "reason": f"写入失败：{e}"})
            continue

        if meta["token"]:
            mcp_store.set_credential(owner_user_id, server_id, meta["token"])
        if meta["headers"]:
            mcp_store.set_headers(owner_user_id, server_id, meta["headers"])
        if enable and not item.get("disabled"):
            mcp_store.set_user_enabled(owner_user_id, server_id, True)

        imported.append({
            "id": server_id,
            "alias": item["alias"],
            "display_name": item["display_name"] or item["alias"],
            "transport": item["transport"],
            "url": item["url"],
            "command": item["command"],
            "args": item["args"],
            "has_token": item["has_token"],
            "header_count": item["header_count"],
        })

    return {"ok": True, "error": "", "imported": imported, "skipped": skipped}
