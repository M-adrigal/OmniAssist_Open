"""
多 Agent 池 — 管理子 Agent 的创建、调度和生命周期

支持功能：
- 从 YAML 配置文件加载 Agent 定义
- 子 Agent 懒加载（按需创建，复用实例）
- 同步委派和并行委派
- 自动注册为工具（Agent-as-Tool 模式）
- 子 Agent 上下文隔离（各分配独立技能子集）

用法：
    pool = AgentPool(llm_client, sandbox, skill_registry)
    pool.load_profiles("agent/profiles")
    pool.register_as_tools(tool_registry)  # 注册到主 Agent 的工具列表
"""

import json
import os
import yaml
import concurrent.futures
import threading
import uuid

from agent.agent import SimpleAgent
from agent.tools import ToolRegistry, classify_skill_risk
from agent.temperature import StaticPolicy
from agent.logger import get_logger

logger = get_logger("pool")


class AgentPool:
    """多 Agent 池，管理子 Agent 的创建、调度和生命周期"""

    def __init__(self, llm_client, sandbox_pool, skill_registry,
                 disabled_skills_fn=None):
        """初始化 AgentPool

        Args:
            llm_client: LLMClient 实例（子 Agent 共享同一个 LLM 客户端）
            sandbox_pool: SandboxPool 实例（每用户独立沙箱）
            skill_registry: SkillRegistry 实例
            disabled_skills_fn: 由调用方注入的「查某用户禁用技能名」回调。
                agent 层不直接 import server.database（循环依赖 + 分层），
                但子 Agent 必须遵守主对话的禁用开关，所以由 server 侧把这个
                查询能力传进来。不传则退化为「不禁用任何技能」。
        """
        self.llm = llm_client
        self.sandbox_pool = sandbox_pool
        self.skill_registry = skill_registry
        self._disabled_skills_fn = disabled_skills_fn
        self._profiles: dict[str, dict] = {}       # name → profile dict
        self._agents: dict[str, SimpleAgent] = {}   # name → SimpleAgent 实例
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self._lock = threading.Lock()                # 保护 _profiles 和 _agents 的并发操作

    # ---- 注册 ----

    def load_profiles(self, profiles_dir: str) -> list:
        """从目录加载所有 Agent 配置文件

        Args:
            profiles_dir: 配置文件目录路径

        Returns:
            list: 成功加载的 Agent 名称列表
        """
        loaded = []
        if not os.path.isdir(profiles_dir):
            logger.warning(f"配置文件目录不存在: {profiles_dir}")
            return loaded

        for fname in sorted(os.listdir(profiles_dir)):
            if not fname.endswith(('.yaml', '.yml')):
                continue
            filepath = os.path.join(profiles_dir, fname)
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    profile = yaml.safe_load(f)
                if not profile or 'name' not in profile:
                    logger.warning(f"跳过无效配置: {fname}")
                    continue
                self._profiles[profile['name']] = profile
                loaded.append(profile['name'])
            except Exception as e:
                logger.error(f"加载配置失败 {fname}: {e}")

        return loaded

    def register(self, profile: dict):
        """注册一个 Agent 配置（可从数据库或动态创建后调用）

        Args:
            profile: Agent 配置字典，格式与 YAML 文件一致
        """
        with self._lock:
            self._profiles[profile['name']] = profile

    def list_agents(self) -> list:
        """列出所有已注册的 Agent 名称"""
        return sorted(self._profiles.keys())

    # ---- Agent 创建（懒加载） ----

    def _get_or_create(self, name: str) -> SimpleAgent:
        """懒加载获取子 Agent 实例

        首次调用时创建 SimpleAgent 实例，之后复用。
        每个子 Agent 拥有独立的 ToolRegistry 和 SkillContext，
        只包含其配置文件中 assigned_skills 指定的技能。

        Args:
            name: Agent 名称

        Returns:
            SimpleAgent: 子 Agent 实例
        """
        if name in self._agents:
            return self._agents[name]

        with self._lock:
            # 双重检查，避免重复创建
            if name in self._agents:
                return self._agents[name]

            profile = self._profiles[name]

            # 创建独立的 ToolRegistry，只注册该 Agent 分配到的技能
            tool_registry = ToolRegistry()
            assigned_skills = profile.get('assigned_skills', [])
            for skill_name in assigned_skills:
                skill = self.skill_registry.get_system_skill(skill_name)
                if skill:
                    for script in skill.scripts:
                        # 与主进程用同一个风险分级：子 Agent 内部工具若被判为
                        # 需审批（例如误配了用户自建技能），run() 会拒绝执行，
                        # 不再静默放行。
                        risk, approval, risk_desc = classify_skill_risk(script)
                        tool_registry.register_tool(
                            name=script.name,
                            description=script.description,
                            parameters=script.parameters,
                            func=self._make_tool_func(script),
                            risk_level=risk,
                            require_approval=approval,
                            risk_description=risk_desc,
                        )

            # 构建技能上下文（只注入分配的技能）
            skill_context = self._build_skill_context(assigned_skills)

            agent = SimpleAgent(
                llm_client=self.llm,
                tool_registry=tool_registry,
                thinking_mode="low",       # 子 Agent 轻量思考、不展示
                skill_context=skill_context,
                silent=True,               # 子 Agent 静默模式，不打印终端输出
                temperature_policy=StaticPolicy(0.0)  # 子 Agent 确定性输出，避免子任务发散
            )
            # 覆盖系统提示词为 Agent 专属提示词
            agent._system_prompt = profile['system_prompt']
            agent.usage_source = "subagent"   # token 用量归因到子 Agent
            agent._rebuild_system_message()

            self._agents[name] = agent
            return agent

    def _make_tool_func(self, script):
        """为脚本创建沙箱执行器

        Args:
            script: ScriptDef 实例

        Returns:
            callable: 工具执行函数
        """
        def executor(**kwargs):
            user_id = kwargs.pop('_user_id', None)
            if user_id is None:
                user_id = 0
            public_id = kwargs.pop('_public_id', None)
            session_id = kwargs.pop('_session_id', None)
            sandbox = self.sandbox_pool.get(user_id)
            if script.dependencies:
                sandbox.install(script.dependencies)
            # 文件隔离用对外不透明 public_id；权限/DB 关联继续用整数 user_id
            return sandbox.execute(script.source, kwargs, user_id=user_id, public_id=public_id,
                                   tool_name=script.name, session_id=session_id)
        return executor

    def _build_request_registry(self, agent_name: str, user_id: int,
                                blocked: set = None) -> ToolRegistry:
        """按「本次请求 + 本用户」现建工具注册表。

        这是权限放开后的关键：profile 的 assigned_skills 可以写系统技能，
        也可以写**用户自己的技能**。但 Agent 实例是按名字全局复用的，
        工具集绝不能挂在实例上，否则 A 用户的技能会漏给 B 用户。
        每次委派现算一次，成本只是几十个 dict，换来的是归属隔离。

        Args:
            agent_name: Agent 名（用来取 profile 的 assigned_skills）
            user_id: 内部整数 ID，决定能看到哪些用户技能
            blocked: 本次要禁用的脚本名集合

        Returns:
            ToolRegistry: 只含该用户可用技能的工具集
        """
        reg = ToolRegistry()
        profile = self._profiles.get(agent_name, {})
        assigned = profile.get('assigned_skills', []) or []
        blocked = blocked or set()

        if not assigned or not self.skill_registry:
            return reg

        # get_enabled_skills 已按 user_id 合并（用户技能同名覆盖系统技能），
        # 再按禁用名单过滤。没被分配到的技能不进子 Agent 的工具集。
        try:
            disabled_names = set()
            if self._disabled_skills_fn and user_id:
                disabled_names = self._disabled_skills_fn(user_id) or set()
            enabled = self.skill_registry.get_enabled_skills(user_id, disabled_names)
        except Exception as e:
            logger.debug(f"构建子 Agent 技能集失败 (user={user_id}): {e}")
            return reg

        for skill_name in assigned:
            skill = enabled.get(skill_name)
            if not skill:
                continue
            for script in skill.scripts:
                if script.name in blocked:
                    continue
                risk, approval, risk_desc = classify_skill_risk(script)
                reg.register_tool(
                    name=script.name,
                    description=script.description,
                    parameters=script.parameters,
                    func=self._make_tool_func(script),
                    risk_level=risk,
                    require_approval=approval,
                    risk_description=risk_desc,
                )
        return reg

    def _build_skill_context(self, skill_names: list, user_id: int = None) -> str:
        """为子 Agent 构建精简的技能上下文

        Args:
            skill_names: 技能名称列表
            user_id: 内部整数 ID。传了才看得到该用户自己的技能（权限放开后
                子 Agent 可用用户技能），且尊重该用户的禁用开关。

        Returns:
            str: 技能上下文字符串
        """
        if not skill_names:
            return ""

        parts = ["\n# 可用技能\n"]
        parts.append("以下是你可以使用的专业技能。当用户任务匹配某技能描述时，"
                     "请遵循该技能的指令执行。\n")

        # 按用户取合并后的技能集（用户技能覆盖同名系统技能、禁用项被剔除）。
        # 这里不能用全局缓存的实例上下文，否则 A 的技能说明会漏给 B。
        pool = None
        if user_id and self.skill_registry:
            try:
                disabled = set()
                if self._disabled_skills_fn:
                    disabled = self._disabled_skills_fn(user_id) or set()
                pool = self.skill_registry.get_enabled_skills(user_id, disabled)
            except Exception as e:
                logger.debug(f"构建子 Agent 技能说明失败 (user={user_id}): {e}")
        if pool is None:
            pool = self.skill_registry.skills if self.skill_registry else {}

        for name in skill_names:
            skill = pool.get(name)
            if skill:
                parts.append(skill.build_context())
                parts.append("")

        return "\n".join(parts)

    # ---- 委派 ----

    def _blocked_tools_for(self, user_id: int) -> set:
        """当前用户禁用的技能对应的脚本（工具）名集合。

        必须在每次委派时现算，不能缓存在 Agent 实例上——实例按 Agent 名全局复用，
        A 用户禁用的技能不能带到 B 用户身上。
        """
        if not user_id or not self._disabled_skills_fn or not self.skill_registry:
            return set()
        try:
            disabled = self._disabled_skills_fn(user_id) or set()
            return self.skill_registry.get_script_names_of(disabled, user_id)
        except Exception as e:
            logger.debug(f"解析子 Agent 禁用技能失败 (user={user_id}): {e}")
            return set()

    def delegate(self, agent_name: str, task: str, user_id: int = None,
                 usage_sink=None, public_id: str = None, session_id: str = None) -> str:
        """委派任务给子 Agent，同步返回结果

        Args:
            agent_name: 目标 Agent 名称
            task: 任务描述
            user_id: 内部整数 ID，传给沙箱与工具执行，决定文件归属和 DB 权限
            public_id: 对外 ID，传给沙箱做文件目录隔离
            usage_sink: 本次请求的 token 用量回传钩子。子 Agent 用的是全局 LLM 客户端，
                不带 per-request 的 sink，必须靠线程作用域传下去，否则它的消耗会被丢弃。

        Returns:
            str: 子 Agent 的最终回复
        """
        if agent_name not in self._profiles:
            return f"[委派失败] Agent '{agent_name}' 不存在，可用 Agent: {self.list_agents()}"

        agent = self._get_or_create(agent_name)
        agent.reset()
        profile = self._profiles[agent_name]
        max_iter = profile.get('max_iterations', 5)
        blocked = self._blocked_tools_for(user_id)
        # 工具集与技能说明都按本次请求 + 本用户现建。Agent 实例虽按名字复用，
        # 但放开用户技能后，挂在实例上的工具集等于把某个用户的技能漏给所有人。
        reg = self._build_request_registry(agent_name, user_id, blocked)
        skill_ctx = self._build_skill_context(
            profile.get('assigned_skills', []) or [], user_id)

        from agent.llm import current_usage_sink, usage_scope
        sink = usage_sink or current_usage_sink()

        try:
            if sink is None:
                result = agent.run(task, max_iterations=max_iter, user_id=user_id,
                                   public_id=public_id, blocked_tools=blocked,
                                   registry=reg, skill_context=skill_ctx)
            else:
                with usage_scope(sink):
                    result = agent.run(task, max_iterations=max_iter, user_id=user_id,
                                       public_id=public_id, blocked_tools=blocked,
                                       registry=reg, skill_context=skill_ctx,
                                       session_id=session_id)
            return result
        except Exception as e:
            return f"[子Agent {agent_name} 执行异常] {type(e).__name__}: {str(e)}"

    def delegate_parallel(self, tasks: list, user_id: int = None,
                          usage_sink=None, public_id: str = None,
                          session_id: str = None) -> dict:
        """并行委派多个任务给不同 Agent

        Args:
            tasks: [{"agent": "analyst", "task": "分析销售数据"}, ...]
            user_id: 用户 ID
            usage_sink: 本次请求的 token 用量回传钩子
            public_id: 对外 ID，文件目录隔离用

        Returns:
            dict: {agent_name: result}
        """
        from agent.llm import current_usage_sink
        if usage_sink is None:
            usage_sink = current_usage_sink()

        results = {}
        futures = {}
        for t in tasks:
            name = t['agent']
            task = t['task']
            timeout = self._profiles.get(name, {}).get('timeout', 60)
            # 线程本地变量不会跨线程池继承，必须显式把 sink 一起提交
            f = self._executor.submit(self.delegate, name, task, user_id,
                                      usage_sink, public_id, session_id)
            futures[f] = (name, timeout)

        for f in concurrent.futures.as_completed(futures):
            name, timeout = futures[f]
            try:
                results[name] = f.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                results[name] = f"[子Agent {name} 执行超时] 超过 {timeout} 秒"
            except Exception as e:
                results[name] = f"[子Agent {name} 执行失败] {type(e).__name__}: {str(e)}"

        return results

    # ---- 动态 Agent ----

    def release_agent(self, name: str):
        """释放 Agent 实例和配置

        Args:
            name: Agent 名称
        """
        with self._lock:
            self._agents.pop(name, None)
            self._profiles.pop(name, None)

    def delegate_dynamic(self, system_prompt: str, task: str,
                         skills: list = None, user_id: int = None,
                         max_iterations: int = 5, timeout: int = 60,
                         public_id: str = None, session_id: str = None) -> str:
        """动态创建临时 Agent 执行任务，完成后自动释放

        适用于无对应固定 Agent 的一次性任务，Agent 即用即弃。

        Args:
            system_prompt: 临时 Agent 的系统提示词，定义角色、职责和规则
            task: 要执行的具体任务描述
            skills: 分配给临时 Agent 的技能列表，如 ["calculator", "document"]
            user_id: 用户 ID，用于文件输出隔离
            max_iterations: 最大迭代次数
            timeout: 超时时间（秒）

        Returns:
            str: 临时 Agent 的执行结果
        """
        temp_name = f"temp_{uuid.uuid4().hex[:8]}"

        profile = {
            'name': temp_name,
            'description': f'动态临时Agent',
            'system_prompt': system_prompt,
            'assigned_skills': skills or [],
            'max_iterations': max_iterations,
            'timeout': timeout,
        }
        self.register(profile)
        try:
            return self.delegate(temp_name, task, user_id, public_id=public_id,
                                 session_id=session_id)
        finally:
            self.release_agent(temp_name)

    # ---- 工具注册 ----

    def register_as_tools(self, target_registry: ToolRegistry):
        """将所有子 Agent 注册为工具，供主 Agent 调用

        注册两个工具：
        - delegate_{name}: 委派给单个 Agent
        - delegate_parallel: 并行委派给多个 Agent

        Args:
            target_registry: 主 Agent 的 ToolRegistry 实例
        """
        for name, profile in self._profiles.items():
            # 内部子智能体（如需求路由分析官）由主流程直接调用，不暴露成
            # delegate_ 工具 —— 否则模型会看到一堆不该自己调用的路由工具，
            # 浪费注意力，名字带连字符也不合工具命名规范。
            if profile.get('internal'):
                continue
            desc = profile.get('description', f'委派任务给{name}专家')
            # 闭包绑定 name，避免循环变量延迟绑定问题
            def make_func(n):
                # ToolRegistry.execute 只会注入目标函数签名里声明的 _user_id /
                # _public_id。两个都必须显式声明，否则文件隔离用的 public_id
                # 在这一层就被丢掉了（2026-11-27 修的洞）。
                return lambda task, _user_id=None, _public_id=None, _session_id=None: self.delegate(
                    n, task, _user_id, public_id=_public_id, session_id=_session_id
                )

            target_registry.register_tool(
                name=f"delegate_{name}",
                description=desc,
                parameters={
                    "type": "object",
                    "properties": {
                        "task": {
                            "type": "string",
                            "description": f"委派给{name}的具体任务描述，越详细越好"
                        }
                    },
                    "required": ["task"]
                },
                func=make_func(name)
            )

        # 注册并行委派工具（可用列表同样排除 internal 子智能体）
        _public_agents = [n for n, p in self._profiles.items() if not p.get('internal')]
        if len(_public_agents) >= 2:
            target_registry.register_tool(
                name="delegate_parallel",
                description="并行委派多个任务给不同专家，适用于互不依赖的子任务。"
                            "可用 Agent 列表：" + "、".join(_public_agents),
                parameters={
                    "type": "object",
                    "properties": {
                        "tasks": {
                            "type": "string",
                            "description": (
                                "JSON 数组，每个元素包含 agent 和 task 字段。"
                                "示例：[{\"agent\":\"analyst\",\"task\":\"分析数据\"},"
                                "{\"agent\":\"document\",\"task\":\"生成Word\"}]"
                            )
                        }
                    },
                    "required": ["tasks"]
                },
                func=self._delegate_parallel_tool
            )

        # 注册动态委派工具
        target_registry.register_tool(
            name="delegate_dynamic",
            description="动态创建临时Agent执行特定任务，完成后自动释放。"
                        "适用于：需要特定领域知识但无对应固定Agent的一次性任务。"
                        "通过 system_prompt 定义Agent的角色、职责和规则。",
            parameters={
                "type": "object",
                "properties": {
                    "system_prompt": {
                        "type": "string",
                        "description": "临时Agent的系统提示词，定义其角色、职责和规则。例如：'你是一位古典诗词专家，擅长创作七言绝句'"
                    },
                    "task": {
                        "type": "string",
                        "description": "要执行的具体任务描述，越详细越好"
                    },
                    "skills": {
                        "type": "string",
                        "description": "分配给临时Agent的技能列表（JSON数组），如[\"calculator\",\"document\"]。留空或\"[]\"则不给技能"
                    }
                },
                "required": ["system_prompt", "task"]
            },
            func=self._delegate_dynamic_tool
        )

    def _delegate_parallel_tool(self, tasks: str, _user_id: int = None,
                                _public_id: str = None, _session_id: str = None) -> str:
        """并行委派工具的执行函数，解析 JSON 并委派

        Args:
            tasks: JSON 字符串格式的任务列表
            _user_id: 用户 ID

        Returns:
            str: JSON 格式的委派结果
        """
        try:
            task_list = json.loads(tasks)
        except json.JSONDecodeError as e:
            return f"错误：tasks 参数必须是有效的 JSON 数组。{str(e)}"

        if not isinstance(task_list, list):
            return "错误：tasks 参数必须是 JSON 数组格式"

        # 验证每个任务
        for t in task_list:
            if not isinstance(t, dict) or 'agent' not in t or 'task' not in t:
                return f"错误：每个任务必须包含 agent 和 task 字段，当前值: {t}"

        results = self.delegate_parallel(task_list, _user_id, public_id=_public_id,
                                         session_id=_session_id)
        return json.dumps(results, ensure_ascii=False, indent=2)

    def _delegate_dynamic_tool(self, system_prompt: str, task: str,
                                skills: str = None, _user_id: int = None,
                                _public_id: str = None, _session_id: str = None) -> str:
        """动态委派工具的执行函数，解析参数并委派

        Args:
            system_prompt: 临时 Agent 的系统提示词
            task: 任务描述
            skills: JSON 字符串格式的技能列表
            _user_id: 用户 ID

        Returns:
            str: 临时 Agent 的执行结果
        """
        skill_list = []
        if skills and skills.strip():
            try:
                skill_list = json.loads(skills)
            except json.JSONDecodeError:
                return f"错误：skills 参数必须是有效的 JSON 数组。当前值: {skills}"

        return self.delegate_dynamic(
            system_prompt=system_prompt,
            task=task,
            skills=skill_list,
            user_id=_user_id,
            public_id=_public_id,
            session_id=_session_id,
        )

    # ---- 生命周期 ----

    def shutdown(self):
        """关闭线程池，释放资源"""
        self._executor.shutdown(wait=True)
        self._agents.clear()