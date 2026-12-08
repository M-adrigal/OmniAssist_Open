"""把当前用户的 MCP 配置导出成 YAML / 从 YAML 导入。

## 一条铁律：明文密钥不进文件

导出的 YAML 可以随便存、分享、进 git —— 因为它里面**没有密钥明文**，只有
`{secret:名字}` 引用。真正的密钥留在加密的个人密钥库里，那是唯一的真相源。

导出时：
- 服务定义（名字 / 地址 / 命令 / 参数 / 风险等级）原样写出；
- 用户自己的 token / headers / env 值，一律换成 `{secret:名字}` 引用，
  并在文件末尾的 `secrets_needed` 里列出「这几个名字要去个人密钥页填」；
- 如果某个值本来就是 `{secret:xx}` 引用，保持引用不动（不解析成明文）。

导入时：
- 按 YAML 重建服务定义；含 `{secret:xx}` 的字段原样存，不解析；
- 不强塞密钥（文件里也没有明文），导入后提示用户去填个人密钥；
- 同名跳过，不覆盖现有配置（覆盖是另一件事，避免误删）。
"""

import re
import yaml

from agent.logger import get_logger
from server.mcp import store as mcp_store

logger = get_logger(__name__)

MAX_SERVERS = 100
_SECRET_RE = re.compile(r"\{secret:([^{}]+)\}")
# 命令参数里「跟在 -a / -s / --token 这类短开关后面、看起来像凭据」的值。
# 宁可漏掉也不要误伤包名（@scope/pkg）—— 只认纯字母数字/下划线/连字符的值，
# 带 @ / . / / 的一律当普通参数。
_FLAG_RE = re.compile(r"^--?[A-Za-z][A-Za-z0-9_\-]*$")
_CRED_VALUE_RE = re.compile(r"^[A-Za-z0-9_\-]{12,}$")


def _is_ref(value: str) -> bool:
    """整个值就是一个 {secret:xx} 引用（不是嵌在别处的子串）。"""
    return bool(value) and bool(_SECRET_RE.fullmatch(str(value).strip()))


def _scrub_args(args: list, alias: str, ref_for) -> list:
    """把命令参数里疑似明文凭据的位置换成 {secret:xx} 引用。

    只看「短开关 + 下一个值」这一种形态：飞书 -a/-s、多数 CLI 的 --token
    都是这样。尖括号包裹（<xxx>）也算，但导出时去掉尖括号——那是占位符写法，
    实际密钥不该带尖括号（用户上一次就是这么踩坑的）。
    """
    out = []
    i = 0
    while i < len(args):
        arg = str(args[i])
        out.append(arg)
        if _FLAG_RE.match(arg) and i + 1 < len(args):
            nxt = str(args[i + 1])
            core = nxt[1:-1] if (nxt.startswith("<") and nxt.endswith(">")) else nxt
            if _CRED_VALUE_RE.match(core):
                out.append(ref_for(alias, "arg_" + arg.lstrip("-")))
                i += 2
                continue
        i += 1
    return out


def export_yaml(servers: list, user_id: int) -> dict:
    """把 list_servers 的结果 + 个人凭据导出成 YAML 文本。

    明文不落文件：每个非空凭据生成一个 `{secret:名字}` 引用，名字用别名+用途，
    并去重。返回的 needed 列表告诉前端「导入后要去个人密钥页补哪些名字」。
    """
    out, needed = [], []
    seen_refs = set()

    def ref_for(alias: str, purpose: str) -> str:
        name = f"mcp_{alias}_{purpose}"
        if name not in seen_refs:
            seen_refs.add(name)
            needed.append({"name": name, "purpose": f"{alias} 的{purpose}"})
        return "{secret:" + name + "}"

    for s in servers:
        alias = s.get("alias") or "server"
        entry = {
            "alias": alias,
            "display_name": s.get("display_name") or alias,
            "transport": s.get("transport") or "http",
            "url": s.get("url") or "",
            "command": s.get("command") or "",
            "args": s.get("args") or [],
            "risk_level": s.get("risk_level") or "read",
            "enabled": bool(s.get("mine_enabled", s.get("enabled", True))),
        }
        if entry["transport"] == "stdio":
            entry["args"] = _scrub_args(entry["args"], alias, ref_for)
            env = mcp_store.get_env(s["id"])
            if env:
                entry["env"] = {
                    k: (v if _is_ref(v) else ref_for(alias, "env_" + k))
                    for k, v in env.items()
                }
        else:
            cred = mcp_store.get_credential(user_id, s["id"])
            if cred:
                entry["token"] = cred if _is_ref(cred) else ref_for(alias, "token")
            headers = mcp_store.get_headers(user_id, s["id"])
            if headers:
                entry["headers"] = {
                    k: (v if _is_ref(v) else ref_for(alias, "header_" + k))
                    for k, v in headers.items()
                }
        out.append(entry)

    doc = {
        "version": 1,
        "servers": out,
        "secrets_needed": needed,
        "_note": "本文件不含密钥明文。请把 secrets_needed 里的名字填到「个人密钥」页，值为对应凭据。",
    }
    text = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=120)
    return {"ok": True, "yaml": text, "secrets_needed": needed, "count": len(out)}


def import_yaml(text: str, user_id: int, enable: bool = True) -> dict:
    """从 YAML 文本导入服务定义（不含密钥明文）。

    名字冲突就跳过，不覆盖。含 `{secret:xx}` 的字段原样存 —— 调用与探测时
    会按当前用户解析，所以用户先在个人密钥页填好名字即可生效。
    """
    result = {"ok": False, "error": "", "imported": [], "skipped": [], "secrets_referenced": []}
    raw = (text or "").strip()
    if not raw:
        result["error"] = "还没有内容"
        return result
    if len(raw) > 300000:
        result["error"] = "内容太长了"
        return result

    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        result["error"] = f"YAML 格式不对：{e}"
        return result
    if not isinstance(doc, dict):
        result["error"] = "顶层应该是一个对象（含 servers 列表）"
        return result

    servers = doc.get("servers")
    if not isinstance(servers, list) or not servers:
        result["error"] = "没有找到 servers 列表"
        return result
    if len(servers) > MAX_SERVERS:
        result["error"] = f"一次最多导入 {MAX_SERVERS} 条"
        return result

    refs = set()
    imported, skipped = [], []

    def collect_refs(obj):
        if isinstance(obj, str):
            m = _SECRET_RE.fullmatch(obj.strip())
            if m:
                refs.add(m.group(1))
        elif isinstance(obj, dict):
            for v in obj.values():
                collect_refs(v)
        elif isinstance(obj, list):
            for v in obj:
                collect_refs(v)

    for i, srv in enumerate(servers):
        if not isinstance(srv, dict):
            skipped.append({"index": i, "reason": "这一条不是对象"})
            continue
        alias = mcp_store.sanitize_alias(srv.get("alias") or "")
        if not alias:
            skipped.append({"index": i, "reason": "名字为空或不合法"})
            continue
        if mcp_store.alias_taken(alias, user_id):
            skipped.append({"alias": alias, "reason": "你已经有一个同名的服务了"})
            continue

        transport = str(srv.get("transport") or "http").lower()
        url = mcp_store.sanitize_url(str(srv.get("url") or "")) if transport != "stdio" else ""
        command = mcp_store.sanitize_command(str(srv.get("command") or "")) if transport == "stdio" else ""
        if transport == "stdio" and not command:
            skipped.append({"alias": alias, "reason": "本地命令型没有填 command"})
            continue
        if transport != "stdio" and not url:
            skipped.append({"alias": alias, "reason": "远程地址为空"})
            continue

        try:
            sid = mcp_store.add_server(
                alias=alias, url=url, owner_user_id=user_id,
                display_name=str(srv.get("display_name") or alias)[:40],
                risk_level=mcp_store.normalize_risk(str(srv.get("risk_level") or "read")),
                auth_type="none" if transport == "stdio" else "bearer",
                transport=transport, command=command,
                args=mcp_store.sanitize_args(srv.get("args") or []),
            )
            # headers / token / env 里可能含 {secret:xx} 引用，原样存（不解析）
            headers = srv.get("headers")
            if isinstance(headers, dict) and headers:
                mcp_store.set_headers(user_id, sid,
                                      {str(k): str(v) for k, v in headers.items()})
            token = srv.get("token")
            if isinstance(token, str) and token:
                mcp_store.set_credential(user_id, sid, token)
            env = srv.get("env")
            if isinstance(env, dict) and env and transport == "stdio":
                mcp_store.set_env(sid, {str(k): str(v) for k, v in env.items()})
            if enable:
                mcp_store.set_user_enabled(user_id, sid, True)
            collect_refs(srv)
            imported.append({"id": sid, "alias": alias, "transport": transport})
        except Exception as e:
            logger.warning(f"YAML 导入 MCP 失败 {alias}: {e}")
            skipped.append({"alias": alias, "reason": f"写入失败：{e}"})

    result.update({
        "ok": True,
        "imported": imported,
        "skipped": skipped,
        "secrets_referenced": sorted(refs),
    })
    return result
