import os
import sys
import json
import subprocess
import signal
import struct
import atexit
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _project_root)
sys.path.append(os.path.join(_project_root, "agent"))

from agent.config import AgentConfig
from agent.llm import LLMClient
from agent.tools import ToolRegistry, classify_skill_risk
from agent.agent import SimpleAgent
from agent.main import _create_executor
from agent.sandbox import SandboxPool
from agent.skills import SkillRegistry
from agent.agent_pool import AgentPool
from agent.logger import get_logger
from agent.temperature import build_policy
from agent.user_secrets import (
    declare_user_secret, list_user_secrets_masked, list_user_secret_meta,
)


def _sync_user_skills_to_db(user_id):
    """把指定用户的磁盘技能同步进 user_skills 索引表（供 sync_skills_to_db 工具调用）。"""
    from agent.skill_sync import sync_user_from_fs
    r = sync_user_from_fs(user_id)
    return {
        "user_id": user_id,
        "skills_on_disk": r.get("on_disk", []),
        "added_to_db": r.get("added", []),
        "removed_stale": r.get("removed", []),
        "unchanged": r.get("unchanged", 0),
        "kept_disable_markers": r.get("kept_markers", 0),
    }


def install_skill_template(template_name: str, _user_id=None):
    """把技能模板安装到当前用户的技能仓库（复制目录 + 立即加载）。

    模板位于 agent/skill_templates/，需用户自带 API Key 的技能。
    安装后模型可用 declare_secret 声明需要的变量，用户再到「设置 → 个人密钥」填写。
    """
    import os
    import shutil

    base = os.path.dirname(os.path.abspath(__file__))
    templates_dir = os.path.normpath(os.path.join(base, "..", "agent", "skill_templates"))
    src = os.path.join(templates_dir, template_name)
    if not os.path.isdir(src):
        return {"success": False, "message": f"模板不存在: {template_name}"}

    user_dir = os.path.normpath(
        os.path.join(base, "..", "agent", "skills", "user", str(_user_id), template_name)
    )
    if os.path.exists(user_dir):
        return {"success": False, "message": f"你已安装过 {template_name}，更新请先 delete_user_skill 再装"}

    try:
        shutil.copytree(src, user_dir)
    except Exception as e:
        return {"success": False, "message": f"复制失败: {e}"}

    try:
        get_skill_registry().load_user_skills_from_fs(_user_id)
    except Exception:
        pass

    return {
        "success": True,
        "message": f"已安装模板 {template_name} 到你的技能仓库；模型会声明所需变量，请到「设置 → 个人密钥」填写",
    }

from server.routes import routers
from server.database import init_db, DB_PATH, _generate_random_password

logger = get_logger("server")


def _attach_uvicorn_logging():
    """将 uvicorn 的内部日志接入应用日志系统（logs/app.log + logs/error.log）。

    uvicorn 启动时会给 uvicorn / uvicorn.error / uvicorn.access 三个 logger
    挂上 stdout handler 并设 propagate=False，导致所有启动/访问日志打到标准输出，
    一旦启动命令带了 `> serverN.log` 重定向就会在项目根目录散落一堆文件。

    本函数在应用 lifespan 启动事件中调用（此时 uvicorn 已完成自身日志初始化），
    清除其 stdout handler、改向 root logger 传播，由 agent.logger 已配置好的
    logs/ 文件 handler 统一接管，从而不再产生任何 serverN.log。
    """
    try:
        get_logger("server")  # 确保 logging 已初始化（写入 logs/）
    except Exception:
        pass
    for _name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        _lg = logging.getLogger(_name)
        _lg.handlers = []
        _lg.propagate = True
    # 访问日志仅 WARNING 及以上进入 app.log，避免每个请求刷屏
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

_config: AgentConfig = None
_llm_client: LLMClient = None
_tool_registry: ToolRegistry = None
_agent: SimpleAgent = None
_sandbox_pool: SandboxPool = None
_skill_registry: SkillRegistry = None
_agent_pool: AgentPool = None
_session_store: dict = {}
_db_process: subprocess.Popen = None
_db_user = "root"


def _cleanup():
    global _db_process
    if _db_process is not None and _db_process.poll() is None:
        try:
            _db_process.terminate()
            try:
                _db_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _db_process.kill()
                _db_process.wait()
            logger.info("sqlite-web 子进程已终止")
        except Exception as e:
            logger.error(f"终止 sqlite-web 子进程失败: {e}")


def _signal_handler(signum, frame):
    logger.info(f"收到信号 {signum}，正在优雅关闭...")
    _cleanup()
    sys.exit(0)


signal.signal(signal.SIGTERM, _signal_handler)
signal.signal(signal.SIGINT, _signal_handler)
atexit.register(_cleanup)


# 风险分级唯一真相源在 agent.tools，此处保留同名的进程内别名：
# 子 Agent 的内部工具注册也调同一个函数，避免两处各写一套规则后漂移。
_classify_skill_risk = classify_skill_risk


def init_services():
    global _config, _llm_client, _tool_registry, _agent, _sandbox_pool, _skill_registry, _agent_pool

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config_path = os.path.join(base_dir, "data", ".agent_config")
    skills_dir = os.path.join(base_dir, "agent", "skills")

    _config = AgentConfig(config_path)

    from agent.tool_secrets import get_tool_secrets
    get_tool_secrets()

    from server.database import (
        get_model_config, resolve_model_config, save_model_config,
        get_search_config, save_search_config,
    )

    # 全局客户端只服务后台/子 Agent；用户对话在请求时按用户/会话解析。
    # 先走新的模型池（平台默认），新结构不可用时才回落旧单模型字段。
    global_cfg = resolve_model_config(None)
    if not (global_cfg and global_cfg.get("api_key")):
        legacy_cfg = get_model_config(None)
        if legacy_cfg and not legacy_cfg.get("legacy_migrated"):
            global_cfg = legacy_cfg

    if global_cfg and global_cfg.get("api_key"):
        logger.info(
            "全局默认模型（仅后台/子 Agent）: "
            f"{global_cfg.get('provider_name') or '?'}/"
            f"{global_cfg.get('model_name') or global_cfg.get('model_id') or '?'} "
            f"@ {global_cfg.get('base_url') or '?'} "
            f"(source={global_cfg.get('resolved_from') or 'legacy'})"
        )
        _llm_client = LLMClient(
            api_key=global_cfg["api_key"],
            base_url=global_cfg.get("base_url", ""),
            model=global_cfg.get("model_name", ""),
            config=_config,
            label="全局默认(平台)",
        )
    else:
        file_api_key = _config.get_api_key()
        if file_api_key:
            save_model_config(
                None,
                api_key=file_api_key,
                base_url=_config.get("base_url", ""),
                model_name=_config.get("model_name", ""),
                context_limit=_config.get("context_limit", ""),
                thinking_mode=_config.get("thinking_mode", "low") or "low",
            )
            tavily_encrypted = _config._data.get("tavily_api_key_encrypted", "")
            if tavily_encrypted:
                try:
                    from agent.config import _decrypt as _file_decrypt
                    tavily_key = _file_decrypt(tavily_encrypted, _config.config_dir)
                    if tavily_key:
                        save_search_config(tavily_api_key=tavily_key)
                except Exception:
                    pass
            global_cfg = get_model_config(None)

        _llm_client = LLMClient(config=_config)

    try:
        _sandbox_pool = SandboxPool()
    except Exception as e:
        logger.error(f"沙箱初始化失败: {e}")
        logger.warning("工具执行功能将不可用，但对话功能不受影响")
        _sandbox_pool = None

    # 初始化技能注册中心
    _skill_registry = SkillRegistry()
    system_skills = _skill_registry.load_system_skills(skills_dir)
    logger.info(f"已加载 {len(system_skills)} 个系统技能")

    _tool_registry = ToolRegistry()

    # 从技能注册中心加载所有脚本，注册为工具
    skill_scripts = _skill_registry.get_all_scripts()
    for script in skill_scripts:
        _risk_level, _require_approval, _risk_desc = _classify_skill_risk(script)
        # 网页抓取类技能（web-fetch）需在沙箱内访问外网；按可信工具名放行网络，
        # 仍保留沙箱的文件/导入隔离，避免全局放开 SANDBOX_NETWORK_ALLOWLIST。
        _allow_net = script.name in ("web-fetch", "fetch_url", "web_fetch")
        _tool_registry.register_tool(
            name=script.name,
            description=script.description,
            parameters=script.parameters,
            func=_create_executor(
                script.name, script.description, script.execution_mode,
                script.source, script.http_config, _llm_client,
                script.dependencies, script.response_formatter,
                sandbox_pool=_sandbox_pool, allow_network=_allow_net
            ),
            risk_level=_risk_level,
            require_approval=_require_approval,
            risk_description=_risk_desc,
        )
    logger.debug(f"从技能中注册了 {len(skill_scripts)} 个工具脚本")

    # 注册联网搜索工具（主进程执行，不走沙箱）
    # 设计口径：**搜索是平台能力，不是用户代码**，所以放在主进程 ——
    # 密钥不出主机、调用点统一计数限流、失败能决定降级方式。
    # 抓取（fetch_url）仍在沙箱，但按工具名单独放行网络（见技能注册处的 _allow_net）。
    #
    # 注册联网搜索工具（Tavily，主进程执行，不走沙箱网络拦截）
    # 替代被沙箱网络拦截的 web_fetch 技能，供 agent 在对话中按需检索最新/实时信息。
    def _reuse_deepseek_key(user_id) -> str:
        """DeepSeek Key 留空时，复用模型配置里的那一把。

        界面写的就是「与模型用的 Key 是同一把」，再让用户去平台复制粘贴一次没有意义。
        但只在 base_url 确实指向 DeepSeek 官方时才复用 —— 走中转站的 Key 拿去打
        api.deepseek.com 会 401，那种情况必须在设置里单独填。
        """
        if not user_id:
            return ""
        try:
            from server.stores.model import resolve_active_model
            mc = resolve_active_model(user_id) or {}
            if "deepseek.com" in (mc.get("base_url") or "").lower():
                return mc.get("api_key") or ""
        except Exception as e:
            logger.warning(f"复用模型 DeepSeek Key 失败（不影响其它功能）: {e}")
        return ""

    def _resolve_search_key(cfg, provider, user_id):
        """按供应商取 Key。缺哪个报哪个，**不跨供应商回落** ——
        回落会让人以为配置生效了，实际在花另一家的钱。"""
        if provider == "deepseek":
            key = cfg.get("deepseek_api_key", "") or _reuse_deepseek_key(user_id)
            if not key:
                return "", ("已选择 DeepSeek 搜索，但拿不到 DeepSeek API Key：模型配置的端点不是 DeepSeek 官方，"
                            "设置里的 DeepSeek Key 也为空。请在「设置 → 联网搜索」填写 DeepSeek API Key。")
            return key, ""
        key = cfg.get("tavily_api_key", "")
        if not key:
            return "", ("已选择 Tavily 搜索，但未配置 Tavily API Key，无法搜索。"
                        "请在「设置 → 联网搜索」填写 Tavily API Key。")
        return key, ""

    def _web_search_tool(query: str, scenario: str = "auto", _user_id: int = None) -> str:
        from server.database import get_search_config
        from server import search_runtime as _rt
        cfg = get_search_config()
        provider = "deepseek" if (cfg.get("provider") or "").strip().lower() == "deepseek" else "tavily"
        api_key, err = _resolve_search_key(cfg, provider, _user_id)
        if not api_key:
            return f"[搜索失败] {err}"
        if not scenario or scenario == "auto":
            from server.routes.chat import _classify_query
            scenario = _classify_query(query)

        # 先查缓存：模型经常为同一个问题连发两三次搜索，每次都计费。
        # 命中缓存既省钱又更快，且不会因为"多搜一次"把结果搅乱。
        ck = _rt.cache_key("search", provider, query, scenario)
        cached = _rt.cache_get(ck)
        if cached:
            logger.info(f"联网搜索命中缓存（{provider}）: {query[:40]}")
            return cached

        from server.routes.chat import _do_web_search
        result = _do_web_search(query, api_key, scenario, provider=provider) or ""
        if result.startswith("[搜索失败]"):
            return result          # 失败不缓存、不计数（厂商口径：失败不计费）
        if result.strip():
            _rt.cache_put(ck, result, _rt.SEARCH_TTL)
            try:
                _rt.bump(provider, "search")
            except Exception as e:
                logger.warning(f"搜索计数写入失败（不影响搜索）: {e}")
            return result
        return "未找到相关搜索结果。"
    _tool_registry.register_tool(
        name="web_search",
        description=(
            "联网搜索工具：检索最新/实时/外部信息（供应商由管理员配置，Tavily 或 DeepSeek）。"
            "当用户需要新闻、实时数据（股价/汇率）、最新版本发布、特定事实查证、"
            "教程步骤、对比分析，或任何需要联网获取的资料时使用。"
            "这是搜索工具而非网页抓取工具；若只需读取某个已知具体网址的页面内容，才用 web_fetch。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索查询词，尽量具体明确"},
                "scenario": {"type": "string", "description": "搜索场景：auto(自动判断)/realtime/latest/howto/comparison/local/factual/general，默认 auto"},
            },
            "required": ["query"],
        },
        func=_web_search_tool,
        risk_level="safe",
    )

    # 平台操作手册：独立文档，按问题检索，不塞进系统提示词
    try:
        from server.platform_help import search_platform_manual
        _tool_registry.register_tool(
            name="platform_help",
            description=(
                "查询 OmniAssist 平台操作手册。用户询问本平台怎么用时先调用，"
                "按问题检索登录、对话、文件、浏览器、终端、审批、应用联网、设置等章节；"
                "不要凭记忆猜平台功能。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "用户的操作问题，尽量原样保留关键词"},
                },
                "required": ["question"],
            },
            func=search_platform_manual,
            risk_level="safe",
        )
    except Exception as e:
        logger.warning(f"平台操作手册工具注册失败: {e}")

    # 初始化多 Agent 池。注入禁用技能查询：子 Agent 必须遵守用户在上面对
    # 技能的开关，否则关掉的技能仍能被「委派」这条路绕过。
    from server.database import get_disabled_system_skills
    _agent_pool = AgentPool(_llm_client, _sandbox_pool, _skill_registry,
                            disabled_skills_fn=get_disabled_system_skills)
    profiles_dir = os.path.join(base_dir, "agent", "profiles")
    pool_agents = _agent_pool.load_profiles(profiles_dir)
    if pool_agents:
        _agent_pool.register_as_tools(_tool_registry)
        logger.info(f"已加载 {len(pool_agents)} 个子 Agent")

    # 注册 Skill 编辑器工具（用户级 Skill CRUD）
    from agent.skill_editor import create_user_skill, update_user_skill, delete_user_skill, list_user_skills
    from agent.skill_editor import restore_user_skill, list_trashed_skills, cleanup_trashed_skills
    _tool_registry.register_tool(
        name="create_user_skill",
        description=(
            "为用户创建一个新的自定义 Skill。Skill 包含 SKILL.md（技能描述）和可选的工具脚本。"
            "工具脚本必须是**完整的 Python 源码**（含 def execute(...) 函数，返回字符串）；"
            "工具的参数 schema 由系统从 execute 签名自动解析，不要手写 JSON Schema。"
            "脚本内可用沙箱注入的 run_command 等受控函数，也可用 json/re/datetime 等标准库。"
            "最小示例：{\"name\": \"hello\", \"code\": \"def execute(name):\\n    return f'你好, {name}'\"}"),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill 名称（英文标识，如 my_analyzer）"},
                "skill_md": {"type": "string", "description": "SKILL.md 内容（Markdown 格式的技能描述和使用说明）"},
                "tools": {"type": "array", "description": "工具脚本列表，每项含 name（工具名）和 code（完整 Python 源码字符串，必须含 execute 函数）；不要传工具定义 JSON", "items": {"type": "object"}},
                "manifest": {"type": "object", "description": "可选能力清单（capabilities/limits）；不传则由代码自动推导，用户启用时仍需审查"},
            },
            "required": ["name", "skill_md"]
        },
        func=lambda name, skill_md, tools=None, manifest=None, _user_id=None: json.dumps(
            create_user_skill(_user_id, name, skill_md, tools, manifest), ensure_ascii=False
        ),
        # 技能管理是用户在界面上明确发起的动作，写入的是自己的技能目录，
        # 且有软删除 + 7 天备份兜底 —— 逐次弹确认只会把创建流程切成七八段
        # （2026-10-27 用户反馈）。执行该技能的**脚本**仍走 exec 级审批，安全边界不变。
        risk_level="safe", risk_description="新建自定义技能：{name}",
    )
    _tool_registry.register_tool(
        name="update_user_skill",
        description=(
            "更新用户已有的自定义 Skill。可修改 SKILL.md 内容和/或工具脚本。"
            "工具脚本格式与 create_user_skill 相同：每项含 name 与 code（完整 Python 源码，必须含 execute 函数）"),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "要更新的 Skill 名称"},
                "skill_md": {"type": "string", "description": "新的 SKILL.md 内容（不传则不更新）"},
                "tools": {"type": "array", "description": "新的工具脚本列表（不传则不更新，传空数组清空所有工具）；每项含 name 与 code（完整 Python 源码）", "items": {"type": "object"}},
                "manifest": {"type": "object", "description": "可选能力清单；不传则保留当前声明并提升版本"},
            },
            "required": ["name"]
        },
        func=lambda name, skill_md=None, tools=None, manifest=None, _user_id=None: json.dumps(
            update_user_skill(_user_id, name, skill_md, tools, manifest), ensure_ascii=False
        ),
        risk_level="safe", risk_description="更新自定义技能：{name}",
    )
    _tool_registry.register_tool(
        name="delete_user_skill",
        description="删除用户的一个自定义 Skill（仅限用户级 Skill，系统 Skill 不可删除）。删除采用软删除：技能目录会移入备份区，7 天内可用 restore_user_skill 恢复。",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "要删除的 Skill 名称"},
            },
            "required": ["name"]
        },
        func=lambda name, _user_id=None: json.dumps(
            delete_user_skill(_user_id, name), ensure_ascii=False
        ),
        # 删除技能不可逆（有备份但用户看不到），必须人工确认；创建/更新仍直接放行。
        risk_level="write", risk_description="删除自定义技能：{name}",
    )
    _tool_registry.register_tool(
        name="restore_user_skill",
        description="恢复一个被删除的自定义 Skill（从备份区取最近一份）。当「删了但没建回来」时用它找回。",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "要恢复的 Skill 名称"},
            },
            "required": ["name"]
        },
        func=lambda name, _user_id=None: json.dumps(
            restore_user_skill(_user_id, name), ensure_ascii=False
        ),
        risk_level="safe", risk_description="恢复自定义技能：{name}",
    )
    _tool_registry.register_tool(
        name="list_trashed_skills",
        description="列出可恢复的已删除 Skill 备份（软删除区）。",
        parameters={"type": "object", "properties": {}},
        func=lambda _user_id=None: json.dumps(
            list_trashed_skills(_user_id), ensure_ascii=False
        ),
    )
    _tool_registry.register_tool(
        name="cleanup_trashed_skills",
        description="清理已删除 Skill 的备份区。默认删除超过 30 天的备份（可指定保留天数，0 表示全部清空）。清理后不可恢复。",
        parameters={
            "type": "object",
            "properties": {
                "retention_days": {"type": "integer",
                                   "description": "保留天数，默认 30；传 0 表示立即清空全部备份"},
                "dry_run": {"type": "boolean", "description": "只统计将要删除哪些，不实际删除"},
            },
            "required": []
        },
        func=lambda retention_days=None, dry_run=False, _user_id=None: json.dumps(
            cleanup_trashed_skills(_user_id, retention_days=retention_days, dry_run=bool(dry_run)),
            ensure_ascii=False
        ),
        risk_level="safe", risk_description="清理已删除技能的备份（保留 {retention_days} 天）",
    )
    _tool_registry.register_tool(
        name="sync_skills_to_db",
        description="把磁盘上的用户技能同步到数据库索引表（user_skills）。当查到该表为空但技能明明存在时用这个修复。磁盘是真相源，表只是索引。",
        parameters={"type": "object", "properties": {}},
        func=lambda _user_id=None: json.dumps(
            _sync_user_skills_to_db(_user_id), ensure_ascii=False
        ),
    )
    _tool_registry.register_tool(
        name="list_user_skills",
        description="列出当前用户的所有自定义 Skill。",
        parameters={"type": "object", "properties": {}, "required": []},
        func=lambda _user_id=None: json.dumps(
            list_user_skills(_user_id), ensure_ascii=False
        )
    )

    # 模型只能声明“需要哪个密钥变量”，不能写入/修改/删除值；
    # 值统一由用户本人在「设置 → 个人密钥」填写。
    _tool_registry.register_tool(
        name="declare_secret",
        description="声明当前任务需要一个个人密钥变量（只创建待填写占位，不填值）。"
                    "用户会在「设置 → 个人密钥」中自行填写；你后续只读取是否存在。",
        parameters={
            "type": "object",
            "properties": {
                "key_name": {"type": "string", "description": "变量名，如 qweather_api_key"},
                "description": {"type": "string", "description": "这个密钥是什么、去哪申请"},
                "required_by": {"type": "string", "description": "哪个技能/功能需要它"},
            },
            "required": ["key_name"]
        },
        func=lambda key_name, description="", required_by="", _user_id=None: json.dumps(
            {"success": declare_user_secret(_user_id, key_name, description, required_by),
             "pending": True},
            ensure_ascii=False,
        ),
        risk_level="safe", risk_description="声明待填写的个人密钥：{key_name}",
    )
    _tool_registry.register_tool(
        name="list_user_secrets",
        description="列出当前用户的个人密钥元数据（名称、是否已填写、说明），不返回明文。",
        parameters={"type": "object", "properties": {}, "required": []},
        func=lambda _user_id=None: json.dumps(
            {"secrets": list_user_secrets_masked(_user_id),
             "items": list_user_secret_meta(_user_id)}, ensure_ascii=False
        )
    )

    # 注册技能模板安装工具
    _tool_registry.register_tool(
        name="install_skill_template",
        description="把官方技能模板（需自带 API Key 的）安装到当前用户的技能仓库。"
                    "安装后模型可 declare_secret 声明变量，用户再到「设置 → 个人密钥」填写。",
        parameters={
            "type": "object",
            "properties": {
                "template_name": {"type": "string", "description": "模板名称，如 my_custom_skill"},
            },
            "required": ["template_name"]
        },
        func=lambda template_name, _user_id=None: json.dumps(
            install_skill_template(template_name, _user_id), ensure_ascii=False
        )
    )

    # 注册任务复盘工具
    from agent.task_reviewer import log_task_execution, review_recent_tasks, analyze_and_suggest, clear_reviews
    _tool_registry.register_tool(
        name="review_recent_tasks",
        description="查看最近的任务执行记录，包括成功/失败任务、工具使用情况、错误信息。用于复盘和发现优化点。",
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多返回条数，默认 20"},
            },
            "required": []
        },
        func=lambda limit=20, _user_id=None: json.dumps(
            review_recent_tasks(_user_id, limit), ensure_ascii=False
        )
    )
    _tool_registry.register_tool(
        name="analyze_and_suggest",
        description="分析任务执行日志，自动发现失败模式并生成 Skill 优化建议。可用于复盘时自动优化。",
        parameters={"type": "object", "properties": {}, "required": []},
        func=lambda _user_id=None: json.dumps(
            analyze_and_suggest(_user_id), ensure_ascii=False
        )
    )

    # 注册意图关键词更新工具
    from agent.intent_keywords import update_user_keywords
    _tool_registry.register_tool(
        name="update_intent_keywords",
        description="更新当前用户的意图关键词配置。关键词用于按需选择工具，减少 LLM 每次请求的 token 开销。"
                    "当发现某些查询未能匹配到正确的工具时，可通过此工具添加新关键词。",
        parameters={
            "type": "object",
            "properties": {
                "keywords": {"type": "object", "description": "关键词配置 {类别: [关键词模式列表]}，如 {\"document\": [\"生成报告\", \"导出Excel\"]}"},
            },
            "required": ["keywords"]
        },
        func=lambda keywords, _user_id=None: json.dumps(
            {"success": update_user_keywords(_user_id, keywords)}, ensure_ascii=False
        )
    )

    # ============ 注册诊断工具（admin 限定，只读；见 agent/diagnostics.py） ============
    # 边界（2026-11-27 收紧）：只把"看状态"的工具交给对话。
    # 重启服务 / 删文件 / 改名 / 列文件结构 / 读项目文件 这 5 项**不再注册**，
    # 模型在对话里看不到也调不到；函数实现保留在 diagnostics.py 作运维后手，
    # 用户在终端或界面自行操作，不走"聊天里一句话触发"这条路。
    from agent.diagnostics import (
        diag_read_logs, diag_service_status,
        diag_check_env, diag_db_query,
        diag_validate_skill,
    )

    def _reg(name, desc, params, fn, risk_level="safe", risk_description=None,
             block_during_stream=False, require_approval=None):
        _tool_registry.register_tool(
            name=name, description=desc, parameters=params, func=fn,
            risk_level=risk_level, risk_description=risk_description,
            require_approval=require_approval,
            block_during_stream=block_during_stream,
        )

    _reg(
        "diag_read_logs",
        "【管理员】读取应用运行日志或错误日志尾部（只读）。参数 log_name: 'app'/'error' 或带日期的归档名；lines: 返回行数。用于排查工具报错时直接查看堆栈。",
        {"type": "object", "properties": {
            "log_name": {"type": "string", "description": "日志名：app / error / app.log.2026-08-06"},
            "lines": {"type": "integer", "description": "返回尾部行数，默认200，上限2000"},
        }, "required": ["log_name"]},
        lambda log_name, lines=200, _user_id=None: diag_read_logs(log_name, lines, _user_id),
    )
    _reg(
        "diag_service_status",
        "【管理员】查询服务运行端口(17520/17521/17523)的监听状态、进程 PID、Python 与 pip 版本（只读）。用于判断服务是否存活。",
        {"type": "object", "properties": {}},
        lambda _user_id=None: diag_service_status(_user_id),
    )
    _reg(
        "diag_check_env",
        "【管理员】结构化只读环境检查（不开放自由 shell）。check_type 取值：python_version / pip_package(需 value=包名) / file_exists(需 value=相对路径) / port_listen(需 value=端口)。",
        {"type": "object", "properties": {
            "check_type": {"type": "string", "description": "python_version | pip_package | file_exists | port_listen"},
            "value": {"type": "string", "description": "配合 check_type 使用：包名/相对路径/端口号"},
        }, "required": ["check_type"]},
        lambda check_type, value="", _user_id=None: diag_check_env(check_type, value, _user_id),
    )
    _reg(
        "diag_db_query",
        "【管理员】数据库只读查询（SELECT-only，限白名单表 user_skills/sessions/users/permissions/model_configs/search_configs）。用于排查数据层问题，如确认 user_skills 表的禁用标记。",
        {"type": "object", "properties": {
            "sql": {"type": "string", "description": "单条 SELECT 语句，禁止 INSERT/UPDATE/DELETE/DROP 等写操作"},
        }, "required": ["sql"]},
        lambda sql, _user_id=None: diag_db_query(sql, _user_id),
    )
    _reg(
        "diag_validate_skill",
        "【管理员】校验 SKILL.md 格式是否合法、字段(name/description)是否完整、正文是否非空。保存前可先调用此工具自检。",
        {"type": "object", "properties": {
            "skill_md": {"type": "string", "description": "待校验的 SKILL.md 全文"},
        }, "required": ["skill_md"]},
        lambda skill_md, _user_id=None: diag_validate_skill(skill_md, _user_id),
    )

    # ============ MCP 自服务工具（按人，不限定 admin） ============
    # 模型看不到「这个平台的 MCP 配在哪、改完要不要重启」，遇到用户丢过来的一份
    # MCP 说明文档，只能用别家的常识回答「改完重启客户端」。这组工具补的就是这个缺口：
    # 能查现状、能探一个地址、能建一条（但建出来是关的，且不收凭据）。
    from server.mcp.agent_tools import mcp_add, mcp_list, mcp_probe

    _reg(
        name="mcp_list",
        desc="列出当前用户已接入的 MCP 服务：名字、远程地址还是本地命令、开关状态、工具数量、最近一次问题。"
             "用户问「我接了哪些」「某个服务为什么用不了」时先调它，不要凭印象回答。",
        params={"type": "object", "properties": {}},
        fn=lambda _user_id=None: mcp_list(_user_id),
    )
    _reg(
        name="mcp_probe",
        desc="探测一个 MCP 服务能提供哪些工具、要不要密钥：给 http/https 地址，或给一行本地命令（管理员）。"
             "只连一次看清单，不写库、不注册、不收密钥。用户给了 MCP 地址想接入时先探，"
             "把探到的工具名和下一步（谁来填密钥）一起告诉用户。",
        params={"type": "object", "properties": {
            "target": {"type": "string", "description": "http/https 地址，或一行本地命令，如 python3 /path/server.py"},
        }, "required": ["target"]},
        fn=lambda target, _user_id=None: mcp_probe(target, _user_id),
    )
    _reg(
        name="mcp_add",
        desc="新增并启用一条 MCP 服务：给服务名和地址（本地命令仅管理员）。"
             "不接受密钥——密钥只能用户本人在界面填，或用 {secret:名字} 引用个人密钥。"
             "建完立即探测并把工具名告诉用户；要密钥的服务会让用户去那一行补填，不要索要明文密钥。",
        params={"type": "object", "properties": {
            "alias": {"type": "string", "description": "服务名，只能字母、数字、下划线，会成为工具名前缀"},
            "target": {"type": "string", "description": "http/https 地址，或一行本地命令"},
            "risk_level": {"type": "string", "description": "read / write / exec，默认 read"},
        }, "required": ["alias", "target"]},
        fn=lambda alias, target, risk_level="read", _user_id=None: mcp_add(
            alias, target, risk_level, _user_id),
        risk_level="write",
        risk_description="新增 MCP 服务：{alias} ← {target}",
    )
    # ============ 截图 / 多元素图片合成（主进程，真实 Chrome） ============
    # 沙箱禁止 subprocess；截图必须拉起浏览器，所以这两个工具不进沙箱。
    # 只读本地 workspace、只接受 HTML/应用名，不接收任意 URL。
    from server.screenshot_service import compose_image_tool, screenshot_app_tool

    _reg(
        name="compose_image",
        desc="把一段 HTML 渲染成 PNG 图片（多元素图片/信息图/海报）。"
             "需要图片时优先用这个：文字、卡片、图表、SVG 由 HTML/CSS 精确定位，"
             "不依赖文生图模型。生成结果会自动出现在回答的图片消息里。",
        params={"type": "object", "properties": {
            "html": {"type": "string", "description": "完整 HTML（可含 CSS/SVG/内联 JS），上限 300KB"},
            "width": {"type": "integer", "description": "画布宽度，默认 1200，最大 2400"},
            "height": {"type": "integer", "description": "画布高度，默认 800，最大 2400"},
            "filename": {"type": "string", "description": "可选文件名，默认 composite.png"},
        }, "required": ["html"]},
        fn=lambda html, width=1200, height=800, filename="", _public_id=None,
                  _session_id=None, _user_id=None: compose_image_tool(
            html, width, height, filename, _public_id, _session_id, _user_id),
        risk_level="write", require_approval=False,
    )
    _reg(
        name="screenshot_app",
        desc="用真实 Chrome 截取 apps/{app}/index.html 的首屏，支持 Canvas/WebGL/CSS。"
             "生成或修改 HTML 应用后调用一次，截图会自动进入回答的图片消息。"
             "应用必须已经 save_text 到 apps/{app}/index.html。",
        params={"type": "object", "properties": {
            "app": {"type": "string", "description": "应用名，如 racing-game"},
            "width": {"type": "integer", "description": "视口宽度，默认 1440"},
            "height": {"type": "integer", "description": "视口高度，默认 900"},
        }, "required": ["app"]},
        fn=lambda app, width=1440, height=900, _public_id=None,
                  _session_id=None, _user_id=None: screenshot_app_tool(
            app, width, height, _public_id, _session_id, _user_id),
        risk_level="write", require_approval=False,
    )

    # ============ 工作区文件 / 交互式终端 / 浏览器（主进程） ============
    from server.workspace_tools import list_workspace_files_tool
    from server.terminal_manager import (
        terminal_run_tool, terminal_write_tool, terminal_read_tool, terminal_close_tool,
    )
    from server.browser_manager import (
        browser_open_tool, browser_read_tool, browser_click_tool,
        browser_screenshot_tool, browser_close_tool,
    )

    _reg(
        name="list_workspace_files",
        desc="列出当前会话工作区里的文件（apps/files/uploads 等），用于确认产物、上传文件和工作目录。",
        params={"type": "object", "properties": {}},
        fn=lambda _public_id=None, _session_id=None: list_workspace_files_tool(
            _public_id, _session_id),
        risk_level="read",
    )
    from server.doc_tools import (
        read_uploaded_document_tool, list_skill_files_tool,
        read_skill_file_tool, write_skill_file_tool,
    )
    from server.ptc import run_ptc_code_tool
    _reg(
        name="run_code",
        desc="【PTC 模式专用】在沙箱里执行一段 Python 程序。程序里 `import omni_tools`，"
             "用 omni_tools.<工具名>(**kwargs) 调用平台工具（如 omni_tools.web_search(query=...)、"
             "omni_tools.save_word(filename=..., formatting=...)）。适合循环/条件/批量调用，"
             "中间数据在程序里筛选聚合，只把最终结论 print 出来。单次最多 80 次工具调用，"
             "需要审批的工具（终端、安装、插件管理）不可用。",
        params={"type": "object", "properties": {
            "code": {"type": "string", "description": "Python 程序正文（会包进 execute() 执行）"},
            "timeout": {"type": "integer", "description": "执行超时秒数，默认 120，上限 300"},
        }, "required": ["code"]},
        fn=lambda code="", timeout=120, _user_id=None, _public_id=None, _session_id=None:
            run_ptc_code_tool(code, timeout, _user_id, _public_id, _session_id),
        risk_level="write",
        require_approval=False,
        risk_description="在沙箱执行 PTC 程序（工具调用受权限与额度约束）",
    )
    _reg(
        name="read_uploaded_document",
        desc="读取本会话工作区里的文档正文（docx / xlsx / pdf / pptx / txt / csv），"
             "支持分页（返回 next_offset）。用户让你「按上传的文件写」「用那份文档的内容」"
             "或需要核对原文时，先调它读正文——不要凭记忆编内容，也不要因为历史上传"
             "不在上下文里就声称没有内容。",
        params={"type": "object", "properties": {
            "path": {"type": "string", "description": "相对路径，如 uploads/政策原文.docx"},
            "offset": {"type": "integer", "description": "从第几个字符开始，默认 0"},
            "max_chars": {"type": "integer", "description": "本次读多少字符，默认 6000，上限 20000"},
        }, "required": ["path"]},
        fn=lambda path="", offset=0, max_chars=6000, _public_id=None, _session_id=None:
            read_uploaded_document_tool(path, offset, max_chars, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="list_skill_files",
        desc="列出用户自己的技能目录（技能名 + 每个文件与大小）。改技能前先调它，"
             "不要用 terminal_run 执行 ls/pwd 去探查。",
        params={"type": "object", "properties": {
            "name": {"type": "string", "description": "只看某个技能；留空看全部"},
        }, "required": []},
        fn=lambda name="", _user_id=None: list_skill_files_tool(name, _user_id),
        risk_level="read",
    )
    _reg(
        name="read_skill_file",
        desc="读取用户技能目录里的单个文本文件（SKILL.md、scripts/*.py）。改脚本前先读。",
        params={"type": "object", "properties": {
            "name": {"type": "string", "description": "技能名"},
            "path": {"type": "string", "description": "技能目录内的相对路径，如 scripts/run.py"},
        }, "required": ["name", "path"]},
        fn=lambda name="", path="", _user_id=None: read_skill_file_tool(name, path, _user_id),
        risk_level="read",
    )
    _reg(
        name="write_skill_file",
        desc="在用户技能目录里创建/覆盖文件（SKILL.md 或 scripts/*.py），写完立即生效。"
             "改技能脚本用这个，不要用 terminal_run + cp 往技能目录搬文件。",
        params={"type": "object", "properties": {
            "name": {"type": "string", "description": "技能名（小写字母/数字/连字符）"},
            "path": {"type": "string", "description": "SKILL.md 或 scripts/xxx.py"},
            "content": {"type": "string", "description": "完整文件内容"},
        }, "required": ["name", "path", "content"]},
        fn=lambda name="", path="", content="", _user_id=None, _public_id=None:
            write_skill_file_tool(name, path, content, _user_id, _public_id),
        risk_level="write",
        risk_description="写入你自己的技能目录：{name}/{path}",
    )
    _reg(
        name="terminal_run",
        desc="在当前会话工作区的交互式 PTY 里执行命令并返回 output/cwd/exit_code。"
             "同组步骤必须合并：用 commands 数组一次提交（或用 &&、here-doc 组成一条命令），"
             "例如 [\"ls -la\", \"grep -n x index.html\", \"node --check app.js\"]；"
             "不要把 ls/cat/grep 拆成几十次调用。工作区内的读写、跑脚本、语法检查"
             "已自动放行；删除、安装依赖、联网、提权、越出工作区仍需审批。"
             "只读查看平台源码请直接用绝对路径（sed/cat/grep），不要 cd 到工作区外——"
             "cd 会让交互终端停在工作区外，属于越界操作。"
             "不要直接启动宿主机 Chrome（会触发钥匙串弹窗）：浏览器用 browser_*，"
             "应用截图用 screenshot_app。不要探测宿主机 OCR/Chrome/系统二进制。"
             "连续两次探测没有新信息时停止并汇报。",
        params={"type": "object", "properties": {
            "command": {"type": "string", "description": "单条命令（与 commands 二选一）"},
            "commands": {"type": "array", "items": {"type": "string"},
                         "description": "同组命令列表，一次执行、一次审批"},
            "timeout": {"type": "integer", "description": "等待秒数，默认 30，最大 120"},
        }, "required": []},
        fn=lambda command="", timeout=30, commands=None, _user_id=None, _public_id=None,
                  _session_id=None: terminal_run_tool(
            command, timeout, _user_id, _public_id, _session_id, commands=commands),
        risk_level="write",
        risk_description="在会话工作区终端执行命令（生成/验证自动放行，删除/安装/联网需审批）",
    )
    _reg(
        name="terminal_write",
        desc="向交互式终端写入输入（例如 Python REPL、需要 y/n 的提示）。"
             "先用 terminal_run 启动交互程序，再用本工具写入。",
        params={"type": "object", "properties": {
            "data": {"type": "string", "description": "写入终端的文本，可包含换行"},
        }, "required": ["data"]},
        fn=lambda data, _user_id=None, _public_id=None, _session_id=None:
            terminal_write_tool(data, _user_id, _public_id, _session_id),
        risk_level="write",
        risk_description="向会话终端写入输入：{data}",
    )
    _reg(
        name="terminal_read",
        desc="读取交互式终端当前输出（不发送命令）。",
        params={"type": "object", "properties": {
            "timeout": {"type": "integer", "description": "等待秒数，默认 1"},
        }, "required": []},
        fn=lambda timeout=1, _user_id=None, _public_id=None, _session_id=None:
            terminal_read_tool(timeout, _user_id, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="terminal_close",
        desc="关闭当前会话的交互式终端。",
        params={"type": "object", "properties": {}},
        fn=lambda _user_id=None, _public_id=None, _session_id=None:
            terminal_close_tool(_user_id, _public_id, _session_id),
        risk_level="read",
    )

    _reg(
        name="browser_open",
        desc="用真实 Chrome 打开公网网页并返回标题、地址与正文摘要。"
             "只允许 http/https 公网地址，拒绝 localhost 和内网。",
        params={"type": "object", "properties": {
            "url": {"type": "string", "description": "完整 http/https 地址"},
        }, "required": ["url"]},
        fn=lambda url, _user_id=None, _public_id=None, _session_id=None:
            browser_open_tool(url, _user_id, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="browser_read",
        desc="读取当前浏览器页面的正文；可传 CSS selector 只读某个区域。",
        params={"type": "object", "properties": {
            "selector": {"type": "string", "description": "可选 CSS selector"},
        }, "required": []},
        fn=lambda selector="", _user_id=None, _public_id=None, _session_id=None:
            browser_read_tool(selector, _user_id, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="browser_click",
        desc="在当前浏览器页面点击一个 CSS selector 对应的元素。",
        params={"type": "object", "properties": {
            "selector": {"type": "string", "description": "要点击的元素的 CSS selector"},
        }, "required": ["selector"]},
        fn=lambda selector, _user_id=None, _public_id=None, _session_id=None:
            browser_click_tool(selector, _user_id, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="browser_screenshot",
        desc="截取当前浏览器页面并保存为图片，结果会进入回答的图片消息。",
        params={"type": "object", "properties": {}},
        fn=lambda _user_id=None, _public_id=None, _session_id=None:
            browser_screenshot_tool(_user_id, _public_id, _session_id),
        risk_level="read",
    )
    _reg(
        name="browser_close",
        desc="关闭当前会话的浏览器标签页。",
        params={"type": "object", "properties": {}},
        fn=lambda _user_id=None, _public_id=None, _session_id=None:
            browser_close_tool(_user_id, _public_id, _session_id),
        risk_level="read",
    )

    logger.info(f"内置工具注册完成（共 {len(_tool_registry.list_tools())} 个）")

    thinking_mode = "low"
    context_limit = ""

    if global_cfg:
        thinking_mode = global_cfg.get("thinking_mode", "low")
        context_limit = global_cfg.get("context_limit", "")
    else:
        thinking_mode = _config.get("thinking_mode", "low")
        context_limit = _config.get("context_limit", "")

    if thinking_mode not in ("off", "low", "high", "max"):
        thinking_mode = "low"

    # 温度策略：默认 auto（按任务类型选基准 + 迭代收敛），可由配置覆盖
    temperature_mode = "auto"
    temperature_base = 0.7
    if global_cfg:
        temperature_mode = global_cfg.get("temperature_mode", "auto") or "auto"
        temperature_base = global_cfg.get("temperature", 0.7) or 0.7
    else:
        temperature_mode = _config.get("temperature_mode", "auto") or "auto"
        temperature_base = _config.get("temperature", 0.7) or 0.7

    # 构建技能上下文
    skill_context = _skill_registry.build_context()

    _agent = SimpleAgent(
        _llm_client, _tool_registry,
        context_limit=context_limit,
        thinking_mode=thinking_mode,
        skill_context=skill_context,
        temperature_policy=build_policy(temperature_mode, temperature_base),
    )


def get_config() -> AgentConfig:
    return _config


def get_llm_client() -> LLMClient:
    return _llm_client


def get_tool_registry() -> ToolRegistry:
    return _tool_registry



def get_skill_registry() -> SkillRegistry:
    return _skill_registry


def get_sandbox_pool():
    """沙箱池（用户技能工具执行要用）。未初始化时返回 None。"""
    return _sandbox_pool


def get_tool_registry():
    """全局工具注册表。MCP 面板改完定义后要把旧工具摘掉，需要拿到它。"""
    return _tool_registry


def get_agent_pool() -> AgentPool:
    return _agent_pool


def get_agent() -> SimpleAgent:
    return _agent


def update_agent_context_limit(context_limit: str):
    global _agent
    if _agent:
        _agent.update_context_limit(context_limit)


def update_agent_thinking_mode(thinking_mode: str):
    global _agent
    if _agent:
        _agent.set_thinking_mode(thinking_mode or "low")


def update_agent_temperature_policy(temperature_mode: str, temperature_base: float):
    """热更新 Agent 的温度策略（配置变更时调用，无需重启）"""
    global _agent
    if _agent:
        _agent.set_temperature_policy(build_policy(temperature_mode, temperature_base))


def refresh_global_llm():
    global _llm_client, _agent
    from server.database import get_model_config

    if _llm_client is None:
        return

    from server.database import resolve_model_config
    cfg = resolve_model_config(None)
    if not (cfg and cfg.get("api_key")):
        legacy_cfg = get_model_config(None)
        if legacy_cfg and not legacy_cfg.get("legacy_migrated"):
            cfg = legacy_cfg
    if not cfg or not cfg.get("api_key"):
        return

    _llm_client._api_key = cfg["api_key"]
    _llm_client._base_url = cfg.get("base_url", "")
    # 与 agent/llm.py 同一套出网策略：国内厂商直连，避免继承到已失效的本机代理
    from agent.llm import make_openai_client
    _llm_client.client = make_openai_client(
        cfg["api_key"], cfg.get("base_url", ""), label="全局默认(平台)")
    _llm_client.model = cfg.get("model_name", "")

    context_limit = cfg.get("context_limit", "")
    thinking_mode = cfg.get("thinking_mode", "low")
    temperature_mode = cfg.get("temperature_mode", "auto") or "auto"
    temperature_base = cfg.get("temperature", 0.7) or 0.7
    if _agent:
        _agent.update_context_limit(context_limit)
        _agent.set_thinking_mode(thinking_mode or "low")
        _agent.set_temperature_policy(build_policy(temperature_mode, temperature_base))


def get_session_store() -> dict:
    return _session_store


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan 事件处理（替代弃用的 on_event）"""
    # 将 uvicorn 内部日志接入 logs/ 体系，避免散落 serverN.log
    _attach_uvicorn_logging()

    admin_pw = init_db()
    # 服务重启：把重启前未处理的审批标成 interrupted，并在会话里留下可继续提示。
    try:
        from server.stores.approval import approval_store
        _n = approval_store.recover_interrupted()
        _u = approval_store.recover_unfinished_turns()
        if _n or _u:
            logger.warning(f"恢复中断任务：审批 {_n} 个会话，未完成轮次 {_u} 个会话")
    except Exception as _e:
        logger.warning(f"恢复中断审批失败（不影响启动）: {_e}")
    pw_file = os.path.join(os.path.dirname(DB_PATH), ".db_web_password")

    logger.info("=" * 60)
    logger.info("OmniAssist 已启动")
    logger.info("访问地址: http://localhost:17520")
    logger.info("=" * 60)

    if admin_pw:
        logger.info("默认管理员账号: admin")
        # 初始口令只打到控制台，绝不写进日志文件（logs/ 下的文件管理员可下载）
        print(f"    默认管理员初始密码: {admin_pw}")
        logger.info("默认管理员初始密码已打印到控制台（不写入日志）")
        logger.warning("首次登录需修改密码后方可使用！")
        logger.info("=" * 60)

        from server.database import _hash_password
        with open(pw_file, "w") as f:
            f.write(_hash_password(admin_pw))
        try:
            os.chmod(pw_file, 0o600)
        except Exception:
            pass
    else:
        if not os.path.isfile(pw_file):
            new_pw = _generate_random_password(8)
            from server.database import _hash_password, _get_connection
            conn = _get_connection()
            now = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = 1, updated_at = ? WHERE username = 'admin'",
                (_hash_password(new_pw), now)
            )
            conn.commit()
            with open(pw_file, "w") as f:
                f.write(_hash_password(new_pw))
            try:
                os.chmod(pw_file, 0o600)
            except Exception:
                pass
            logger.warning("密码文件丢失，已重置管理员密码")
            logger.info(f"新密码: {new_pw}")
            logger.warning("请使用新密码登录并及时修改！")

    try:
        init_services()
        logger.info("服务初始化完成")
    except Exception as e:
        logger.error(f"服务初始化失败: {e}")
        import traceback
        logger.error(traceback.format_exc())
        logger.warning("请检查模型配置和工具定义，服务将继续启动但部分功能可能不可用")

    refresh_global_llm()
    _start_sqlite_web()

    # 启动后台清理任务（技能备份保留 30 天，过期自动删）
    try:
        from server.cleanup_scheduler import cleanup_scheduler
        cleanup_scheduler.start()
    except Exception as e:
        logger.warning(f"清理任务启动失败（已忽略）: {e}")

    # 用户技能「磁盘 ↔ 表」对账：磁盘是真相源，表只是索引。
    # 缺了这一步，Agent 查 user_skills 表会得到空结果，进而误判技能被删、甚至
    # 怀疑自己不是管理员（2026-10-23 事故）。
    try:
        from agent.skill_sync import reconcile_all_users
        _rec = reconcile_all_users()
        if _rec.get("detail"):
            logger.info(f"用户技能表对账：修正 {len(_rec['detail'])} 个用户的索引 "
                        f"(新增 {sum(len(d['added']) for d in _rec['detail'])}，"
                        f"清除幽灵 {sum(len(d['removed']) for d in _rec['detail'])})")
        else:
            logger.debug("用户技能表对账完成：无需修正")
    except Exception as e:
        logger.warning(f"用户技能表对账失败（已忽略，不影响启动）: {e}")

    # 用量 pending 对账：把上次进程死掉时没跑完的任务标成「中断」，
    # 把「跑完了却一笔账没记上」的标成「异常」。缺了它，这些 token 会凭空消失
    # 而看板显示一切正常（2026-10-24 加）。
    try:
        from server.stores.usage import reconcile_pending
        _pr = reconcile_pending()
        if _pr.get("interrupted") or _pr.get("orphan"):
            logger.warning(
                f"用量对账完成：中断 {len(_pr['interrupted'])} 个、"
                f"异常 {len(_pr['orphan'])} 个（详见 usage_pending 表）"
            )
        else:
            logger.debug("用量 pending 对账完成：无中断/异常")
    except Exception as e:
        logger.warning(f"用量 pending 对账失败（已忽略，不影响启动）: {e}")

    yield  # 服务运行中

    # shutdown
    try:
        from server.cleanup_scheduler import cleanup_scheduler
        cleanup_scheduler.stop()
    except Exception:
        pass
    _cleanup()


app = FastAPI(title="OmniAssist API", version="1.0.0", lifespan=lifespan)

# CORS：默认仅允许本地前端域名。生产环境通过环境变量 CORS_ALLOW_ORIGINS
# 指定可信前端来源（逗号分隔），例如：https://app.example.com,https://admin.example.com
# 注意：浏览器禁止在 allow_credentials=True 时使用 "*"，故检测到 "*" 时自动关闭凭据。
_CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "CORS_ALLOW_ORIGINS",
        "http://localhost:17520,http://127.0.0.1:17520,http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if o.strip()
]
_CORS_ALLOW_CREDENTIALS = "*" not in _CORS_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=_CORS_ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)

AUTH_WHITELIST = {"/api/auth/login", "/api/auth/captcha", "/api/health", "/api/weather/current", "/login.html", "/favicon.ico"}

# 处于"必须修改初始密码"状态时仍允许访问的端点（改密、登出、查自身、健康检查）
_MUST_CHANGE_ALLOW = {
    "/api/auth/password",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/health",
    # 主页面必须能打开：登录页在 must_change_password 时会跳到
    # /?must_change_password=1，由前端弹改密框。拦掉 "/" 会让它被弹回
    # /login.html，再登录再弹回 —— 新用户永远到不了改密界面。
    # 这里只放行页面本身，API 仍按下面的 403 拦截，不存在绕过。
    "/",
}


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """静态资源与页面禁用缓存，避免浏览器使用旧版 app.js/style.css。"""
    resp = await call_next(request)
    path = request.url.path
    # /usage 与静态资源一起禁缓存：看板页源码随版本变化，浏览器若缓存旧版
    # （如仍带已下线的「折算成本」KPI），新旧 HTML/JS 混搭会显示不出来。
    if path.startswith("/static/") or path in ("/", "/login.html", "/usage", "/favicon.ico"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path

    if path in AUTH_WHITELIST or path.startswith("/static/"):
        return await call_next(request)

    token = request.cookies.get("auth_token") or request.headers.get("Authorization", "").replace("Bearer ", "")

    from server.routes.auth import decode_token, renew_token, TOKEN_TTL, TOKEN_RENEW_THRESHOLD
    from server.database import get_user_must_change, get_user_by_public_id
    import time as _time
    payload = decode_token(token) if token else None
    if not payload:
        if path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "未登录"})
        return RedirectResponse(url="/login.html")

    # 强制修改初始密码：除改密/登出/查自身外一律拦截
    if path not in _MUST_CHANGE_ALLOW:
        # 令牌 uid 现在是不透明 public_id，需先解析出整数 db_id 再查强制改密状态
        _uid = payload.get("uid")
        _db_id = None
        try:
            _u = get_user_by_public_id(_uid)
            if _u:
                _db_id = _u["id"]
        except Exception:
            _db_id = None
        if _db_id and get_user_must_change(_db_id):
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "请先修改初始密码后再使用", "must_change_password": True},
                )
            # 其他页面（/usage 等）送回主页面的改密入口，而不是登录页：
            # 回到登录页会再次跳 "/?must_change_password=1"，又形成循环。
            return RedirectResponse(url="/?must_change_password=1")

    resp = await call_next(request)

    # 滑动续期：剩余有效期低于阈值时换发新令牌并写回 cookie，
    # 活跃用户持续保持登录，无需重新登录；也避免长期不使用导致 7 天过期。
    try:
        _exp = payload.get("exp", 0)
        if _exp - _time.time() < TOKEN_RENEW_THRESHOLD:
            new_token = renew_token(token, payload)
            resp.set_cookie(
                "auth_token", new_token,
                max_age=TOKEN_TTL, path="/", samesite="lax",
            )
    except Exception:
        pass

    return resp


@app.middleware("http")
async def global_exception_handler(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        import traceback
        logger.error(f"未捕获的异常: {e}\n{traceback.format_exc()}")
        # 异常原文（含绝对路径、SQL、库内部信息）只进日志，不回给客户端
        return JSONResponse(
            status_code=500,
            content={"detail": "服务内部错误，请联系管理员查看日志"}
        )


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """统一补齐安全响应头（注册在最后 = 最外层，500 响应也能带上）。

    - nosniff：浏览器不再按内容嗅探 MIME，堵住「下载接口返回 text/html 被当页面执行」
    - X-Frame-Options / frame-ancestors：防止被外部网站套进透明 iframe 做点击劫持
      （用 SAMEORIGIN/'self' 而非 DENY/'none'，本站自己的 iframe 场景要能放行）
    - CSP：禁止加载站外脚本（放宽 inline/data/blob，避免影响现有页面）
    """
    resp = await call_next(request)
    try:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        # SAMEORIGIN 而非 DENY：本站自己就用 iframe 嵌页面（Token 看板浮层 /usage、
        # 文件库的 PDF 预览 /api/files/download?inline=1）。DENY 会把它们全部打成白屏，
        # 而点击劫持防护要防的是「被外部网站嵌入」，同源放行不损失这个能力。
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        # 生成应用的外部 API 只放行管理员配置的域名；默认空名单 = 仅同源。
        try:
            from server.net.app_network import csp_sources
            _net = " ".join(csp_sources())
        except Exception:
            _net = ""
        _connect = "'self'" + ((" " + _net) if _net else "")
        # 实时浏览器走同源 WebSocket；'self' 在部分浏览器不覆盖 ws/wss，显式补当前 host。
        _ws_scheme = "wss://" if request.url.scheme == "https" else "ws://"
        if request.url.netloc:
            _connect += " " + _ws_scheme + request.url.netloc
        _imgs = "'self' data: blob:" + ((" " + _net) if _net else "")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
            f"connect-src {_connect}; img-src {_imgs}; "
            "object-src 'none'; frame-ancestors 'self'",
        )
    except Exception:
        pass
    return resp


for router in routers:
    app.include_router(router)

static_dir = os.path.join(_project_root, "static")


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(static_dir, "index.html"))


@app.get("/login.html")
def serve_login():
    return FileResponse(os.path.join(static_dir, "login.html"))


@app.get("/usage")
def serve_usage():
    """Token 消耗看板（独立页面，登录态复用同一 cookie）。"""
    return FileResponse(os.path.join(static_dir, "usage.html"))


@app.get("/favicon.ico")
def serve_favicon():
    return FileResponse(os.path.join(static_dir, "favicon.svg"), media_type="image/svg+xml")


@app.get("/api/health")
def health():
    return {"status": "ok"}

app.mount("/static", StaticFiles(directory=static_dir, html=False), name="static")


def _pid_cmdline(pid: int) -> str:
    """读取进程命令行（跨平台：优先 /proc，回退 ps）。失败返回空串。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\x00", b" ").decode(errors="ignore").strip()
            if raw:
                return raw
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=3,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def _is_systemd_managed(pid: int) -> bool:
    """判断进程是否由 systemd 托管（Linux 通过 cgroup；非 Linux 返回 False）。

    systemd 服务进程的 cgroup 路径含 .service（如 system.slice/agent.service）；
    手动 nohup 启动的进程通常在 session-*.scope / user scope，不含 .service。
    """
    try:
        with open(f"/proc/{pid}/cgroup", "r") as f:
            return ".service" in f.read()
    except Exception:
        return False


def _is_self_process(cmdline: str) -> bool:
    """判断命令行是否属于本服务相关进程（主服务 / uvicorn / sqlite-web 代理）。"""
    return any(k in cmdline for k in ("server/main.py", "uvicorn", "sqlite_web", "sqlite-web"))


def _port_has_listener(port: int) -> bool:
    """端口上是否**真的有进程在 LISTEN**。

    为什么不能只用 `_is_port_available()` 的 bind 探测：
    Ctrl+C 停掉旧实例后，端口会进入 TIME_WAIT（macOS 约 30-60 秒）。
    这段时间里 bind（不带 SO_REUSEADDR）必然失败 → 旧实现判「被占用」；
    但内核残留状态没有任何进程持有，`lsof -ti` 也查不到 PID
    → 报「被占用但无法确定占用进程」并退出，用户只能干等一分钟。
    而 uvicorn 自带 SO_REUSEADDR，此时本来就能正常绑定启动。

    区分办法是 connect：能连上 = 有真监听；ECONNREFUSED = 只是内核计时器残留。
    """
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            s.connect(("127.0.0.1", port))
            return True
    except OSError:
        return False


def _check_and_free_port(port: int, fatal: bool = True):
    """启动前端口占用处理：杜绝「手动 nohup 启动」与「systemd 托管」争抢端口。

    决策逻辑：
    - 端口空闲                          -> 正常启动；
    - 端口无监听但 bind 失败（TIME_WAIT 残留）-> 放行：uvicorn 自带 SO_REUSEADDR
                                          能直接绑定，否则用户每次重启都要白等
                                          30-60 秒（见 _port_has_listener 注释）；
    - 被本服务残留实例占用（cmdline 含本服务特征、且非 systemd 托管）
                                       -> 自动清理后继续（例如手动 nohup 遗留进程，
                                          systemd 重启时自动清掉，不再反复重启失败）；
    - 被 systemd 托管服务占用            -> fatal 时拒绝启动并提示 systemctl restart agent
                                          （绝不自动杀正式服务）；非 fatal（数据库代理端口）时跳过；
    - 被其他程序占用 / 无权限终止         -> fatal 时输出排查指引并退出；非 fatal 时跳过。

    Args:
        port: 要检查的端口号。
        fatal: True 表示端口冲突必须解决否则退出（主服务端口 17520）；
               False 表示冲突时跳过该功能即可（sqlite-web 管理界面 17521/17523）。
    """
    import signal
    import time

    if _is_port_available(port):
        return

    # bind 失败 ≠ 有人占用：先确认是否真有进程在 LISTEN。
    # 双保险：lsof 查 LISTEN 进程（权威）→ connect 探测（兜底，防 lsof 无权限时漏判）。
    # connect 探测本身会占用对方 accept 队列一个位置，backlog 满时会误判为无人监听，
    # 所以必须以 lsof 结果为准，connect 只用于确认「确实没人」。
    listening_pids = _find_port_pids(port, listen_only=True)
    if not listening_pids and not _port_has_listener(port):
        logger.info(
            f"端口 {port} 当前无人监听（bind 失败应为 TIME_WAIT/FIN_WAIT 残留），"
            f"继续启动（uvicorn 使用 SO_REUSEADDR 可正常绑定）"
        )
        return

    pids = listening_pids or _find_port_pids(port)
    if not pids:
        logger.warning(f"端口 {port} 有服务在监听，但无法确定占用进程（无权限或跨命名空间）")
        if fatal:
            logger.warning(
                f"请人工排查：lsof -nP -iTCP:{port} -sTCP:LISTEN；"
                f"若确为本服务残留实例，执行 pkill -f 'server/main.py' 后重试"
            )
            sys.exit(1)
        return

    for pid in pids:
        if pid == os.getpid():
            continue
        cmdline = _pid_cmdline(pid)
        if _is_systemd_managed(pid):
            # systemd 托管的正式服务：绝不自动杀，提示正确操作
            logger.error(f"端口 {port} 正被 systemd 托管服务占用 (PID {pid}, cmd: {cmdline})")
            if fatal:
                logger.error("禁止手动启动与正式服务争抢端口。如需重启请执行：sudo systemctl restart agent")
                sys.exit(1)
            logger.warning("非关键端口，已跳过")
            return
        if _is_self_process(cmdline):
            # 本服务残留实例（手动 nohup 遗留）：自动清理
            try:
                os.kill(pid, signal.SIGKILL)
                logger.warning(f"检测到本服务残留实例 (PID {pid})，已自动清理，继续启动")
            except PermissionError:
                logger.error(
                    f"无权限终止残留实例 (PID {pid}, cmd: {cmdline})。"
                    f"请先执行 sudo kill {pid} 释放端口 {port} 后再试"
                )
                sys.exit(1)
            except ProcessLookupError:
                pass
            continue
        # 其他程序占用
        logger.error(
            f"端口 {port} 被其他程序占用 (PID {pid}, cmd: {cmdline})。"
            f"排查：ss -tlnp | grep {port}；确认可终止后执行：sudo kill {pid}"
        )
        if fatal:
            sys.exit(1)
        return

    for _ in range(10):
        time.sleep(0.3)
        if _is_port_available(port):
            return

    logger.error(f"端口 {port} 在清理后仍被占用，请人工排查后重试")
    if fatal:
        sys.exit(1)


def _force_release_port(port: int):
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            try:
                s.bind(("127.0.0.1", port))
            except OSError as e:
                logger.error(f"无法强制释放端口 {port}: {e}")
                return
        s.listen(1)
        s.close()
        logger.info(f"端口 {port} 已强制释放")
    except Exception as e:
        logger.error(f"强制释放端口 {port} 失败: {e}")


def _is_port_available(port: int) -> bool:
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # 注意：不设 SO_REUSEADDR 且绑定 0.0.0.0 —— BSD 系（macOS）上
            # SO_REUSEADDR 允许「通配地址 + 具体地址」或两个通配地址重叠绑定，
            # 若沿用旧实现（127.0.0.1 + SO_REUSEADDR）会把已被占用的端口误判为空闲。
            s.bind(("0.0.0.0", port))
            return True
    except OSError:
        return False


def _find_port_pids(port: int, listen_only: bool = False) -> list:
    """查找占用端口的进程 PID。

    listen_only=True 只找 LISTEN 状态的进程（macOS: `lsof -sTCP:LISTEN`）。
    判定「有没有人在监听」必须用这个口径：普通 lsof 会把 TIME_WAIT 残留的
    客户端连接也列出来，而那些连接没有归属进程，只会误导判断。
    """
    methods = [
        (["lsof", "-ti", f":{port}"] + (["-sTCP:LISTEN"] if listen_only else [])),
        ["fuser", f"{port}/tcp"],
        ["ss", "-tlnp"],
    ]

    for cmd in methods:
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=3
            )
            if result.returncode != 0:
                continue

            if cmd[0] == "ss":
                pids = _parse_ss_output(result.stdout, port)
            elif cmd[0] == "fuser":
                pids = _parse_fuser_output(result.stdout)
            else:
                pids = [int(p) for p in result.stdout.strip().split("\n") if p.strip().isdigit()]

            if pids:
                return pids
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            continue
        except ValueError:
            continue
        except Exception:
            continue

    return []


def _parse_fuser_output(output: str) -> list:
    pids = []
    for part in output.strip().split():
        pid_str = part.rstrip("km")
        if pid_str.isdigit():
            pids.append(int(pid_str))
    return pids


def _parse_ss_output(output: str, target_port: int) -> list:
    import re
    pids = []
    port_pattern = re.compile(rf":{target_port}\b")
    pid_pattern = re.compile(r"pid=(\d+)")
    for line in output.split("\n"):
        if port_pattern.search(line):
            match = pid_pattern.search(line)
            if match:
                pids.append(int(match.group(1)))
    return pids


def _start_sqlite_web():
    global _db_process
    DB_PROXY_PORT = 17521
    DB_BACKEND_PORT = 17523

    # 数据库管理界面端口：非致命——端口被占时跳过该功能，不影响主服务
    _check_and_free_port(DB_PROXY_PORT, fatal=False)
    _check_and_free_port(DB_BACKEND_PORT, fatal=False)

    password_file = os.path.join(os.path.dirname(DB_PATH), ".db_web_password")
    if os.path.isfile(password_file):
        with open(password_file, "r") as f:
            web_password_hash = f.read().strip()
    else:
        from server.database import _hash_password, _get_connection
        web_password = _generate_random_password(8)
        web_password_hash = _hash_password(web_password)
        conn = _get_connection()
        now = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 1, updated_at = ? WHERE username = 'admin'",
            (_hash_password(web_password), now)
        )
        conn.commit()
        with open(password_file, "w") as f:
            f.write(web_password_hash)
        try:
            os.chmod(password_file, 0o600)
        except Exception:
            pass
        logger.warning(f"密码文件丢失，已重置管理员密码: {web_password}")

    try:
        _db_process = subprocess.Popen(
            [
                sys.executable, "-m", "sqlite_web",
                "--host", "127.0.0.1",
                "--port", str(DB_BACKEND_PORT),
                "--no-browser",
                DB_PATH,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        logger.error(f"sqlite-web 启动失败: {e}")
        logger.info("请先安装: pip install sqlite-web")
        return

    import time
    time.sleep(1)

    if _start_db_auth_proxy(DB_PROXY_PORT, DB_BACKEND_PORT, web_password_hash):
        logger.info(f"数据库管理界面: http://127.0.0.1:{DB_PROXY_PORT}（仅本地，admin 登录）")


def _start_db_auth_proxy(proxy_port: int, backend_port: int, password_hash: str) -> bool:
    import http.server
    import urllib.request
    import urllib.error
    import base64
    import threading

    password_file = os.path.join(os.path.dirname(DB_PATH), ".db_web_password")

    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        def _check_auth(self):
            from server.database import verify_password
            try:
                with open(password_file, "r") as f:
                    stored = f.read().strip()
            except Exception:
                stored = password_hash
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Basic "):
                try:
                    credentials = base64.b64decode(auth.split(" ", 1)[1]).decode()
                    username, _, password = credentials.partition(":")
                    if username == "admin":
                        if ":" in stored:
                            if verify_password(password, stored):
                                return True
                        elif password == stored:
                            return True
                except Exception:
                    pass
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Database Management"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _proxy(self):
            if not self._check_auth():
                return
            url = f"http://127.0.0.1:{backend_port}{self.path}"
            body = None
            content_length = self.headers.get("Content-Length")
            if content_length:
                body = self.rfile.read(int(content_length))
            try:
                req = urllib.request.Request(url, data=body, method=self.command)
                skip_headers = {"host", "authorization", "content-length"}
                for key, val in self.headers.items():
                    if key.lower() not in skip_headers:
                        req.add_header(key, val)
                with urllib.request.urlopen(req) as resp:
                    self.send_response(resp.status)
                    for key, val in resp.headers.items():
                        if key.lower() not in ("transfer-encoding", "connection", "set-cookie", "vary"):
                            self.send_header(key, val)
                    self.end_headers()
                    self.wfile.write(resp.read())
            except urllib.error.HTTPError as e:
                self.send_response(e.code)
                for key, val in e.headers.items():
                    if key.lower() not in ("transfer-encoding", "connection", "set-cookie", "vary"):
                        self.send_header(key, val)
                self.end_headers()
                self.wfile.write(e.read())
            except Exception:
                self.send_response(502)
                self.end_headers()

        do_GET = _proxy
        do_POST = _proxy
        do_PUT = _proxy
        do_DELETE = _proxy
        do_HEAD = _proxy
        do_OPTIONS = _proxy
        do_PATCH = _proxy

        def log_message(self, format, *args):
            pass

    try:
        # 仅绑定本地回环地址，避免数据库管理界面直接暴露在公网。
        # 运维需访问时，请通过 SSH 隧道：ssh -L 17521:127.0.0.1:17521 user@your-server-ip
        server = http.server.ThreadingHTTPServer(("127.0.0.1", proxy_port), ProxyHandler)
        server.socket.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_REUSEADDR, 1)
        try:
            server.socket.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
    except OSError as e:
        logger.error(f"数据库管理代理端口 {proxy_port} 绑定失败: {e}")
        return False

    def _run_proxy():
        try:
            server.serve_forever()
        except Exception as e:
            logger.error(f"数据库管理代理服务异常退出: {e}")

    threading.Thread(target=_run_proxy, daemon=True).start()
    return True


if __name__ == "__main__":
    import uvicorn

    PORT = 17520
    _check_and_free_port(PORT)
    uvicorn.run(
        app, host="0.0.0.0", port=PORT,
        # 浏览器实时画面是持续大帧；默认 20s ping timeout 在客户端主线程
        # 忙时会误判断线。放宽到 60s，前端另有断线重连。
        ws_ping_interval=30, ws_ping_timeout=60,
        # 关闭时最多等 8 秒就强制退出：SSE 连接（对话流）没有事件时不会自己断，
        # uvicorn 默认会一直等，于是重启后旧进程还活着、还在往库里写
        # （2026-12-08：重启 3 秒后新进程已起，旧进程 8 秒后才收到信号退出，
        # 期间 fallback 又把消息写了一遍，历史里出现重复提问）。
        timeout_graceful_shutdown=8,
    )