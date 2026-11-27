"""MCP 服务（外部工具源）的平台目录 + 用户实例。

## 为什么是两张表

一句话：**定义共享，凭据和开关按人**。

- `mcp_servers` 是「目录」：这个 server 叫什么、连哪个地址、有哪些工具。
  一份就够，所有人共用（`owner_user_id IS NULL` 表示平台内置）。
- `user_mcp_servers` 是「实例」：我用不用它（开关）、我用谁的凭据。

合成一张表的两个后果都不轻：
1. 「平台停用了但某个用户还开着」无处表达；
2. 内置行如果挂在某个 user_id 上，`ON DELETE CASCADE` 一删用户就把共享定义
   一起删了 —— `model_providers` 已经踩过这个坑（内置供应商被删 = 一个模型都用不了）。

## 凭据为什么不塞 user_secrets 表

`agent/user_secrets.py` 把库路径写成了模块级常量（data/users.db），测试里没法重定向，
一测就写进真实库。这里改成把密文放在 `user_mcp_servers.credential_enc`，加解密复用
`agent.config._encrypt/_decrypt`（同一套 salt），仍然是一人一份、落库加密。

## 一律用 db_id（users.id）

外键指向 users(id)。传 public_id 不报错，只是永远查不到 —— 与 sessions / avatar 同一条铁律。
"""

import json
import re
from datetime import datetime

from agent.logger import get_logger

logger = get_logger(__name__)

# 与 agent.config 的 salt 目录一致；测试里可改写这个变量指向临时目录
DATA_DIR = None

_TABLES_DDL = (
    """
    CREATE TABLE IF NOT EXISTS mcp_servers (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        alias         TEXT NOT NULL DEFAULT '',
        display_name  TEXT NOT NULL DEFAULT '',
        transport     TEXT NOT NULL DEFAULT 'http',
        url           TEXT NOT NULL DEFAULT '',
        command       TEXT NOT NULL DEFAULT '',
        args_json     TEXT NOT NULL DEFAULT '[]',
        env_enc       TEXT NOT NULL DEFAULT '',
        owner_user_id INTEGER,
        enabled       INTEGER NOT NULL DEFAULT 1,
        risk_level    TEXT NOT NULL DEFAULT 'read',
        auth_type     TEXT NOT NULL DEFAULT 'bearer',
        tool_cache    TEXT NOT NULL DEFAULT '[]',
        tools_at      TEXT,
        last_ok_at    TEXT,
        last_error    TEXT NOT NULL DEFAULT '',
        created_at    TEXT,
        updated_at    TEXT,
        FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_mcp_servers (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id        INTEGER NOT NULL,
        server_id      INTEGER NOT NULL,
        enabled        INTEGER NOT NULL DEFAULT 0,
        credential_enc TEXT NOT NULL DEFAULT '',
        headers_enc    TEXT NOT NULL DEFAULT '',
        last_ok_at     TEXT,
        last_error     TEXT NOT NULL DEFAULT '',
        created_at     TEXT,
        updated_at     TEXT,
        UNIQUE(user_id, server_id),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (server_id) REFERENCES mcp_servers(id) ON DELETE CASCADE
    )
    """,
)

# 存量库升级用。`CREATE TABLE IF NOT EXISTS` 对已存在的表什么都不做，
# 所以「只改上面的 DDL」不会让老库多出新列，随后 SELECT 直接 no such column。
# 这份清单就是那条升级路径，test_mcp_store 里有一条用例专门退化成老表来验它。
_ADDED_COLUMNS = (
    ("mcp_servers", (
        ("risk_level", "TEXT NOT NULL DEFAULT 'read'"),
        ("auth_type", "TEXT NOT NULL DEFAULT 'bearer'"),
        ("tools_at", "TEXT"),
        ("last_ok_at", "TEXT"),
        ("last_error", "TEXT NOT NULL DEFAULT ''"),
        # 本地命令型（stdio）：命令、参数、启动环境变量。凭据对这类服务没有意义，
        # 身份通常写在环境变量里（GITHUB_TOKEN 之类），所以单独加密存。
        ("command", "TEXT NOT NULL DEFAULT ''"),
        ("args_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("env_enc", "TEXT NOT NULL DEFAULT ''"),
    )),
    ("user_mcp_servers", (
        ("credential_enc", "TEXT NOT NULL DEFAULT ''"),
        ("headers_enc", "TEXT NOT NULL DEFAULT ''"),
        ("last_ok_at", "TEXT"),
        ("last_error", "TEXT NOT NULL DEFAULT ''"),
    )),
)

# alias 会变成工具名前缀，只允许它出现在 OpenAI 工具名的合法字符集里
_ALIAS_RE = re.compile(r"[^a-z0-9_]")
MAX_TOOLS_CACHE = 8000   # 单个 server 的工具清单 JSON 上限，防止被超大清单撑爆库


def _conn():
    from server.database import _get_connection
    return _get_connection()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _data_dir() -> str:
    if DATA_DIR:
        return DATA_DIR
    import os
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
    )


def ensure_table(conn=None) -> None:
    """建表 + 补列。幂等，启动时调用。"""
    conn = conn or _conn()
    for ddl in _TABLES_DDL:
        conn.execute(ddl)
    for table, columns in _ADDED_COLUMNS:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                logger.info(f"{table} 补列：{name}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mcp_servers_owner ON mcp_servers(owner_user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_mcp_user ON user_mcp_servers(user_id)")
    conn.commit()


# ===== 校验 =====

def sanitize_alias(raw: str) -> str:
    """压成可用作工具名前缀的形式：小写、只留字母数字下划线、最长 20。

    不合法不报错、直接压 —— 用户看到的是「我填了 GitHub MCP，它变成 github_mcp」，
    而不是一个「alias 非法」的红字。真正必须拒绝的情况（空串）由调用方判断。
    """
    s = (raw or "").strip().lower()
    s = _ALIAS_RE.sub("_", s)
    s = re.sub(r"_{2,}", "_", s).strip("_")
    return s[:20]


def sanitize_url(raw: str) -> str:
    """只接受 http/https。别的协议（file:/ftp:）不是 MCP 传输，挡掉。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if not re.match(r"^https?://", s, re.I):
        return ""
    return s[:500]


def normalize_risk(raw: str) -> str:
    v = (raw or "").strip().lower()
    return v if v in ("read", "write", "exec") else "read"


# ===== 目录（平台 + 用户自建） =====

def _row_to_server(row) -> dict:
    keys = row.keys()
    tools = []
    raw = row["tool_cache"] if "tool_cache" in keys else "[]"
    try:
        tools = json.loads(raw or "[]")
    except (ValueError, TypeError):
        tools = []
    args = []
    raw_args = row["args_json"] if "args_json" in keys else "[]"
    try:
        parsed_args = json.loads(raw_args or "[]")
        args = [str(a) for a in parsed_args] if isinstance(parsed_args, list) else []
    except (ValueError, TypeError):
        args = []
    return {
        "id": row["id"],
        "alias": row["alias"],
        "display_name": row["display_name"] or row["alias"],
        "transport": row["transport"] or "http",
        "url": row["url"],
        "command": (row["command"] if "command" in keys else "") or "",
        "args": args,
        # 环境变量可能装着密钥，绝不下发给界面，只说有没有
        "has_env": bool((row["env_enc"] if "env_enc" in keys else "") or ""),
        "owner_user_id": row["owner_user_id"],
        "is_builtin": row["owner_user_id"] is None,
        "enabled": bool(row["enabled"]),
        "risk_level": row["risk_level"],
        "auth_type": row["auth_type"],
        "tools": tools,
        "tool_count": len(tools),
        "tools_at": row["tools_at"],
        "last_ok_at": row["last_ok_at"],
        "last_error": row["last_error"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def alias_taken(alias: str, owner_user_id=None, exclude_id=None) -> bool:
    """alias 是否已被占用。

    检查范围是「这个用户能看到的命名空间」：平台内置（owner 为 NULL）+ 本人自建。
    别人的同名服务不算 —— 他们各自的前缀本来就不会撞（键是 `u{uid}__alias__tool`）。

    为什么内置也要查：用户如果也能建一个叫 `demo` 的，同一个人的两行就映射到
    同一批注册表键，后注册的那份静默把前一份顶掉 —— 现象是「刚接的服务不生效」。

    为什么不用唯一索引：`UNIQUE(owner_user_id, alias)` 里 owner 为 NULL 时
    SQLite 认为「每个 NULL 都不同」，约束形同虚设（内置行可以互撞）。所以显式查。
    """
    sql = "SELECT id FROM mcp_servers WHERE alias = ? AND (owner_user_id IS NULL"
    args = [alias]
    if owner_user_id is not None:
        sql += " OR owner_user_id = ?"
        args.append(int(owner_user_id))
    sql += ")"
    if exclude_id:
        sql += " AND id != ?"
        args.append(int(exclude_id))
    return _conn().execute(sql, args).fetchone() is not None


def sanitize_command(command: str) -> str:
    """本地命令的第一个词（可执行文件）。只做去空白与长度限制，不猜它存不存在。"""
    return (command or "").strip()[:500]


def sanitize_args(args) -> list:
    """参数列表。一个参数一个元素，不拼成一行 —— 拼了之后空格就成了歧义源。"""
    if args is None:
        return []
    if isinstance(args, str):
        args = [args]
    out = []
    for item in list(args)[:40]:
        text = str(item)
        if text:
            out.append(text[:500])
    return out


def add_server(alias: str, url: str, owner_user_id=None, display_name: str = "",
               risk_level: str = "read", auth_type: str = "bearer",
               transport: str = "http", command: str = "", args=None) -> int:
    """新增一个 server。返回 id；需要调用方先校验 alias/url/command。"""
    now = _now()
    transport = "stdio" if (transport or "").lower() == "stdio" else "http"
    conn = _conn()
    cur = conn.execute(
        "INSERT INTO mcp_servers (alias, display_name, transport, url, command, "
        "args_json, owner_user_id, enabled, risk_level, auth_type, tool_cache, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, '[]', ?, ?)",
        (alias, display_name or alias, transport, url, sanitize_command(command),
         json.dumps(sanitize_args(args), ensure_ascii=False), owner_user_id,
         normalize_risk(risk_level), auth_type, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_server(server_id: int, **fields) -> None:
    if "args" in fields:
        fields["args_json"] = json.dumps(sanitize_args(fields.pop("args")),
                                         ensure_ascii=False)
    allowed = {"alias", "display_name", "url", "enabled", "risk_level", "auth_type",
               "transport", "command", "args_json"}
    sets, args = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k} = ?")
        args.append(int(bool(v)) if k == "enabled" else v)
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(_now())
    args.append(int(server_id))
    conn = _conn()
    conn.execute(f"UPDATE mcp_servers SET {', '.join(sets)} WHERE id = ?", args)
    conn.commit()


def get_server(server_id: int):
    row = _conn().execute("SELECT * FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
    return _row_to_server(row) if row else None


def delete_server(server_id: int, owner_user_id: int, *, any_owner: bool = False) -> bool:
    """删除一个 server。

    默认只删「属于这个人的」；`any_owner=True` 用于管理员删平台内置条目
    （内置行 `owner_user_id IS NULL`，按归属匹配永远删不到）。
    """
    conn = _conn()
    if any_owner:
        cur = conn.execute("DELETE FROM mcp_servers WHERE id = ?", (int(server_id),))
    else:
        cur = conn.execute(
            "DELETE FROM mcp_servers WHERE id = ? AND owner_user_id = ?",
            (int(server_id), int(owner_user_id)),
        )
    conn.commit()
    return cur.rowcount > 0


def list_servers(user_id: int) -> list:
    """当前用户能看到的 server：平台内置 + 自己建的，各自带「我开了没有」。

    `mine_enabled` 是用户级开关，不存在实例行时按关闭处理（默认不占上下文）。
    """
    rows = _conn().execute(
        "SELECT s.*, u.enabled AS mine_enabled, u.last_error AS mine_error, "
        "       u.credential_enc AS mine_cred, u.headers_enc AS mine_headers "
        "FROM mcp_servers s "
        "LEFT JOIN user_mcp_servers u ON u.server_id = s.id AND u.user_id = ? "
        "WHERE s.owner_user_id IS NULL OR s.owner_user_id = ? "
        "ORDER BY (s.owner_user_id IS NULL) DESC, s.id ASC",
        (int(user_id), int(user_id)),
    ).fetchall()

    out = []
    for row in rows:
        item = _row_to_server(row)
        keys = row.keys()
        item["mine_enabled"] = bool(row["mine_enabled"]) if "mine_enabled" in keys and row["mine_enabled"] is not None else False
        item["has_credential"] = bool((row["mine_cred"] or "").strip()) if "mine_cred" in keys else False
        item["has_headers"] = bool((row["mine_headers"] or "").strip()) if "mine_headers" in keys else False
        item["active"] = bool(item["enabled"] and item["mine_enabled"])
        out.append(item)
    return out


def effective_servers(user_id: int, with_tools_only: bool = True) -> list:
    """真正该参与本轮对话的 server：平台开着 + 我也开着（+ 有工具清单）。"""
    items = [s for s in list_servers(user_id) if s["active"]]
    if with_tools_only:
        items = [s for s in items if s["tool_count"] > 0]
    return items


# ===== 用户实例（开关 + 凭据） =====

def _ensure_user_row(user_id: int, server_id: int) -> None:
    conn = _conn()
    now = _now()
    conn.execute(
        "INSERT INTO user_mcp_servers (user_id, server_id, enabled, created_at, updated_at) "
        "VALUES (?, ?, 0, ?, ?) ON CONFLICT(user_id, server_id) DO NOTHING",
        (int(user_id), int(server_id), now, now),
    )
    conn.commit()


def set_user_enabled(user_id: int, server_id: int, enabled: bool) -> None:
    _ensure_user_row(user_id, server_id)
    conn = _conn()
    conn.execute(
        "UPDATE user_mcp_servers SET enabled = ?, updated_at = ? "
        "WHERE user_id = ? AND server_id = ?",
        (1 if enabled else 0, _now(), int(user_id), int(server_id)),
    )
    conn.commit()


def set_credential(user_id: int, server_id: int, token: str) -> bool:
    """保存该用户在这个 server 上的凭据（加密落库）。空串 = 清除。"""
    from agent.config import _encrypt

    _ensure_user_row(user_id, server_id)
    enc = ""
    if token:
        try:
            enc = _encrypt(token, _data_dir())
        except Exception as e:
            logger.error(f"加密 MCP 凭据失败(user={user_id}, server={server_id}): {e}")
            return False
    conn = _conn()
    conn.execute(
        "UPDATE user_mcp_servers SET credential_enc = ?, updated_at = ? "
        "WHERE user_id = ? AND server_id = ?",
        (enc, _now(), int(user_id), int(server_id)),
    )
    conn.commit()
    return True


def get_credential(user_id: int, server_id: int) -> str:
    """取该用户在这个 server 上的明文凭据。取不到 / 解不开都返回空串。

    解不开不抛错：换过机器（salt 变了）就会解不开，此时应当当作「没配凭据」，
    让界面提示重新填，而不是把整轮对话打成 500。
    """
    from agent.config import _decrypt

    row = _conn().execute(
        "SELECT credential_enc FROM user_mcp_servers WHERE user_id = ? AND server_id = ?",
        (int(user_id), int(server_id)),
    ).fetchone()
    if not row or not (row[0] or ""):
        return ""
    try:
        return _decrypt(row[0], _data_dir())
    except Exception as e:
        logger.warning(f"MCP 凭据解密失败(user={user_id}, server={server_id}): {e}")
        return ""


def set_headers(user_id: int, server_id: int, headers: dict) -> bool:
    """保存该用户的**自定义请求头**（除 Authorization 之外的，如 X-Api-Key）。

    为什么放在用户侧而不是共享目录：请求头里装的就是凭据。放进 `mcp_servers`
    等于「一个人贴的 key 成了所有人的 key」—— 配额、审计、撤销全部失效，
    与 credential 是同一个道理。整份 JSON 加密落库。
    """
    from agent.config import _encrypt

    _ensure_user_row(user_id, server_id)
    clean = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
    enc = ""
    if clean:
        try:
            enc = _encrypt(json.dumps(clean, ensure_ascii=False), _data_dir())
        except Exception as e:
            logger.error(f"加密 MCP 请求头失败(user={user_id}, server={server_id}): {e}")
            return False
    conn = _conn()
    conn.execute(
        "UPDATE user_mcp_servers SET headers_enc = ?, updated_at = ? "
        "WHERE user_id = ? AND server_id = ?",
        (enc, _now(), int(user_id), int(server_id)),
    )
    conn.commit()
    return True


def get_headers(user_id: int, server_id: int) -> dict:
    """取该用户的自定义请求头。取不到 / 解不开返回空 dict（当作没配）。"""
    from agent.config import _decrypt

    row = _conn().execute(
        "SELECT headers_enc FROM user_mcp_servers WHERE user_id = ? AND server_id = ?",
        (int(user_id), int(server_id)),
    ).fetchone()
    if not row or not (row[0] or ""):
        return {}
    try:
        data = json.loads(_decrypt(row[0], _data_dir()) or "{}")
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"MCP 请求头解密失败(user={user_id}, server={server_id}): {e}")
        return {}


def set_env(server_id: int, env: dict) -> bool:
    """本地命令型服务的启动环境变量（整份 JSON 加密）。

    放在定义侧而不是用户侧：stdio 服务是**单租户**的，一台机器只能跑一份；
    这类服务也没有「每人一个 key」的模型（多数直接读环境变量）。所以它只在
    管理员能建的前提下成立，见 `routes/mcp.py` 的 stdio 权限检查。
    """
    from agent.config import _encrypt

    clean = {str(k): str(v) for k, v in (env or {}).items() if str(k).strip()}
    enc = ""
    if clean:
        try:
            enc = _encrypt(json.dumps(clean, ensure_ascii=False), _data_dir())
        except Exception as e:
            logger.error(f"加密 MCP 环境变量失败(server={server_id}): {e}")
            return False
    conn = _conn()
    conn.execute("UPDATE mcp_servers SET env_enc = ?, updated_at = ? WHERE id = ?",
                 (enc, _now(), int(server_id)))
    conn.commit()
    return True


def get_env(server_id: int) -> dict:
    """取本地命令型服务的环境变量。取不到 / 解不开返回空 dict。"""
    from agent.config import _decrypt

    row = _conn().execute("SELECT env_enc FROM mcp_servers WHERE id = ?",
                          (int(server_id),)).fetchone()
    if not row or not (row[0] or ""):
        return {}
    try:
        data = json.loads(_decrypt(row[0], _data_dir()) or "{}")
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"MCP 环境变量解密失败(server={server_id}): {e}")
        return {}


# ===== 工具清单缓存 =====

def cache_tools(server_id: int, tools: list) -> None:
    raw = json.dumps(tools[:200], ensure_ascii=False)
    if len(raw) > MAX_TOOLS_CACHE:
        raw = json.dumps(tools[:50], ensure_ascii=False)
    conn = _conn()
    conn.execute(
        "UPDATE mcp_servers SET tool_cache = ?, tools_at = ?, updated_at = ? WHERE id = ?",
        (raw, _now(), _now(), int(server_id)),
    )
    conn.commit()


def clear_tools(server_id: int) -> None:
    conn = _conn()
    conn.execute(
        "UPDATE mcp_servers SET tool_cache = '[]', tools_at = NULL, updated_at = ? WHERE id = ?",
        (_now(), int(server_id)),
    )
    conn.commit()


def note_probe(server_id: int, user_id=None, ok: bool = True, error: str = "") -> None:
    """记录一次连通的成败。server 级记总体，user 级记「这个人的凭据行不行」。"""
    now = _now()
    conn = _conn()
    if ok:
        conn.execute(
            "UPDATE mcp_servers SET last_ok_at = ?, last_error = '' WHERE id = ?",
            (now, int(server_id)),
        )
    else:
        conn.execute(
            "UPDATE mcp_servers SET last_error = ? WHERE id = ?",
            (error[:300], int(server_id)),
        )
    if user_id is not None:
        _ensure_user_row(user_id, server_id)
        if ok:
            conn.execute(
                "UPDATE user_mcp_servers SET last_ok_at = ?, last_error = '' "
                "WHERE user_id = ? AND server_id = ?",
                (now, int(user_id), int(server_id)),
            )
        else:
            conn.execute(
                "UPDATE user_mcp_servers SET last_error = ? "
                "WHERE user_id = ? AND server_id = ?",
                (error[:300], int(user_id), int(server_id)),
            )
    conn.commit()


# ===== 本机验证服务的地址 =====

DEMO_ALIAS = "demo"
DEMO_URL = "http://127.0.0.1:8790/mcp"


def seed_demo_server(url: str = DEMO_URL) -> None:
    """建一条指向本地验证服务的平台内置条目（幂等）。

    **不再随启动自动调用** —— 只留给脚本/测试显式准备数据。
    自动预置的后果是「用户删掉它，下次启动又回来」，看起来就是删不掉。
    """
    if alias_taken(DEMO_ALIAS, None):
        return
    try:
        add_server(DEMO_ALIAS, url, owner_user_id=None, display_name="本地验证服务",
                   risk_level="read")
        logger.info(f"已预置 MCP 示例服务：{DEMO_ALIAS} → {url}")
    except Exception as e:
        logger.warning(f"预置 MCP 示例服务失败（不影响启动）: {e}")
