import os
import re
import json
import hmac
import sqlite3
import hashlib
import secrets
import threading
import uuid
from datetime import datetime
from typing import Optional
from agent.logger import get_logger

logger = get_logger("db")


DB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
DB_PATH = os.path.join(DB_DIR, "users.db")

_local = threading.local()


def _get_connection() -> sqlite3.Connection:
    if not hasattr(_local, "conn") or _local.conn is None:
        try:
            _local.conn = sqlite3.connect(DB_PATH)
            _local.conn.row_factory = sqlite3.Row
            _local.conn.execute("PRAGMA journal_mode=WAL")
            _local.conn.execute("PRAGMA foreign_keys=ON")
            # 并发写等待：缺失时多线程同时写入会直接抛 "database is locked"，
            # 在 token 用量这类高频追加表上尤其容易触发。
            _local.conn.execute("PRAGMA busy_timeout=5000")
            # WAL 模式下 synchronous=NORMAL 仍保证崩溃一致性，写入快数倍
            _local.conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error as e:
            logger.error(f"数据库连接失败: {e}")
            raise
    return _local.conn


def _backfill_and_enforce_public_id(conn: sqlite3.Connection):
    """补齐缺失的 public_id，并把该列升级为 NOT NULL。

    为什么要动表结构（SQLite 不支持 `ALTER COLUMN ... SET NOT NULL`）：
    `public_id` 是用户身份的唯一对外锚点。它若为 NULL，`get_current_user`
    会解析失败返回 None → 该用户所有接口 401，**永久无法登录**，
    而且现象是"密码明明对"这种最难查的形态。建表能写 NOT NULL，
    但存量库的列是后加的（ADD COLUMN 加不上 NOT NULL），必须重建表。

    迁移策略（幂等，可反复执行）：
      1. 先回填：NULL / 空串的 public_id 补成新生成的 `u_<20hex>`；
      2. 再检查列的 notnull 标记，已是 NOT NULL 就直接返回（不重建）；
      3. 否则重建 users 表（保留 id，因为 id 是全库外键的锚点）。

    为何保留 id：sessions / model_configs / memory / secrets / skills 等
    9 张表都以 users.id 为外键。重建表时若让 id 重新自增，等于**把每个用户的
    历史数据全部指向别人**。所以显式复制 id。
    """
    # --- 1. 回填 ---
    rows = conn.execute(
        "SELECT id FROM users WHERE public_id IS NULL OR TRIM(public_id) = ''"
    ).fetchall()
    for r in rows:
        conn.execute("UPDATE users SET public_id = ? WHERE id = ?",
                     (_gen_public_id(), r["id"]))
    if rows:
        logger.warning(f"已为 {len(rows)} 个存量用户回填 public_id（缺失时会导致该账号永久 401）")
        conn.commit()

    # --- 2. 判断列约束 ---
    info = conn.execute("PRAGMA table_info(users)").fetchall()
    pid_col = next((c for c in info if c[1] == "public_id"), None)
    if pid_col is None or pid_col[3] == 1:      # 无此列（异常）或已是 NOT NULL
        return

    # --- 3. 重建表 ---
    # 前置检查：重建语句里写死了一份列清单。若将来 users 表加了新列，而某个
    # 存量库还没升到 NOT NULL，这里的 INSERT ... SELECT 就会把新列丢掉。
    # 与其静默丢数据，不如放弃加约束（回填已经完成，登录是好的）并留下告警。
    _EXPECTED = {"id", "username", "password_hash", "user_type", "description",
                 "must_change_password", "public_id", "created_at", "updated_at"}
    _actual = {c[1] for c in info}
    if _actual - _EXPECTED:
        logger.warning(
            "users 表存在重建清单外的列 %s，跳过 NOT NULL 升级（public_id 已回填，"
            "登录不受影响）。请同步更新 _backfill_and_enforce_public_id 的列清单。",
            sorted(_actual - _EXPECTED),
        )
        return

    logger.info("users.public_id 升级为 NOT NULL（重建表，保留原 id）")
    conn.execute("PRAGMA foreign_keys=OFF")     # 重建期间不校验外键，避免中途失败
    try:
        conn.execute("""
            CREATE TABLE users_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                user_type TEXT NOT NULL DEFAULT 'user',
                description TEXT DEFAULT '',
                must_change_password INTEGER DEFAULT 0,
                public_id TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
                updated_at TIMESTAMP DEFAULT (datetime('now','localtime'))
            )
        """)
        conn.execute("""
            INSERT INTO users_new
                (id, username, password_hash, user_type, description,
                 must_change_password, public_id, created_at, updated_at)
            SELECT id, username, password_hash, user_type, description,
                   COALESCE(must_change_password, 0), public_id,
                   created_at, updated_at
            FROM users
        """)
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_public_id ON users(public_id)")
        conn.commit()
    except Exception as e:
        conn.rollback()
        # 迁移失败不能拖垮启动：回填已生效（登录能用），只是没加上约束
        logger.error(f"users.public_id NOT NULL 迁移失败（已回滚，不影响登录）: {e}")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def init_db() -> str:
    """初始化数据库，创建用户表并插入默认管理员。返回管理员初始密码。"""
    os.makedirs(DB_DIR, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")

    conn.execute("""
        -- 全库时间口径：统一写**本地时间**（datetime.now / datetime('now','localtime'))。
        -- 历史教训：CURRENT_TIMESTAMP 是 UTC，存量代码路径都显式传值才没踩坑；
        -- search_usage 曾因此与同行 day 差 8 小时（2026-10-27 数据审计）。
        -- 新增时间列/写入路径必须显式传本地时间，不要依赖默认值。
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            user_type TEXT NOT NULL DEFAULT 'user',
            description TEXT DEFAULT '',
            must_change_password INTEGER DEFAULT 0,
            -- 对外不透明标识，NOT NULL：没有它就等于这个用户永远解析不到身份
            -- （get_current_user 返回 None → 所有接口 401 锁死）。
            -- 旧库该列可为空，由 _backfill_and_enforce_public_id 兜底补齐。
            public_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    """)

    try:
        conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # 注意：ADD COLUMN 带 UNIQUE 在部分 SQLite 版本/非空表上会失败（约束要求表为空）。
    # 因此先加无约束列，再用独立 UNIQUE 索引保证唯一性，确保迁移始终成功、不锁死登录。
    try:
        conn.execute("ALTER TABLE users ADD COLUMN public_id TEXT")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_public_id ON users(public_id)")
    except sqlite3.OperationalError:
        pass

    _backfill_and_enforce_public_id(conn)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT DEFAULT '新对话',
            messages TEXT DEFAULT '[]',
            archived_messages TEXT DEFAULT '',
            pinned INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    # 独立工作区：一个工作区可被多个会话复用；存量会话回填 workspace_id=id，
    # 目录仍沿用 document_output/{uid}/workspaces/{id}，不需要搬文件。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS workspaces (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL DEFAULT '未命名工作区',
            kind TEXT NOT NULL DEFAULT 'project',
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            archived INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workspaces_user_id ON workspaces(user_id)")

    # 存量库补列：CREATE TABLE IF NOT EXISTS 对已存在的表什么都不做，只改 DDL 不会多列。
    # archived_messages 存压缩前的完整原文 JSON，压缩时只替换 messages、原文搬到这里。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN archived_messages TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    # 置顶：只影响会话列表顺序，不修改 updated_at（否则取消置顶会把会话顶到最前）。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # 归档：只影响侧栏筛选，不删消息；和消息压缩的 archived_messages 是两回事。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN archived INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # 手动排序：只在侧栏手动排序模式使用。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN sort_order INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # 会话访问范围：read / workspace / full。放在 sessions 而不是进程内 KV，
    # 否则服务一重启「完全访问」就丢，界面还显示旧状态。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN permission_mode TEXT DEFAULT 'workspace'")
    except sqlite3.OperationalError:
        pass
    # Agent 预设：空 = 跟随用户默认（user_preferences.agent_preset）。
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN agent_preset TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN workspace_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    # 单会话 / 项目工作区：老库的 workspace 都是 session 自带的隐藏工作区，标成 single；
    # 新通过 /api/workspaces 建的是 project。只在新加列时改一次，不能每次启动都改。
    try:
        conn.execute("ALTER TABLE workspaces ADD COLUMN kind TEXT NOT NULL DEFAULT 'project'")
        conn.execute("UPDATE workspaces SET kind = 'single'")
    except sqlite3.OperationalError:
        pass

    # 回填：每个存量 session 自成一个工作区，id 直接复用 session id（目录零迁移）。
    conn.execute("""
        INSERT OR IGNORE INTO workspaces (id, user_id, name, kind, created_at, updated_at)
        SELECT id, user_id,
               CASE WHEN TRIM(COALESCE(title, '')) = '' THEN '未命名工作区' ELSE title END,
               'single',
               COALESCE(created_at, datetime('now','localtime')),
               COALESCE(updated_at, datetime('now','localtime'))
        FROM sessions
        WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = sessions.user_id)
    """)
    conn.execute("UPDATE sessions SET workspace_id = id WHERE COALESCE(workspace_id, '') = ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_workspace_id ON sessions(workspace_id)")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER UNIQUE,
            api_key_encrypted TEXT DEFAULT '',
            base_url TEXT DEFAULT '',
            model_name TEXT DEFAULT '',
            context_limit TEXT DEFAULT '',
            thinking_mode TEXT DEFAULT 'low',
            temperature_mode TEXT DEFAULT 'auto',
            temperature REAL DEFAULT 0.7,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN show_thought INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN max_iterations INTEGER DEFAULT 10")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN reasoning_effort TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN thinking_mode TEXT DEFAULT 'low'")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN temperature_mode TEXT DEFAULT 'auto'")
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("ALTER TABLE model_configs ADD COLUMN temperature REAL DEFAULT 0.7")
    except sqlite3.OperationalError:
        pass

    conn.execute("CREATE INDEX IF NOT EXISTS idx_model_configs_user_id ON model_configs(user_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS search_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            tavily_api_key_encrypted TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    """)
    # 联网搜索换成可切换供应商（v2.4.0）：tavily | deepseek
    # 用幂等 ALTER 补齐，老库重启即完成，不需要迁移脚本。
    for _sql in (
        "ALTER TABLE search_config ADD COLUMN provider TEXT DEFAULT 'tavily'",
        "ALTER TABLE search_config ADD COLUMN deepseek_api_key_encrypted TEXT DEFAULT ''",
    ):
        try:
            conn.execute(_sql)
        except sqlite3.OperationalError:
            pass

    conn.execute("""
        CREATE TABLE IF NOT EXISTS permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            resource TEXT NOT NULL,
            action TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            UNIQUE(role, resource, action)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_operation_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_name TEXT NOT NULL,
            operation TEXT NOT NULL,
            operator TEXT DEFAULT '',
            operator_id INTEGER DEFAULT 0,
            details TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT (datetime('now','localtime'))
        )
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_logs_tool_name ON tool_operation_logs(tool_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_logs_operation ON tool_operation_logs(operation)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_logs_created_at ON tool_operation_logs(created_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            skill_name TEXT NOT NULL,
            skill_content TEXT NOT NULL DEFAULT '',
            skill_scripts TEXT NOT NULL DEFAULT '[]',
            enabled INTEGER DEFAULT 1,
            source TEXT DEFAULT 'editor',
            risk_level TEXT DEFAULT 'low',
            confirmed_at TIMESTAMP DEFAULT NULL,
            skill_version INTEGER NOT NULL DEFAULT 1,
            code_hash TEXT NOT NULL DEFAULT '',
            manifest_json TEXT NOT NULL DEFAULT '{}',
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_skills_user_id ON user_skills(user_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_skills_name ON user_skills(user_id, skill_name)")

    # 幂等补列（老库迁移）：来源 / 风险等级 / 用户确认时间。
    # source: editor=设置里手工创建, uploaded=上传安装
    for _col, _ddl in (
        ("source", "ALTER TABLE user_skills ADD COLUMN source TEXT DEFAULT 'editor'"),
        ("risk_level", "ALTER TABLE user_skills ADD COLUMN risk_level TEXT DEFAULT 'low'"),
        ("confirmed_at", "ALTER TABLE user_skills ADD COLUMN confirmed_at TIMESTAMP DEFAULT NULL"),
        ("skill_version", "ALTER TABLE user_skills ADD COLUMN skill_version INTEGER NOT NULL DEFAULT 1"),
        ("code_hash", "ALTER TABLE user_skills ADD COLUMN code_hash TEXT NOT NULL DEFAULT ''"),
        ("manifest_json", "ALTER TABLE user_skills ADD COLUMN manifest_json TEXT NOT NULL DEFAULT '{}'"),
    ):
        try:
            conn.execute(_ddl)
        except sqlite3.OperationalError:
            pass

    # 用户自建智能体：通用池（agent/profiles/*.yaml 只读）+ 个人池（这张表）。
    # 与个人技能同一套隔离口径：user_id 是内部整数外键，绝不能存 public_id。
    # ON DELETE CASCADE 保证删用户时个人智能体一起消失，不留孤儿行。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_agents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            agent_name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            system_prompt TEXT NOT NULL DEFAULT '',
            assigned_skills TEXT NOT NULL DEFAULT '[]',
            enabled INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_agents_user_id ON user_agents(user_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_agents_name ON user_agents(user_id, agent_name)")

    # 按用户隔离的加密密钥（用于用户自带 API Key / 私有 host 的技能）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_secrets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            key_name TEXT NOT NULL,
            encrypted_value TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            required_by TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'filled',
            created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now','localtime')),
            UNIQUE(user_id, key_name),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_secrets_user_id ON user_secrets(user_id)")

    # Token 用量明细（每次模型调用一行，用于成本看板与后续 AI 数据分析）
    from server.stores.usage import ensure_table as _ensure_usage_table
    _ensure_usage_table(conn)
    from server.stores.skill_trust import ensure_table as _ensure_skill_trust
    _ensure_skill_trust(conn)

    _seed_default_permissions(conn)

    conn.execute(
        "DELETE FROM permissions WHERE role = 'user' AND resource = 'tools' AND action IN ('write', 'delete')"
    )
    conn.commit()

    existing = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()
    admin_password = None

    if not existing:
        # 初始口令随机生成：固定常量（历史上是 admin123，还被写进文档和日志）意味着
        # 任何看过文档或日志文件的人都能抢在管理员首次登录前永久接管账号。
        # 生成后只输出到启动控制台，不落盘、不写日志。
        admin_password = secrets.token_urlsafe(12)
        password_hash = _hash_password(admin_password)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO users (username, password_hash, user_type, description, must_change_password, public_id, created_at, updated_at) "
            "VALUES (?, ?, 'admin', '系统管理员', 1, ?, ?, ?)",
            ("admin", password_hash, _gen_public_id(), now, now)
        )
        conn.commit()

    # 模型配置两层结构（凭据 / 模型）+ 存量迁移。幂等，可反复执行。
    # 放在 close 之前用同一个连接做，避免启动瞬间多连接抢写锁。
    try:
        from server.stores import model as model_store
        model_store.ensure_tables(conn)
        model_store.seed_builtin_providers(conn)
        model_store.migrate_from_model_configs(conn)
    except Exception as e:
        logger.error(f"模型两层结构初始化失败（不影响启动，但模型配置可能不可用）: {e}")

    # 每个用户的长期记忆（四段）。同理用同一个连接，且必须在这里建好 ——
    # 晚建一次，用户首次打开记忆面板会拿到「表不存在」，那种错误在界面上
    # 只会显示成一句「加载失败」，没人知道是表没建。
    try:
        from server.stores import memory as memory_store
        memory_store.ensure_table(conn)
    except Exception as e:
        logger.error(f"记忆表初始化失败（不影响启动，但记忆功能不可用）: {e}")

    # 用户形象（头像形状 + 颜色）。同样在这里建：晚建一次，用户第一次打开
    # 形象面板就会拿到「表不存在」，界面上只显示成一句加载失败。
    try:
        from server.stores import avatar as avatar_store
        avatar_store.ensure_table(conn)
    except Exception as e:
        logger.error(f"形象表初始化失败（不影响启动，但形象功能不可用）: {e}")

    # MCP 服务目录 + 用户实例（定义共享、开关与凭据按人）。
    # 这里**不预置任何条目**：空列表就是空列表，要连哪个服务由用户自己加。
    # （早期版本预置过一条本机验证服务，结果是删掉之后下次启动又回来。）
    try:
        from server.mcp import store as mcp_store
        mcp_store.ensure_table(conn)
    except Exception as e:
        logger.error(f"MCP 表初始化失败（不影响启动，但 MCP 功能不可用）: {e}")

    conn.close()

    try:
        os.chmod(DB_PATH, 0o600)
    except Exception:
        pass

    return admin_password


def _generate_random_password(length: int = 8) -> str:
    chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return ''.join(secrets.choice(chars) for _ in range(length))


_DEFAULT_PERMISSIONS = {
    "admin": {
        "users": ["read", "write", "delete"],
        "model_config_global": ["read", "write"],
        "search_config": ["read", "write"],
        "model_config_personal": ["read", "write"],
        "tools": ["read", "write", "delete"],
        "sessions": ["read", "write", "delete"],
    },
    "user": {
        "model_config_personal": ["read", "write"],
        "tools": ["read"],
        "sessions": ["read", "write", "delete"],
    },
}


def _seed_default_permissions(conn: sqlite3.Connection):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for role, resources in _DEFAULT_PERMISSIONS.items():
        for resource, actions in resources.items():
            for action in actions:
                conn.execute(
                    "INSERT OR IGNORE INTO permissions (role, resource, action, created_at) VALUES (?, ?, ?, ?)",
                    (role, resource, action, now)
                )
    conn.commit()


def get_role_permissions(role: str) -> dict[str, list[str]]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT resource, action FROM permissions WHERE role = ? ORDER BY resource, action",
        (role,)
    ).fetchall()
    result: dict[str, list[str]] = {}
    for row in rows:
        resource = row["resource"]
        action = row["action"]
        if resource not in result:
            result[resource] = []
        result[resource].append(action)
    return result


def check_permission(role: str, resource: str, action: str) -> bool:
    conn = _get_connection()
    row = conn.execute(
        "SELECT 1 FROM permissions WHERE role = ? AND resource = ? AND action = ?",
        (role, resource, action)
    ).fetchone()
    return row is not None


def set_permission(role: str, resource: str, action: str, granted: bool) -> bool:
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if granted:
        conn.execute(
            "INSERT OR IGNORE INTO permissions (role, resource, action, created_at) VALUES (?, ?, ?, ?)",
            (role, resource, action, now)
        )
    else:
        conn.execute(
            "DELETE FROM permissions WHERE role = ? AND resource = ? AND action = ?",
            (role, resource, action)
        )
    conn.commit()
    return True


def list_all_permissions() -> list[dict]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT role, resource, action FROM permissions ORDER BY role, resource, action"
    ).fetchall()
    return [dict(r) for r in rows]


# 慢哈希参数：PBKDF2-HMAC-SHA256，20 万次迭代（标准库实现，无第三方依赖）
_PBKDF2_ITERATIONS = 200_000


def _hash_password(password: str) -> str:
    """使用 PBKDF2-HMAC-SHA256 慢哈希存储口令，抵御 GPU/字典爆破。

    存储格式：pbkdf2$<iterations>$<salt_hex>$<dk_hex>
    """
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2${_PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """校验口令。兼容旧版 sha256(salt+pwd) 格式（salt:hash）以便平滑迁移。"""
    if not password_hash:
        return False
    if password_hash.startswith("pbkdf2$"):
        try:
            _, it_s, salt_hex, hash_hex = password_hash.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(it_s)
            )
            return hmac.compare_digest(dk.hex(), hash_hex)
        except Exception:
            return False
    # 旧版格式：salt:hash（sha256）
    try:
        salt, h = password_hash.split(":", 1)
        return hashlib.sha256((salt + password).encode()).hexdigest() == h
    except (ValueError, AttributeError):
        return False


_PASSWORD_POLICY_HINT = (
    "密码需至少 8 位，且需包含：大写字母、小写字母、数字、特殊符号（如 !@#$%^&*）中至少两类"
)


def validate_password_strength(password: str) -> tuple[bool, str]:
    """校验密码强度。

    规则：长度 >= 8；字符集需覆盖以下 4 类中的至少 2 类：
    小写字母、大写字母、数字、特殊符号（非字母数字）。
    返回 (是否通过, 失败原因/空)。
    """
    if not isinstance(password, str) or len(password) < 8:
        return False, "密码长度至少 8 位"
    categories = 0
    if re.search(r"[a-z]", password):
        categories += 1
    if re.search(r"[A-Z]", password):
        categories += 1
    if re.search(r"\d", password):
        categories += 1
    if re.search(r"[^A-Za-z0-9]", password):
        categories += 1
    if categories < 2:
        return False, "密码需包含大写字母、小写字母、数字、特殊符号中至少两类"
    return True, ""


def get_user_must_change(user_id: int) -> bool:
    """查询用户是否处于"必须修改初始密码"状态（被强制改密拦截依赖此函数）。"""
    conn = _get_connection()
    row = conn.execute(
        "SELECT must_change_password FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return bool(row["must_change_password"]) if row else False


def authenticate(username: str, password: str) -> Optional[dict]:
    """验证用户，成功返回用户信息字典，失败返回 None。

    返回的字典同时带 `id`（内部整数主键）与 `public_id`（对外不透明标识）：
    登录成功后签 token 要用 public_id，写 DB / 判权限要用 id，两个都得给，
    否则调用方只能自己再查一次库，或者退化成"拿一个凑合用"。
    """
    conn = _get_connection()
    row = conn.execute(
        "SELECT id, username, password_hash, user_type, description, must_change_password, public_id FROM users WHERE username = ?",
        (username,)
    ).fetchone()
    if row and verify_password(password, row["password_hash"]):
        # 旧版快哈希在首次成功登录后就地升级为 PBKDF2 慢哈希
        if not row["password_hash"].startswith("pbkdf2$"):
            try:
                new_hash = _hash_password(password)
                conn.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (new_hash, row["id"]),
                )
                conn.commit()
            except Exception:
                pass
        return {
            "id": row["id"],
            "public_id": row["public_id"],
            "username": row["username"],
            "user_type": row["user_type"],
            "description": row["description"],
            "must_change_password": bool(row["must_change_password"]),
        }
    return None


def get_user_by_id(user_id: int) -> Optional[dict]:
    conn = _get_connection()
    row = conn.execute(
        "SELECT id, username, user_type, description, public_id, created_at, updated_at FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()
    if row:
        return dict(row)
    return None


def _gen_public_id() -> str:
    """生成对外不透明用户标识（opaque id），避免对外暴露自增主键 / 可枚举。"""
    return "u_" + uuid.uuid4().hex[:20]


def get_user_by_public_id(public_id: str) -> Optional[dict]:
    """按对外不透明 id 查询用户（供 JWT / 对外接口使用，避免暴露自增主键）。"""
    conn = _get_connection()
    row = conn.execute(
        "SELECT id, username, user_type, description, public_id, created_at, updated_at FROM users WHERE public_id = ?",
        (public_id,)
    ).fetchone()
    if row:
        return dict(row)
    return None


def get_user_role(user_id: int) -> str:
    """获取用户角色（admin/user），用于诊断工具的权限网关。

    注意：users 表使用 user_type 字段（'admin' / 'user'）标识管理员，
    此处统一映射为 'admin' / 'user' 返回，未找到时返回 'user'（最小权限）。

    Args:
        user_id: 用户 ID

    Returns:
        str: 角色名
    """
    conn = _get_connection()
    row = conn.execute(
        "SELECT user_type FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if row:
        ut = (row["user_type"] or "user")
        return "admin" if ut == "admin" else "user"
    return "user"


def list_users() -> list[dict]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT id, username, user_type, description, public_id, created_at, updated_at FROM users ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def create_user(username: str, password: str, user_type: str = "user", description: str = "") -> dict:
    ok, reason = validate_password_strength(password)
    if not ok:
        raise ValueError(f"密码强度不足：{reason}。要求：{_PASSWORD_POLICY_HINT}")
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    password_hash = _hash_password(password)
    pid = _gen_public_id()
    try:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, user_type, description, must_change_password, public_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
            (username, password_hash, user_type, description, pid, now, now)
        )
        conn.commit()
        user = get_user_by_id(cursor.lastrowid)
        _create_user_directories(user["public_id"])
        return user
    except sqlite3.IntegrityError:
        raise ValueError(f"用户名 '{username}' 已存在")


def update_user(user_id: int, **kwargs) -> Optional[dict]:
    conn = _get_connection()
    allowed = {"password", "user_type", "description"}
    updates = {}
    for k, v in kwargs.items():
        if k in allowed and v is not None:
            if k == "password":
                ok, reason = validate_password_strength(v)
                if not ok:
                    raise ValueError(f"密码强度不足：{reason}。要求：{_PASSWORD_POLICY_HINT}")
                updates["password_hash"] = _hash_password(v)
            else:
                updates[k] = v

    if not updates:
        return get_user_by_id(user_id)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updates["updated_at"] = now

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [user_id]
    conn.execute(f"UPDATE users SET {set_clause} WHERE id = ?", values)
    conn.commit()
    return get_user_by_id(user_id)


def delete_user(user_id: int, keep_files: bool = False) -> bool:
    conn = _get_connection()
    row = conn.execute("SELECT public_id FROM users WHERE id = ?", (user_id,)).fetchone()
    pid = row["public_id"] if row else None
    cursor = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    if cursor.rowcount > 0 and not keep_files and pid:
        _delete_user_files(pid)
    return cursor.rowcount > 0


def _output_root() -> str:
    """产出目录跟随数据库位置：生产库在 <项目>/data/users.db → <项目>/document_output；
    测试把 DB_PATH 改到临时库时 → 临时库旁的 document_output。

    否则每次测试造用户都会在项目里留下 6 个空目录，测完删库不删目录，
    日积月累变成几千个假用户的空壳。
    """
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if db_dir == os.path.abspath(DB_DIR):
        return os.path.join(os.path.dirname(DB_DIR), "document_output")
    return os.path.join(db_dir, "document_output")


def _create_user_directories(public_id: str):
    """按对外不透明 id 创建用户产出目录（document_output/{public_id}/）。"""
    user_dir = os.path.join(_output_root(), public_id)
    sub_dirs = ["word_output", "excel_output", "pdf_output", "ppt_output", "csv_output", "image_output"]
    for sub in sub_dirs:
        os.makedirs(os.path.join(user_dir, sub), exist_ok=True)


def _delete_user_files(public_id: str):
    """按对外不透明 id 删除用户产出目录。"""
    import shutil
    user_dir = os.path.join(_output_root(), public_id)
    if os.path.isdir(user_dir):
        shutil.rmtree(user_dir)


def change_password(user_id: int, old_password: str, new_password: str) -> bool:
    ok, reason = validate_password_strength(new_password)
    if not ok:
        raise ValueError(f"新密码强度不足：{reason}。要求：{_PASSWORD_POLICY_HINT}")
    conn = _get_connection()
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise ValueError("用户不存在")
    if not verify_password(old_password, row["password_hash"]):
        raise ValueError("原密码错误")

    new_hash = _hash_password(new_password)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = 0, updated_at = ? WHERE id = ?",
        (new_hash, now, user_id)
    )
    conn.commit()
    return True


def create_session(session_id: str, user_id: int, title: str = "新对话",
                   workspace_id: str = None) -> dict:
    """创建会话；workspace_id 为空时新建同名独立工作区（兼容旧行为）。

    共享工作区只共享文件目录；消息、权限、终端/浏览器仍按 session 隔离。
    """
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    wid = (workspace_id or session_id)
    if not workspace_id:
        conn.execute(
            "INSERT OR IGNORE INTO workspaces (id, user_id, name, kind, created_at, updated_at) "
            "VALUES (?, ?, ?, 'single', ?, ?)",
            (wid, user_id, title or "未命名工作区", now, now),
        )
    else:
        row = conn.execute(
            "SELECT id FROM workspaces WHERE id = ? AND user_id = ? AND archived = 0",
            (wid, user_id),
        ).fetchone()
        if not row:
            raise ValueError("工作区不存在或不属于当前用户")
        conn.execute("UPDATE workspaces SET updated_at = ? WHERE id = ?", (now, wid))
    conn.execute(
        "INSERT INTO sessions (id, user_id, title, messages, workspace_id, created_at, updated_at) "
        "VALUES (?, ?, ?, '[]', ?, ?, ?)",
        (session_id, user_id, title, wid, now, now)
    )
    conn.commit()
    return get_session(session_id)


def init_user_preferences_table(conn=None):
    """用户偏好表（Agent 预设默认值等）。幂等建表。"""
    conn = conn or _get_connection()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id INTEGER PRIMARY KEY,
            agent_preset TEXT DEFAULT 'standard',
            updated_at TEXT
        )
        """
    )
    conn.commit()


def get_user_agent_preset(user_id: int) -> str:
    init_user_preferences_table()
    conn = _get_connection()
    row = conn.execute(
        "SELECT agent_preset FROM user_preferences WHERE user_id = ?", (int(user_id),)
    ).fetchone()
    return (row["agent_preset"] if row and row["agent_preset"] else "standard")


def set_user_agent_preset(user_id: int, preset: str) -> bool:
    from datetime import datetime
    init_user_preferences_table()
    conn = _get_connection()
    conn.execute(
        "INSERT INTO user_preferences (user_id, agent_preset, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET agent_preset = excluded.agent_preset, "
        "updated_at = excluded.updated_at",
        (int(user_id), str(preset), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return True


def get_session_agent_preset(session_id: str) -> str:
    conn = _get_connection()
    row = conn.execute(
        "SELECT agent_preset FROM sessions WHERE id = ?", (str(session_id),)
    ).fetchone()
    return (row["agent_preset"] if row and row["agent_preset"] else "")


def set_session_agent_preset(session_id: str, preset: str) -> bool:
    conn = _get_connection()
    conn.execute(
        "UPDATE sessions SET agent_preset = ? WHERE id = ?",
        (str(preset or ""), str(session_id)),
    )
    conn.commit()
    return True


def get_session_permission_mode(session_id: str) -> str:
    conn = _get_connection()
    row = conn.execute(
        "SELECT permission_mode FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return (row["permission_mode"] if row and row["permission_mode"] else "workspace")


def set_session_order(user_id: int, ordered_ids: list) -> bool:
    """按给定顺序写 sort_order（只允许本人会话，忽略不存在的 id）。"""
    conn = _get_connection()
    try:
        for idx, sid in enumerate(ordered_ids or []):
            conn.execute(
                "UPDATE sessions SET sort_order = ? WHERE id = ? AND user_id = ?",
                (idx, str(sid), user_id),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False


def set_session_archived(session_id: str, user_id: int, archived: bool) -> bool:
    conn = _get_connection()
    cur = conn.execute(
        "UPDATE sessions SET archived = ? WHERE id = ? AND user_id = ?",
        (1 if archived else 0, session_id, user_id),
    )
    conn.commit()
    return cur.rowcount > 0


def set_session_permission_mode(session_id: str, mode: str) -> bool:
    conn = _get_connection()
    cur = conn.execute(
        "UPDATE sessions SET permission_mode = ? WHERE id = ?", (mode, session_id)
    )
    conn.commit()
    return cur.rowcount > 0


def get_session(session_id: str) -> Optional[dict]:
    conn = _get_connection()
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row:
        d = dict(row)
        import json
        d["messages"] = json.loads(d.get("messages", "[]"))
        d["archived_messages"] = json.loads(d["archived_messages"]) if d.get("archived_messages") else []
        if not d.get("workspace_id"):
            d["workspace_id"] = d["id"]
        w = conn.execute(
            "SELECT name, kind FROM workspaces WHERE id = ?", (d["workspace_id"],)
        ).fetchone()
        d["workspace_name"] = (w["name"] if w else "")
        d["workspace_kind"] = (w["kind"] if w else "single")
        return d
    return None


def archive_session_messages(session_id: str, full_messages: list,
                             compressed_messages: list, title: str = None) -> bool:
    """压缩前把完整原文搬到 archived_messages，同时更新 messages 为压缩版。

    一次事务写完两列：只写归档、不换 messages 会出现「归档有了但界面还显示原文」，
    只换 messages、不写归档就是现在丢原文的 bug。两者必须原子发生。
    full_messages 为压缩前的完整列表（含 system 与否按调用方给的来）。
    """
    import json
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    archive_json = json.dumps(full_messages, ensure_ascii=False)
    compressed_json = json.dumps(compressed_messages, ensure_ascii=False)
    if title:
        cur = conn.execute(
            "UPDATE sessions SET archived_messages = ?, messages = ?, title = ?, updated_at = ? WHERE id = ?",
            (archive_json, compressed_json, title, now, session_id),
        )
    else:
        cur = conn.execute(
            "UPDATE sessions SET archived_messages = ?, messages = ?, updated_at = ? WHERE id = ?",
            (archive_json, compressed_json, now, session_id),
        )
    conn.commit()
    return cur.rowcount > 0


def restore_session_messages(session_id: str, user_id: int) -> bool:
    """把归档原文恢复回 messages（用户点「查看原文/恢复」时用）。归档列保留不删。"""
    conn = _get_connection()
    row = conn.execute(
        "SELECT archived_messages FROM sessions WHERE id = ? AND user_id = ?",
        (session_id, user_id),
    ).fetchone()
    if not row or not row["archived_messages"]:
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE sessions SET messages = archived_messages, updated_at = ? WHERE id = ?",
        (now, session_id),
    )
    conn.commit()
    return True


def list_sessions(user_id: int) -> list[dict]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT s.id, s.user_id, s.title, s.created_at, s.updated_at, COALESCE(s.pinned, 0) AS pinned, "
        "COALESCE(s.archived, 0) AS archived, COALESCE(s.sort_order, 0) AS sort_order, "
        "COALESCE(NULLIF(s.workspace_id, ''), s.id) AS workspace_id, "
        "COALESCE(w.name, '') AS workspace_name, COALESCE(w.kind, 'single') AS workspace_kind, "
        "LENGTH(s.messages) - LENGTH(REPLACE(s.messages, '\"role\"', '')) AS msg_count "
        "FROM sessions s LEFT JOIN workspaces w ON w.id = COALESCE(NULLIF(s.workspace_id, ''), s.id) "
        "WHERE s.user_id = ? ORDER BY COALESCE(s.pinned, 0) DESC, s.updated_at DESC",
        (user_id,)
    ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["message_count"] = max(0, d.get("msg_count", 0) // 2)
        d.pop("msg_count", None)
        result.append(d)
    return result


def create_workspace(user_id: int, name: str = "未命名工作区", kind: str = "project") -> dict:
    conn = _get_connection()
    wid = str(uuid.uuid4())
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO workspaces (id, user_id, name, kind, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (wid, user_id, (name or "未命名工作区"), (kind or "project"), now, now),
    )
    conn.commit()
    return get_workspace(wid, user_id)


def get_workspace(workspace_id: str, user_id: int = None) -> Optional[dict]:
    conn = _get_connection()
    sql = ("SELECT w.*, (SELECT COUNT(*) FROM sessions s WHERE s.workspace_id = w.id) AS session_count "
           "FROM workspaces w WHERE w.id = ?")
    params = [workspace_id]
    if user_id is not None:
        sql += " AND w.user_id = ?"
        params.append(user_id)
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def list_workspaces(user_id: int, kind: str = None) -> list[dict]:
    conn = _get_connection()
    sql = ("SELECT w.*, (SELECT COUNT(*) FROM sessions s WHERE s.workspace_id = w.id) AS session_count "
           "FROM workspaces w WHERE w.user_id = ? AND w.archived = 0")
    params = [user_id]
    if kind:
        sql += " AND w.kind = ?"
        params.append(kind)
    sql += " ORDER BY w.updated_at DESC, w.created_at DESC"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def rename_workspace(workspace_id: str, user_id: int, name: str) -> Optional[dict]:
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "UPDATE workspaces SET name = ?, updated_at = ? WHERE id = ? AND user_id = ?",
        ((name or "未命名工作区")[:200], now, workspace_id, user_id),
    )
    conn.commit()
    return get_workspace(workspace_id, user_id) if cur.rowcount > 0 else None


def count_workspace_sessions(workspace_id: str, user_id: int) -> int:
    conn = _get_connection()
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE workspace_id = ? AND user_id = ?",
        (workspace_id, user_id),
    ).fetchone()
    return int(row["n"] if row else 0)


def delete_workspace(workspace_id: str, user_id: int, force: bool = False) -> Optional[dict]:
    """删除工作区记录；有会话时默认拒绝，force=True 连会话消息一起删。

    文件清理由路由层负责（需要 project_root 与用户 public_id），数据库只删行。
    """
    conn = _get_connection()
    w = get_workspace(workspace_id, user_id)
    if not w:
        return None
    n = count_workspace_sessions(workspace_id, user_id)
    if n and not force:
        raise ValueError(f"工作区下还有 {n} 个会话，请先移走或选择连带删除")
    if n and force:
        conn.execute("DELETE FROM sessions WHERE workspace_id = ? AND user_id = ?",
                     (workspace_id, user_id))
    cur = conn.execute("DELETE FROM workspaces WHERE id = ? AND user_id = ?",
                       (workspace_id, user_id))
    conn.commit()
    return {"workspace": w, "deleted_sessions": n if force else 0} if cur.rowcount else None


def update_session_messages(session_id: str, messages: list, title: str = None, user_id: int = None) -> Optional[dict]:
    conn = _get_connection()
    import json
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    messages_json = json.dumps(messages, ensure_ascii=False)

    # 检查 session 是否存在，不存在则先创建
    existing = conn.execute("SELECT id, user_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if not existing:
        if user_id is None:
            logger.warning(f"会话 {session_id} 不存在且 user_id 为空，兜底使用 admin")
            user_id = 1  # 兜底使用 admin
        # 防御：session_id 为空/非法时自动生成 uuid，避免产生空主键的脏会话（空 id 会导致
        # 前端 DELETE /api/sessions/ 命中根路由而返回 405 Method Not Allowed，且会话无法被正常引用）
        _sid = session_id if session_id else str(uuid.uuid4())
        conn.execute(
            "INSERT OR IGNORE INTO workspaces (id, user_id, name, kind, created_at, updated_at) "
            "VALUES (?, ?, ?, 'single', ?, ?)",
            (_sid, user_id, title or "未命名工作区", now, now),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, title, messages, workspace_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_sid, user_id, title or "新对话", messages_json, _sid, now, now)
        )
        conn.commit()
        return get_session(_sid)

    # 纵深防御：明确指定了归属用户却与会话实际拥有者不符时，拒绝写入。
    # 上游（chat.py / sessions.py）应已做归属校验；这里兜住「上游漏校验」的情况，
    # 避免把消息写进他人会话造成跨租户污染。
    if user_id is not None and existing["user_id"] != user_id:
        logger.warning(
            f"拒绝写入他人会话 session={session_id} (owner={existing['user_id']}, 请求={user_id})"
        )
        return None

    if title:
        conn.execute(
            "UPDATE sessions SET messages = ?, title = ?, updated_at = ? WHERE id = ?",
            (messages_json, title, now, session_id)
        )
    else:
        conn.execute(
            "UPDATE sessions SET messages = ?, updated_at = ? WHERE id = ?",
            (messages_json, now, session_id)
        )
    conn.commit()
    return get_session(session_id)


def rename_session(session_id: str, title: str) -> Optional[dict]:
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
        (title, now, session_id)
    )
    conn.commit()
    return get_session(session_id)


def set_session_pinned(session_id: str, user_id: int, pinned: bool) -> bool:
    """置顶/取消置顶。必须在 WHERE 里带 user_id，避免越权改他人会话。"""
    conn = _get_connection()
    cur = conn.execute(
        "UPDATE sessions SET pinned = ? WHERE id = ? AND user_id = ?",
        (1 if pinned else 0, session_id, user_id),
    )
    conn.commit()
    return cur.rowcount > 0


def delete_session(session_id: str) -> bool:
    conn = _get_connection()
    cursor = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    conn.commit()
    return cursor.rowcount > 0


def search_sessions(user_id: int, query: str) -> list[dict]:
    conn = _get_connection()
    import json
    like_q = f"%{query}%"
    rows = conn.execute(
        "SELECT s.id, s.user_id, s.title, s.created_at, s.updated_at, COALESCE(s.pinned, 0) AS pinned, "
        "COALESCE(s.archived, 0) AS archived, COALESCE(s.sort_order, 0) AS sort_order, "
        "COALESCE(NULLIF(s.workspace_id, ''), s.id) AS workspace_id, "
        "COALESCE(w.name, '') AS workspace_name, COALESCE(w.kind, 'single') AS workspace_kind, s.messages "
        "FROM sessions s LEFT JOIN workspaces w ON w.id = COALESCE(NULLIF(s.workspace_id, ''), s.id) "
        "WHERE s.user_id = ? AND (s.title LIKE ? OR s.messages LIKE ?) "
        "ORDER BY COALESCE(s.pinned, 0) DESC, s.updated_at DESC LIMIT 50",
        (user_id, like_q, like_q)
    ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        messages = json.loads(d.get("messages", "[]"))
        d["message_count"] = len(messages) // 2
        d.pop("messages", None)
        result.append(d)
    return result


# ===== 模型配置加密与存储 =====

import base64 as _base64

from agent.crypto_utils import secure_encrypt, secure_decrypt

_SECRET_KEY_FILE = os.path.join(DB_DIR, ".db_secret")


def _get_or_create_secret() -> bytes:
    if os.path.isfile(_SECRET_KEY_FILE):
        with open(_SECRET_KEY_FILE, "rb") as f:
            return f.read()
    secret = secrets.token_bytes(32)
    with open(_SECRET_KEY_FILE, "wb") as f:
        f.write(secret)
    try:
        os.chmod(_SECRET_KEY_FILE, 0o600)
    except Exception:
        pass
    return secret


def _encrypt_db(plaintext: str) -> str:
    """加密明文（AEAD，见 agent.crypto_utils）；空明文返回空串。"""
    if not plaintext:
        return ""
    return secure_encrypt(plaintext, _get_or_create_secret())


def _decrypt_db(ciphertext: str) -> str:
    """解密明文；自动兼容旧 XOR 格式，损坏/密钥错误抛异常由调用方兜底。"""
    if not ciphertext:
        return ""
    return secure_decrypt(ciphertext, _get_or_create_secret())


def _mask_key(key: str) -> str:
    if not key:
        return "(未设置)"
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def get_model_config(user_id: int = None) -> Optional[dict]:
    conn = _get_connection()
    if user_id is not None:
        row = conn.execute("SELECT * FROM model_configs WHERE user_id = ?", (user_id,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM model_configs WHERE user_id IS NULL").fetchone()
    if not row:
        return None
    d = dict(row)
    d["api_key"] = _decrypt_db(d.get("api_key_encrypted", ""))
    d["api_key_masked"] = _mask_key(d["api_key"])
    # 思考模式：优先读 thinking_mode 列；旧库无该列时由 show_thought 兼容推导
    raw_mode = d.get("thinking_mode")
    if raw_mode:
        d["thinking_mode"] = raw_mode
    else:
        d["thinking_mode"] = "high" if d.get("show_thought") else "low"
    try:
        d["max_iterations"] = int(d.get("max_iterations") or 10)
    except (TypeError, ValueError):
        d["max_iterations"] = 10

    # 温度策略：mode 缺省为 auto；base 缺省为 0.7
    raw_mode = d.get("temperature_mode")
    d["temperature_mode"] = raw_mode if raw_mode in ("static", "auto") else "auto"
    try:
        d["temperature"] = float(d.get("temperature") if d.get("temperature") is not None else 0.7)
    except (TypeError, ValueError):
        d["temperature"] = 0.7
    return d


def resolve_model_config(user_id: int, entry_id: int = None, session_id: str = None,
                        include_hidden: bool = False) -> dict:
    """解析本次请求真正生效的模型配置。

    职责分两块，不要混：
    - **模型与凭据**（用哪个模型、走哪家地址、拿哪把 key）交给 `model_store.resolve_active_model`，
      它按「请求指定 → 会话记录 → 用户默认 → 平台默认」四级取值，每级都校验归属。
    - **用户偏好**（思考强度 / 温度策略 / 迭代次数）仍存在 `model_configs`，这里合并。

    旧字段名（model_name / base_url / api_key / api_key_masked / config_type）全部保留，
    因此所有历史调用方无需改动。新结构查不到时才回落旧的单模型字段（未迁移环境的兜底）。
    """
    base = {
        "api_key": "", "base_url": "", "model_name": "",
        "context_limit": "", "api_key_masked": "(未设置)",
        "config_type": "none", "entry_owner": "",
        "entry_id": None, "provider_id": None, "provider_name": "",
        "model_id": "", "display_name": "", "resolved_from": "",
        "thinking_mode": "low", "max_iterations": 10,
        "temperature_mode": "auto", "temperature": 0.7,
    }
    global_cfg = get_model_config(None) or {}
    personal = get_model_config(user_id) or {}

    merged = dict(base)

    # 偏好：平台默认值打底，个人非空覆盖
    for key in ("thinking_mode", "max_iterations", "temperature_mode", "temperature"):
        val = global_cfg.get(key)
        if val is not None and val != "":
            merged[key] = val
    for key in ("thinking_mode", "max_iterations", "temperature_mode", "temperature"):
        val = personal.get(key)
        if key in ("max_iterations", "temperature"):
            if val is not None:
                merged[key] = val
        elif val not in (None, ""):
            merged[key] = val

    # 模型与凭据：新两层结构
    active = None
    try:
        from server.stores import model as model_store
        active = model_store.resolve_active_model(
            user_id, entry_id=entry_id, session_id=session_id,
            include_hidden=include_hidden,
        )
    except Exception as e:
        logger.warning(f"两层结构解析模型失败，回退旧逻辑: {e}")

    if active:
        merged.update({
            "api_key": active.get("api_key", ""),
            "api_key_masked": active.get("api_key_masked", "(未设置)"),
            "base_url": active.get("base_url", ""),
            "model_name": active.get("model_id", ""),
            "model_id": active.get("model_id", ""),
            "display_name": active.get("display_name", ""),
            "context_limit": active.get("context_limit", "") or "",
            "config_type": active.get("config_type", "platform"),
            "entry_id": active.get("entry_id"),
            "entry_owner": active.get("entry_owner", ""),
            "provider_id": active.get("provider_id"),
            "provider_name": active.get("provider_name", ""),
            "resolved_from": active.get("resolved_from", ""),
        })
    else:
        # 旧字段只在「从未迁移」的环境里兜底。迁移完成（legacy_migrated=1）后，
        # 管理员删除全局模型就必须真的没有模型，不能从 model_configs 的旧字段捡回来。
        if not (global_cfg.get("legacy_migrated") or personal.get("legacy_migrated")):
            # ===== 兜底：旧单模型字段 =====
            merged.update({k: v for k, v in global_cfg.items() if v not in (None, "")})
            merged["config_type"] = "global"
            if personal:
                p_api_key = personal.get("api_key")
                p_model = personal.get("model_name")
                p_base = personal.get("base_url")
                has_endpoint = bool(p_model not in (None, "")) or bool(p_base not in (None, ""))
                for key in ("model_name", "base_url", "context_limit"):
                    val = personal.get(key)
                    if val not in (None, ""):
                        merged[key] = val
                if has_endpoint and p_api_key:
                    merged["api_key"] = p_api_key
                    merged["api_key_masked"] = personal.get("api_key_masked", "(未设置)")
                else:
                    merged["api_key"] = global_cfg.get("api_key")
                    merged["api_key_masked"] = global_cfg.get("api_key_masked")
                merged["config_type"] = "personal" if has_endpoint else "global"
            merged["model_id"] = merged.get("model_name", "")
            merged["display_name"] = merged.get("model_name", "")
            merged["resolved_from"] = "legacy"
        else:
            merged["config_type"] = "none"
            merged["resolved_from"] = ""

    if merged.get("thinking_mode") not in ("off", "low", "high", "max"):
        merged["thinking_mode"] = "low"
    if merged.get("temperature_mode") not in ("static", "auto"):
        merged["temperature_mode"] = "auto"
    try:
        merged["temperature"] = float(merged.get("temperature", 0.7) or 0.7)
    except (TypeError, ValueError):
        merged["temperature"] = 0.7
    return merged


def save_model_config(user_id: int = None, clear_api_key: bool = False, **kwargs) -> dict:
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    updates = {}
    if "api_key" in kwargs:
        updates["api_key_encrypted"] = _encrypt_db(kwargs["api_key"] or "")
    elif clear_api_key:
        # 保存时未提供 key（前端密码框留空）：清空个人 key，使其回落全局。
        # 否则旧 key 会被一直保留，造成「全局模型 + 旧个人 key」的 401。
        updates["api_key_encrypted"] = _encrypt_db("")
    if "base_url" in kwargs:
        updates["base_url"] = kwargs["base_url"] or ""
    if "model_name" in kwargs:
        updates["model_name"] = kwargs["model_name"] or ""
    if "context_limit" in kwargs:
        updates["context_limit"] = kwargs["context_limit"] or ""
    if "thinking_mode" in kwargs:
        val = (kwargs["thinking_mode"] or "low").strip().lower()
        if val not in ("off", "low", "high", "max"):
            raise ValueError("思考模式必须是 off/low/high/max 之一")
        updates["thinking_mode"] = val
    if "max_iterations" in kwargs:
        try:
            updates["max_iterations"] = max(1, int(kwargs["max_iterations"]))
        except (TypeError, ValueError):
            updates["max_iterations"] = 10
    if "temperature_mode" in kwargs:
        val = (kwargs["temperature_mode"] or "auto").strip().lower()
        if val not in ("static", "auto"):
            raise ValueError("温度策略必须是 static/auto 之一")
        updates["temperature_mode"] = val
    if "temperature" in kwargs:
        try:
            updates["temperature"] = max(0.0, min(2.0, float(kwargs["temperature"])))
        except (TypeError, ValueError):
            updates["temperature"] = 0.7

    if user_id is not None:
        existing = conn.execute("SELECT id FROM model_configs WHERE user_id = ?", (user_id,)).fetchone()
    else:
        existing = conn.execute("SELECT id FROM model_configs WHERE user_id IS NULL").fetchone()

    if existing:
        if not updates:
            return get_model_config(user_id)
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE model_configs SET {set_clause}, updated_at = ? WHERE id = ?",
                     list(updates.values()) + [now, existing["id"]])
    else:
        fields = ["user_id"] + list(updates.keys()) + ["created_at", "updated_at"]
        placeholders = ", ".join("?" for _ in fields)
        values = [user_id] + list(updates.values()) + [now, now]
        conn.execute(f"INSERT INTO model_configs ({', '.join(fields)}) VALUES ({placeholders})", values)

    conn.commit()
    return get_model_config(user_id)


def delete_model_config(user_id: int) -> bool:
    conn = _get_connection()
    cursor = conn.execute("DELETE FROM model_configs WHERE user_id = ?", (user_id,))
    conn.commit()
    return cursor.rowcount > 0


def get_search_config() -> dict:
    conn = _get_connection()
    row = conn.execute("SELECT * FROM search_config WHERE id = 1").fetchone()
    if not row:
        return {
            "provider": "tavily",
            "tavily_api_key": "", "tavily_api_key_masked": "(未设置)",
            "deepseek_api_key": "", "deepseek_api_key_masked": "(未设置)",
        }
    d = dict(row)
    d["provider"] = (d.get("provider") or "tavily").strip().lower()
    d["tavily_api_key"] = _decrypt_db(d.get("tavily_api_key_encrypted", ""))
    d["tavily_api_key_masked"] = _mask_key(d["tavily_api_key"])
    d["deepseek_api_key"] = _decrypt_db(d.get("deepseek_api_key_encrypted", ""))
    d["deepseek_api_key_masked"] = _mask_key(d["deepseek_api_key"])
    return d


def save_search_config(tavily_api_key: str = None, provider: str = None,
                       deepseek_api_key: str = None) -> dict:
    """保存联网搜索配置。

    三个参数都支持"只改一项"：传 None 表示保持原值（空串表示清空）。
    这样前端只改供应商时不必把已存的 Key 再回传一遍（回传等于把明文又发一次）。
    """
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = conn.execute("SELECT * FROM search_config WHERE id = 1").fetchone()
    row = dict(existing) if existing else {}

    new_tavily = (_encrypt_db(tavily_api_key) if tavily_api_key is not None
                  else row.get("tavily_api_key_encrypted", ""))
    new_deepseek = (_encrypt_db(deepseek_api_key) if deepseek_api_key is not None
                    else row.get("deepseek_api_key_encrypted", ""))
    new_provider = ((provider or "").strip().lower()
                    or row.get("provider") or "tavily")
    if new_provider not in ("tavily", "deepseek"):
        new_provider = "tavily"

    if existing:
        conn.execute(
            "UPDATE search_config SET tavily_api_key_encrypted = ?, "
            "deepseek_api_key_encrypted = ?, provider = ?, updated_at = ? WHERE id = 1",
            (new_tavily, new_deepseek, new_provider, now)
        )
    else:
        conn.execute(
            "INSERT INTO search_config (id, tavily_api_key_encrypted, "
            "deepseek_api_key_encrypted, provider, created_at, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?)",
            (new_tavily, new_deepseek, new_provider, now, now)
        )
    conn.commit()
    return get_search_config()


def log_tool_operation(tool_name: str, operation: str, operator: str = "",
                       operator_id: int = 0, details: str = ""):
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO tool_operation_logs (tool_name, operation, operator, operator_id, details, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (tool_name, operation, operator, operator_id, details, now)
    )
    conn.commit()


def get_tool_operation_logs(tool_name: str = None, operation: str = None,
                            limit: int = 100, offset: int = 0) -> list[dict]:
    conn = _get_connection()
    conditions = []
    params = []

    if tool_name:
        conditions.append("tool_name = ?")
        params.append(tool_name)
    if operation:
        conditions.append("operation = ?")
        params.append(operation)

    where_clause = ""
    if conditions:
        where_clause = "WHERE " + " AND ".join(conditions)

    params.extend([limit, offset])
    rows = conn.execute(
        f"SELECT id, tool_name, operation, operator, operator_id, details, created_at "
        f"FROM tool_operation_logs {where_clause} "
        f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
        params
    ).fetchall()
    return [dict(r) for r in rows]


# ---- 用户技能管理 ----

def get_user_skills(user_id: int, enabled_only: bool = False, skill_name: str = None) -> list[dict]:
    """获取用户自建技能列表

    Args:
        user_id: 用户 ID
        enabled_only: 是否仅返回启用的技能
        skill_name: 按名称筛选

    Returns:
        list[dict]: 技能列表
    """
    conn = _get_connection()
    conditions = ["user_id = ?"]
    params = [user_id]

    if enabled_only:
        conditions.append("enabled = 1")
    if skill_name:
        conditions.append("skill_name = ?")
        params.append(skill_name)

    where = " AND ".join(conditions)
    rows = conn.execute(
        f"SELECT id, user_id, skill_name, skill_content, skill_scripts, enabled, "
        f"source, risk_level, confirmed_at, skill_version, code_hash, manifest_json, "
        f"created_at, updated_at "
        f"FROM user_skills WHERE {where} ORDER BY skill_name",
        params
    ).fetchall()
    return [dict(r) for r in rows]


def get_disabled_system_skills(user_id: int = None) -> set:
    """获取被禁用的技能名称集合

    从 user_skills 表中查询 enabled=0 的记录。禁用状态按用户隔离：
    传入 user_id 时只返回该用户禁用的技能；不传则返回全局（仅为兼容旧调用保留）。

    Args:
        user_id: 用户 ID

    Returns:
        set: 被禁用的技能名称集合
    """
    conn = _get_connection()
    if user_id is None:
        rows = conn.execute(
            "SELECT DISTINCT skill_name FROM user_skills WHERE enabled = 0"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT skill_name FROM user_skills "
            "WHERE enabled = 0 AND user_id = ?",
            (user_id,)
        ).fetchall()
    return {r["skill_name"] for r in rows}


def save_user_skill(user_id: int, skill_name: str, skill_content: str,
                    skill_scripts: str = "[]", enabled: int = 1,
                    source: str = None, risk_level: str = None,
                    confirmed_at: str = None, skill_version: int = None,
                    code_hash: str = None, manifest_json: str = None) -> dict:
    """创建或更新用户技能

    Args:
        user_id: 用户 ID
        skill_name: 技能名称
        skill_content: SKILL.md 内容
        skill_scripts: 脚本 JSON 数组
        enabled: 是否启用（1=启用, 0=禁用）
        source: 来源（editor=手工创建 / uploaded=上传安装）。**仅 INSERT 时生效**，
                显式传值才会在 UPDATE 时改写 —— 防止同步类调用顺手把来源冲掉。
        risk_level / confirmed_at: 上传安装时的风险等级与用户确认时间（同上，仅显式传值才改写）

    Returns:
        dict: 保存后的技能记录
    """
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    existing = conn.execute(
        "SELECT id FROM user_skills WHERE user_id = ? AND skill_name = ?",
        (user_id, skill_name)
    ).fetchone()

    if existing:
        fields = ["skill_content = ?", "skill_scripts = ?", "enabled = ?", "updated_at = ?"]
        params = [skill_content, skill_scripts, enabled, now]
        if source is not None:
            fields.append("source = ?")
            params.append(source)
        if risk_level is not None:
            fields.append("risk_level = ?")
            params.append(risk_level)
        if confirmed_at is not None:
            fields.append("confirmed_at = ?")
            params.append(confirmed_at)
        if skill_version is not None:
            fields.append("skill_version = ?")
            params.append(int(skill_version))
        if code_hash is not None:
            fields.append("code_hash = ?")
            params.append(str(code_hash))
        if manifest_json is not None:
            fields.append("manifest_json = ?")
            params.append(str(manifest_json))
        params.append(existing["id"])
        conn.execute(
            f"UPDATE user_skills SET {', '.join(fields)} WHERE id = ?",
            params
        )
        conn.commit()
        return dict(conn.execute(
            "SELECT * FROM user_skills WHERE id = ?", (existing["id"],)
        ).fetchone())
    else:
        conn.execute(
            "INSERT INTO user_skills (user_id, skill_name, skill_content, skill_scripts, "
            "enabled, source, risk_level, confirmed_at, skill_version, code_hash, "
            "manifest_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, skill_name, skill_content, skill_scripts, enabled,
             source or "editor", risk_level or "low", confirmed_at,
             int(skill_version or 1), str(code_hash or ""), str(manifest_json or "{}"), now, now)
        )
        conn.commit()
        return dict(conn.execute(
            "SELECT * FROM user_skills WHERE id = last_insert_rowid()"
        ).fetchone())


def delete_user_skill(skill_id: int) -> bool:
    """删除用户技能

    Args:
        skill_id: 技能 ID

    Returns:
        bool: 是否删除成功
    """
    conn = _get_connection()
    cursor = conn.execute("DELETE FROM user_skills WHERE id = ?", (skill_id,))
    conn.commit()
    return cursor.rowcount > 0


def toggle_user_skill(skill_id: int, enabled: int) -> bool:
    """启用/禁用技能

    Args:
        skill_id: 技能 ID
        enabled: 1=启用, 0=禁用

    Returns:
        bool: 是否操作成功
    """
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor = conn.execute(
        "UPDATE user_skills SET enabled = ?, updated_at = ? WHERE id = ?",
        (enabled, now, skill_id)
    )
    conn.commit()
    return cursor.rowcount > 0


def update_user_skill(skill_id: int, skill_content: str = None,
                      skill_scripts: str = None, enabled: int = None) -> bool:
    """更新用户技能

    Args:
        skill_id: 技能 ID
        skill_content: 新的 SKILL.md 内容
        skill_scripts: 新的脚本 JSON
        enabled: 启用状态

    Returns:
        bool: 是否更新成功
    """
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    fields = []
    params = []
    if skill_content is not None:
        fields.append("skill_content = ?")
        params.append(skill_content)
    if skill_scripts is not None:
        fields.append("skill_scripts = ?")
        params.append(skill_scripts)
    if enabled is not None:
        fields.append("enabled = ?")
        params.append(enabled)

    if not fields:
        return True

    fields.append("updated_at = ?")
    params.append(now)
    params.append(skill_id)

    cursor = conn.execute(
        f"UPDATE user_skills SET {', '.join(fields)} WHERE id = ?",
        params
    )
    conn.commit()
    return cursor.rowcount > 0

# ==================== 用户自建智能体（个人能力池）====================
# 与 user_skills 同一套隔离口径：user_id 必须是内部整数 db_id。
# 通用能力池是 agent/profiles/*.yaml（只读），个人池是这张表；同名时个人
# 覆盖通用，便于用户给内置角色改写成自己的版本，而不动系统文件。

def get_user_agents(user_id: int, enabled_only: bool = False) -> list[dict]:
    """取某用户自建的智能体列表（按名字排序）。"""
    conn = _get_connection()
    where = "user_id = ?"
    if enabled_only:
        where += " AND enabled = 1"
    rows = conn.execute(
        f"SELECT id, user_id, agent_name, description, system_prompt, "
        f"assigned_skills, enabled, created_at, updated_at "
        f"FROM user_agents WHERE {where} ORDER BY agent_name",
        (user_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["assigned_skills"] = json.loads(d.get("assigned_skills") or "[]")
        except Exception:
            d["assigned_skills"] = []
        out.append(d)
    return out


def save_user_agent(user_id: int, agent_name: str, description: str,
                    system_prompt: str, assigned_skills: list = None,
                    enabled: int = 1) -> dict:
    """新建或更新一个用户自建智能体。返回落库后的记录。"""
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    skills_json = json.dumps(list(assigned_skills or []), ensure_ascii=False)
    row = conn.execute(
        "SELECT id FROM user_agents WHERE user_id = ? AND agent_name = ?",
        (user_id, agent_name),
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE user_agents SET description=?, system_prompt=?, assigned_skills=?, "
            "enabled=?, updated_at=? WHERE id=?",
            (description or "", system_prompt or "", skills_json, int(enabled), now, row["id"]),
        )
        aid = row["id"]
    else:
        cur = conn.execute(
            "INSERT INTO user_agents (user_id, agent_name, description, system_prompt, "
            "assigned_skills, enabled, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, agent_name, description or "", system_prompt or "", skills_json,
             int(enabled), now, now),
        )
        aid = cur.lastrowid
    conn.commit()
    r = conn.execute("SELECT * FROM user_agents WHERE id=?", (aid,)).fetchone()
    d = dict(r)
    d["assigned_skills"] = json.loads(d.get("assigned_skills") or "[]")
    return d


def delete_user_agent(user_id: int, agent_name: str) -> bool:
    """删除用户自建智能体（只能删自己的，靠 user_id 条件保证隔离）。"""
    conn = _get_connection()
    cur = conn.execute(
        "DELETE FROM user_agents WHERE user_id = ? AND agent_name = ?",
        (user_id, agent_name),
    )
    conn.commit()
    return cur.rowcount > 0


def toggle_user_agent(user_id: int, agent_name: str, enabled: bool) -> bool:
    """切换用户自建智能体启用状态。"""
    conn = _get_connection()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "UPDATE user_agents SET enabled=?, updated_at=? WHERE user_id=? AND agent_name=?",
        (int(bool(enabled)), now, user_id, agent_name),
    )
    conn.commit()
    return cur.rowcount > 0
