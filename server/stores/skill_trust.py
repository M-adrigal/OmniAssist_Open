"""按 Skill 版本保存用户信任。

信任只对 `version + code_hash` 生效：代码或能力清单一变，旧信任自动失效。
这是审批模型从“每次调用”改为“每个版本一次”的持久层。
"""
from __future__ import annotations

import json
from datetime import datetime

from agent.logger import get_logger

logger = get_logger("skill_trust")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _db():
    from server.database import _get_connection
    conn = _get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skill_trust (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            skill_name TEXT NOT NULL,
            skill_version INTEGER NOT NULL DEFAULT 1,
            code_hash TEXT NOT NULL,
            capabilities_json TEXT NOT NULL DEFAULT '{}',
            trusted_at TEXT,
            revoked_at TEXT,
            UNIQUE(user_id, skill_name)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_trust_user ON skill_trust(user_id)")
    conn.commit()
    return conn


def ensure_table(conn=None):
    try:
        if conn is None:
            _db()
            return True
        conn.execute("""
            CREATE TABLE IF NOT EXISTS skill_trust (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                skill_name TEXT NOT NULL,
                skill_version INTEGER NOT NULL DEFAULT 1,
                code_hash TEXT NOT NULL,
                capabilities_json TEXT NOT NULL DEFAULT '{}',
                trusted_at TEXT,
                revoked_at TEXT,
                UNIQUE(user_id, skill_name)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_trust_user ON skill_trust(user_id)")
        conn.commit()
        return True
    except Exception as e:
        logger.warning(f"建立 skill_trust 表失败: {e}")
        return False


def is_trusted(user_id: int, skill_name: str, version: int, code_hash: str) -> bool:
    if not user_id or not skill_name or not code_hash:
        return False
    try:
        conn = _db()
        row = conn.execute(
            "SELECT skill_version, code_hash, revoked_at FROM skill_trust "
            "WHERE user_id=? AND skill_name=?",
            (int(user_id), str(skill_name)),
        ).fetchone()
        return bool(row and not row["revoked_at"]
                    and int(row["skill_version"]) == int(version or 1)
                    and str(row["code_hash"]) == str(code_hash))
    except Exception as e:
        logger.warning(f"读取 Skill 信任失败: {e}")
        return False


def trust_version(user_id: int, skill_name: str, version: int, code_hash: str,
                  capabilities: dict = None) -> bool:
    if not user_id or not skill_name or not code_hash:
        return False
    try:
        conn = _db()
        now = _now()
        conn.execute(
            "INSERT INTO skill_trust "
            "(user_id, skill_name, skill_version, code_hash, capabilities_json, trusted_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT(user_id, skill_name) DO UPDATE SET "
            "skill_version=excluded.skill_version, code_hash=excluded.code_hash, "
            "capabilities_json=excluded.capabilities_json, trusted_at=excluded.trusted_at, revoked_at=NULL",
            (int(user_id), str(skill_name), int(version or 1), str(code_hash),
             json.dumps(capabilities or {}, ensure_ascii=False), now),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.warning(f"写入 Skill 信任失败: {e}")
        return False


def revoke(user_id: int, skill_name: str) -> bool:
    try:
        conn = _db()
        conn.execute(
            "UPDATE skill_trust SET revoked_at=?, trusted_at=NULL "
            "WHERE user_id=? AND skill_name=?",
            (_now(), int(user_id), str(skill_name)),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.warning(f"撤销 Skill 信任失败: {e}")
        return False


def get(user_id: int, skill_name: str) -> dict:
    try:
        conn = _db()
        row = conn.execute(
            "SELECT * FROM skill_trust WHERE user_id=? AND skill_name=?",
            (int(user_id), str(skill_name)),
        ).fetchone()
        if not row:
            return {}
        return {
            "skill_name": row["skill_name"],
            "skill_version": row["skill_version"],
            "code_hash": row["code_hash"],
            "capabilities": json.loads(row["capabilities_json"] or "{}"),
            "trusted_at": row["trusted_at"],
            "revoked_at": row["revoked_at"],
        }
    except Exception:
        return {}


def list_for_user(user_id: int) -> list:
    try:
        conn = _db()
        rows = conn.execute(
            "SELECT * FROM skill_trust WHERE user_id=? ORDER BY skill_name", (int(user_id),)
        ).fetchall()
        return [{
            "skill_name": r["skill_name"],
            "skill_version": r["skill_version"],
            "code_hash": r["code_hash"],
            "capabilities": json.loads(r["capabilities_json"] or "{}"),
            "trusted_at": r["trusted_at"],
            "revoked_at": r["revoked_at"],
        } for r in rows]
    except Exception:
        return []
