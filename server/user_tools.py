"""把用户技能的脚本注册成可调用的工具（按用户隔离）。

## 为什么需要这个模块

工具清单只在服务启动时由 `get_all_scripts()`（**不传 user_id**）构建，用户技能
（`agent/skills/user/{db_id}/`、DB 里的 user_skills）的脚本从来没进过清单。
结果是：用户建了技能，只有 SKILL.md 的说明进了提示词，脚本根本调不到 ——
"技能"对用户是半个空承诺。

## 隔离怎么做（这是本模块的重点）

三层，缺一不可：

1. **注册表键带用户前缀**：`u{db_id}__{脚本名}`。两个用户有同名脚本也不会互相覆盖，
   也不会撞上系统工具（更不会有人用 `web_search` 当脚本名把真工具顶掉）。
2. **下发清单时改写**：`_filter_disabled_tools` 只保留当前用户前缀的项，并把名字
   改回干净形式（`fetch_prices`）。**模型看到的是自然名字**，前缀只存在于注册表内部。
3. **执行前解析 + 归属校验**：模型传来的干净名字要映射回带前缀的键；
   执行器内部再校验一次调用者是不是所有者，防"猜到别人的名字直接调"。

## 风险等级

用户代码一律按 `_classify_skill_risk` 判（来源已修好会传染到脚本），
即 local_execution → exec + require_approval；不是系统技能那种免审批。
联网权限也不给（`allow_network=False`），要联网得管理员配 SANDBOX_NETWORK_ALLOWLIST。
"""
import hashlib
import json
import re

from agent.logger import get_logger

logger = get_logger(__name__)

PREFIX_SEP = "__"
_MAX_TOOL_NAME = 64

# 这个用户当前由本模块注册的键 / 每个键对应的「定义指纹」。
# 只用注册表本身判断「注册过没有」会漏掉最关键的一半：**注册过 ≠ 定义还是新的**。
# 用户改了脚本参数、删掉重建同名工具，注册表里那份闭包仍指向旧定义，
# 于是「工具改了不生效、创建了同名工具反而调不通」，只能重启服务才恢复。
_owned = {}       # {user_id: set(key)}
_fingerprints = {}  # {key: fingerprint}


def _fingerprint(skill, script) -> str:
    """一段脚本会影响「模型看到什么 / 调起来是什么」的全部内容。

    不包含脚本路径与 mtime：路径可能随重启变化，mtime 会在没有语义变化时跳。
    """
    payload = {
        "skill": getattr(skill, "name", ""),
        "desc": getattr(script, "description", "") or "",
        "params": getattr(script, "parameters", None) or {},
        "mode": getattr(script, "execution_mode", "") or "",
        "source": getattr(script, "source", "") or "",
        "http": getattr(script, "http_config", None),
        "deps": getattr(script, "dependencies", None),
        "fmt": getattr(script, "response_formatter", None),
        # 能力清单/版本变化会改变沙箱 profile，必须重新注册闭包。
        "manifest": getattr(skill, "manifest", None) or {},
        "version": getattr(skill, "version", 1),
        "code_hash": getattr(skill, "code_hash", ""),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _sanitize(name: str) -> str:
    """OpenAI 工具名只允许字母数字下划线和短横线，其余替换掉。"""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", (name or "").strip())[:40]


def tool_name_for(user_id: int, script_name: str) -> str:
    """注册表里的键：u{uid}__{脚本名}，并截断到长度上限。"""
    prefix = f"u{int(user_id)}{PREFIX_SEP}"
    return (prefix + _sanitize(script_name))[:_MAX_TOOL_NAME]


def strip_prefix(name: str) -> str:
    """把注册表键还原成给模型/界面看的名字。非用户工具原样返回。"""
    if not name or PREFIX_SEP not in name:
        return name
    head, _, tail = name.partition(PREFIX_SEP)
    if head.startswith("u") and head[1:].isdigit():
        return tail
    return name


def is_foreign_user_tool(name: str, user_id) -> bool:
    """是不是"别的用户"的工具。用于下发清单时剔除。"""
    if not name or PREFIX_SEP not in name:
        return False
    head, _, _ = name.partition(PREFIX_SEP)
    if not (head.startswith("u") and head[1:].isdigit()):
        return False
    try:
        return int(head[1:]) != int(user_id)
    except (TypeError, ValueError):
        return True


def resolve_tool_name(registry, name: str, user_id) -> str:
    """模型传来的干净名字 → 注册表键。找不到就返回原名（交给上层报 not found）。"""
    if not name or registry is None or not user_id:
        return name
    try:
        tools = registry.list_tools()
    except Exception:
        return name
    if name in tools:
        return name
    candidate = tool_name_for(user_id, name)
    return candidate if candidate in tools else name


def _wrap_owner(owner_id, inner):
    """归属校验：只有所有者能调。第二层防线（第一层是清单过滤）。"""

    def _call(**kwargs):
        caller = kwargs.pop("_user_id", None)
        if caller is not None and int(caller) != int(owner_id):
            logger.warning(
                f"拒绝跨用户调用用户技能工具: owner={owner_id} caller={caller}"
            )
            return "Error: 无权调用该工具（它属于其他用户的技能）"
        # 归属校验通过后必须把真实用户 ID 交回执行器：
        # create_local_executor 用它选择用户沙箱、文件隔离目录和密钥。
        return inner(_user_id=owner_id, **kwargs)

    return _call


def _user_secret_provider(user_id: int, allowed=None) -> dict:
    """用户技能运行时可读取的个人密钥；只在沙箱内通过函数取，不写命令行/日志。

    allowed 非空时只注入 manifest 声明的名字，避免“一个技能拿到用户全部密钥”。
    """
    try:
        from agent import user_secrets
        _allow = None if allowed is None else set(allowed or [])
        names = [m.get("key_name") for m in user_secrets.list_user_secret_meta(user_id)
                 if m.get("key_name") and m.get("status") != "pending"
                 and (_allow is None or m.get("key_name") in _allow)]
        return {n: user_secrets.get_user_secret(user_id, n, "") for n in names}
    except Exception as e:
        logger.warning(f"读取用户技能密钥失败（按空处理）: {e}")
        return {}


def _execution_profile(user_id: int, manifest: dict) -> dict:
    """复制能力清单；Docker 运行时额外挂上 Skill 级出口代理 URL。"""
    import copy as _copy
    profile = _copy.deepcopy(manifest or {})
    try:
        caps = profile.get("capabilities") or {}
        domains = ((caps.get("network") or {}).get("domains") or [])
        _runtime = str((profile.get("runtime") or "")).lower()
        if domains and ((os.environ.get("SKILL_SANDBOX") or "").lower() in ("docker", "require")
                        or _runtime == "docker"):
            from server.database import get_user_by_id
            from server.net.egress_proxy import get_proxy_url
            u = get_user_by_id(user_id) or {}
            public_id = u.get("public_id") or ""
            if public_id:
                profile["_proxy_url"] = get_proxy_url("strict", public_id, domains)
    except Exception as e:
        logger.warning(f"构建 Skill 出口代理失败（按无代理处理）: {e}")
    return profile


def ensure_user_tools(registry, skill_registry, user_id, disabled_names=None,
                      sandbox_pool=None, llm_client=None,
                      executor_factory=None, classify_risk=None) -> set:
    """把当前用户技能里的脚本注册成工具，并让注册表与磁盘保持同步。

    做的是**对账**，不是只增不减：
    - 新脚本 → 注册
    - 脚本被改了（参数 / 说明 / 执行方式）→ 换掉旧的
    - 脚本被删、技能被关 → 摘掉

    这三件事以前都要求重启进程，因为「注册表里有这个键」被当成了「不需要动」。
    用户改完脚本发现模型还在按旧参数调、删掉工具后它还在清单里，都是这一条造成的。

    Args:
        registry: ToolRegistry 全局实例。
        skill_registry: SkillRegistry 实例（需已加载该用户的技能）。
        user_id: 用户内部整数 ID。
        disabled_names: 被禁用的技能名集合（这些不注册）。
        sandbox_pool / llm_client: 交给执行器。
        executor_factory / classify_risk: 可注入，便于测试（生产用默认）。

    Returns:
        set: 当前有效的注册表键。
    """
    names = set()
    if registry is None or skill_registry is None or not user_id:
        return names

    if executor_factory is None:
        from agent.main import _create_executor as executor_factory
    if classify_risk is None:
        # 直接从 agent 层取真相源，不绕道 server.main（后者已改成同一函数的别名，
        # 但直连能避免为一次风险查询去 import 整个主应用）。
        from agent.tools import classify_skill_risk as classify_risk

    try:
        skills = skill_registry.get_enabled_skills(user_id, disabled_names)
    except Exception as e:
        logger.warning(f"读取用户技能失败（不影响对话）: {e}")
        return names

    for skill in skills.values():
        # 只管用户技能；系统技能的脚本启动时已注册
        if getattr(skill, "is_system", True):
            continue
        skill_manifest = getattr(skill, "manifest", None) or {}
        skill_version = int(getattr(skill, "version", 1) or 1)
        skill_hash = str(getattr(skill, "code_hash", "") or "")
        _declared_secrets = ((skill_manifest.get("capabilities") or {}).get("secrets") or [])
        _declared_domains = (((skill_manifest.get("capabilities") or {}).get("network") or {}).get("domains") or [])
        _profile = _execution_profile(user_id, skill_manifest)
        for script in getattr(skill, "scripts", []) or []:
            key = tool_name_for(user_id, script.name)
            names.add(key)
            try:
                fp = _fingerprint(skill, script)
                if key in registry.list_tools():
                    if _fingerprints.get(key) == fp:
                        continue
                    # 定义变了：必须先摘掉，否则 register_tool 覆盖后旧闭包仍可能被
                    # 已在进行中的这一轮抓到，模型会看到两份不同的参数定义。
                    registry.unregister_tool(key)
                    logger.info(f"用户技能工具定义变化，重新注册: {key}")
                _factory_kwargs = dict(
                    sandbox_pool=sandbox_pool,
                    allow_network=bool(_declared_domains),
                )
                _secret_provider = (lambda uid, _n=_declared_secrets:
                                    _user_secret_provider(uid, _n))
                try:
                    inner = executor_factory(
                        script.name, script.description, script.execution_mode,
                        script.source, script.http_config, llm_client,
                        script.dependencies, script.response_formatter,
                        secret_provider=_secret_provider,
                        execution_profile=_profile,
                        **_factory_kwargs,
                    )
                except TypeError:
                    # 兼容测试/旧注入器：没有扩展参数时退回原签名。
                    inner = executor_factory(
                        script.name, script.description, script.execution_mode,
                        script.source, script.http_config, llm_client,
                        script.dependencies, script.response_formatter,
                        **_factory_kwargs,
                    )
                risk, need_approval, risk_desc = classify_risk(script)
                registry.register_tool(
                    name=key,
                    description=f"[{skill.name}] {script.description}",
                    parameters=script.parameters,
                    func=_wrap_owner(user_id, inner),
                    risk_level=risk,
                    risk_description=risk_desc,
                    require_approval=need_approval,
                    skill_name=skill.name,
                    skill_version=skill_version,
                    skill_code_hash=skill_hash,
                    skill_manifest=skill_manifest,
                )
                _fingerprints[key] = fp
                logger.info(
                    f"已注册用户技能工具: {key} (skill={skill.name}, risk={risk}, "
                    f"approval={need_approval})"
                )
            except Exception as e:
                logger.warning(f"注册用户技能工具失败 {key}: {e}")

    # 脚本被删 / 技能被关：注册表里那份必须摘掉。留着的话模型仍然看得见、
    # 调起来报「脚本不存在」，用户唯一的出路是重启 —— 这正是要消掉的现象。
    stale = (_owned.get(user_id) or set()) - names
    for key in stale:
        try:
            registry.unregister_tool(key)
            _fingerprints.pop(key, None)
            logger.info(f"已摘掉失效的用户技能工具: {key}")
        except Exception:
            pass
    _owned[user_id] = names
    return names
