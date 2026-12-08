"""用户自建智能体的委派工具（按用户隔离）。

## 隔离口径（三层，与 user_tools.py 完全同构）

1. **注册表键带用户前缀**：`u{db_id}__delegate_{name}`。两个用户建了同名
   智能体不会互相覆盖；底层 AgentPool 里的 profile / 实例也用 `u{db_id}__`
   命名空间，避免 A 的 system_prompt 被 B 的委派请求复用。
2. **下发清单时改名**：`_filter_disabled_tools` 已有逻辑把 `u{uid}__` 前缀
   剥掉，模型看到的是自然名 `delegate_{name}`。
3. **执行前归属校验**：工具函数再确认调用者就是所有者，防"猜到名字直接调"。

## 与通用池的关系

通用池（`agent/profiles/*.yaml`）在启动时一次注册，全局只读。个人池是
`user_agents` 表，每个请求按当前用户动态注册（跟用户技能脚本同一时机）。
同名时个人池**不覆盖**通用池的全局工具键 —— 个人版本活在带前缀的私有
命名空间里，被模型看到时才会撞名，所以建个人智能体时 API 会拒绝与通用
池重名。
"""
import hashlib
import json

from agent.logger import get_logger
from server.database import get_user_agents
from server.user_tools import tool_name_for as _base_tool_name_for

logger = get_logger(__name__)

_owned = {}        # {user_id: set(registry_key)}
_fingerprints = {}  # {registry_key: fingerprint}


def tool_name_for(user_id: int, agent_name: str) -> str:
    """注册表里的键：u{uid}__delegate_{name}。"""
    return _base_tool_name_for(int(user_id), f"delegate_{agent_name}")


def profile_key(user_id: int, agent_name: str) -> str:
    """AgentPool 里的 profile / 实例键，同样带用户命名空间。"""
    return f"u{int(user_id)}__{agent_name}"


def _fingerprint(row: dict) -> str:
    payload = {
        "name": row.get("agent_name", ""),
        "desc": row.get("description", "") or "",
        "prompt": row.get("system_prompt", "") or "",
        "skills": row.get("assigned_skills", []) or [],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _wrap(owner_id: int, pool, pkey: str):
    """归属校验 + 委派。第三层防线（第一层清单过滤、第二层前缀隔离）。"""

    def _call(task, _user_id=None, _public_id=None, _session_id=None):
        if _user_id is not None and int(_user_id) != int(owner_id):
            logger.warning(
                f"拒绝跨用户调用个人智能体: owner={owner_id} caller={_user_id}"
            )
            return "Error: 无权调用该智能体（它属于其他用户）"
        return pool.delegate(
            pkey, task, _user_id,
            public_id=_public_id, session_id=_session_id,
        )

    return _call


def ensure_user_agents(registry, agent_pool, user_id: int) -> set:
    """按当前用户对账一次个人智能体的委派工具。

    纯库读 + 注册表操作，不联网、不调模型。用户新建/改了智能体后下一句话
    就生效，不需要重启服务。
    """
    if registry is None or agent_pool is None or not user_id:
        return set()
    try:
        rows = get_user_agents(int(user_id), enabled_only=True)
    except Exception as e:
        logger.warning(f"读取用户智能体失败（不影响对话）: {e}")
        return set()

    want = set()
    try:
        listed = set(registry.list_tools())
    except Exception:
        listed = set()

    for row in rows:
        name = (row.get("agent_name") or "").strip()
        if not name:
            continue
        key = tool_name_for(user_id, name)
        pkey = profile_key(user_id, name)
        fp = _fingerprint(row)
        want.add(key)

        # 定义变了：先释放旧实例 + 摘掉旧工具，否则改了 system_prompt 不生效
        if _fingerprints.get(key) != fp:
            try:
                agent_pool.release_agent(pkey)
            except Exception:
                pass
            if key in listed:
                registry.unregister_tool(key)
                listed.discard(key)

        profile = {
            "name": pkey,
            "description": row.get("description") or f"委派任务给{name}（我的智能体）",
            "system_prompt": row.get("system_prompt") or "你是一个智能助手。",
            "assigned_skills": row.get("assigned_skills") or [],
            "max_iterations": 5,
            "timeout": 120,
        }
        try:
            agent_pool.register(profile)
        except Exception as e:
            logger.warning(f"注册个人智能体 profile 失败 {name}: {e}")
            continue

        if key not in listed:
            registry.register_tool(
                name=key,
                description=(row.get("description") or f"委派任务给我自建的智能体{name}")[:900],
                parameters={
                    "type": "object",
                    "properties": {
                        "task": {
                            "type": "string",
                            "description": f"委派给{name}的具体任务描述，越详细越好",
                        }
                    },
                    "required": ["task"],
                },
                func=_wrap(int(user_id), agent_pool, pkey),
                risk_level="safe",
            )
            listed.add(key)
        _fingerprints[key] = fp

    # 删掉 / 停用的：摘工具 + 释放实例，别留着还能被调用
    stale = set(_owned.get(int(user_id), set())) - want
    for key in stale:
        try:
            registry.unregister_tool(key)
        except Exception:
            pass
        _fingerprints.pop(key, None)
        try:
            from server.user_tools import strip_prefix
            plain = strip_prefix(key).replace("delegate_", "", 1)
            agent_pool.release_agent(profile_key(user_id, plain))
        except Exception:
            pass
    if stale:
        logger.info(f"已摘掉 {len(stale)} 个失效的个人智能体工具 (user={user_id})")
    _owned[int(user_id)] = want
    return want
