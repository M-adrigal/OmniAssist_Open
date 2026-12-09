import json
import re

from agent.intent_keywords import select_tools_by_intent, TOOL_CATEGORIES
from agent.model_gateway import ModelGateway
from agent.temperature import (
    TemperaturePolicy, AutoPolicy, build_policy, classify_task_type,
)


_TOOL_BATCH_RULE = """
关于工具调用：几件事互不依赖时（谁也不需要谁的返回结果），放在同一次回复里一起发起，
不要一个一个来。有依赖的必须分开：某一步的参数要拿前一步的结果来填时，先调前一个，
拿到结果再调下一个。判断标准只有一条 —— 后一个的入参是否需要前一个的返回值。
"""


_TERMINAL_RULE = """
关于终端：同一组步骤合并成一条命令执行（优先用 terminal_run 的 commands 数组，或用 &&、
here-doc 组成一条命令），不要把 ls/cat/grep 拆成一条一条调用；一次命令可以同时完成查看、
修改和验证。工作区内的生成/验证命令自动放行；删除、安装依赖、联网、提权、越界仍会弹确认。连续两次探测没有新信息时停下来
汇报，不要靠不断换参数继续试。不要直接启动宿主机 Chrome（会弹钥匙串），浏览器交互用
browser_* 工具，应用截图用 screenshot_app。

环境信息（工作区路径、目录与文件数、技能目录、可用工具）已经在系统提示里列好：
不要再执行 ls / pwd / find / sed / cat 去探查；要看文件内容用 list_workspace_files /
read_text / read_uploaded_document，改技能用 list_skill_files / read_skill_file /
write_skill_file。一个任务最多做两次环境确认，之后必须动手产出。
"""


_DELIVERABLE_RULE = """
关于产出文件：只在用户明确要一份文件时才调用文档生成工具（如"给我做个 Word/Excel/PPT"、
"导出成 PDF"、"生成一份报告"）。以下情况一律不落盘，只做回答：
- 用户在测试、验证功能，或问"这个工具能不能用""有什么能力"
- 用户只是在讨论、询问某个内容，没有要交付物
- 你自己想演示或举例
需要验证工具可用性时，说明它存在、参数是什么即可，不要真的生成文件。
产出文件会有副作用（占用磁盘、出现在用户的文件库里），测试语境下属于多余动作。

生成 HTML 应用时，视觉优先级是：用户明确要求 > 应用主题 > 你自己的选择。
用户说了风格/配色/背景就严格照做，不要用默认皮肤覆盖；用户没要求时由你按主题决定，
不要套用「深色底 + 蓝紫径向渐变」，可参考浅色纸感 / 极简单色 / 深色单色 / 暖色复古 /
冷色编辑 / 高对比霓虹 / 玻璃拟态 / 大地色 / 杂志排版 / 手绘 / 赛博终端 / 日系清新 /
暗金 / 孟菲斯 / 数据仪表盘 / 水彩等方向。背景优先纯色、纸张纹理或单色渐变；
同一会话里生成多个应用时，视觉方向要明显不同。"""

_MCP_RULE = """
关于外部服务（MCP）：本平台的 MCP 配置全存在数据库里，改完下一句对话就生效，不用重启任何东西。
用户说"接一个外部服务 / 让 AI 读写某平台（飞书、Notion、GitHub 等）"时，按这个顺序做：
1. 先问或确认接入形式。只有两类能接：远程 Streamable HTTP 地址（http/https 开头），
   和本地命令（在服务器上跑一条命令，仅管理员）。老式 SSE、浏览器插件、只有网页登录没有
   MCP 端点的，明确说当前接不了，不要硬凑地址。
2. 有地址就用 mcp_probe 探一次，看它到底提供哪些工具、要不要密钥。不要凭服务名字猜工具。
3. 探通后用 mcp_add 建一条记录（建完即启用），再把工具名告诉用户。
4. 需要密钥的，密钥只能用户本人填：告诉用户去「设置 → MCP 服务」对应那一行填密钥并点测试，
   或把密钥存进「个人密钥」后在配置里写 {secret:名字} 引用。你不要索要明文密钥，也不要假装能代填。
本地命令型会在这台服务器上以服务账号运行、不进沙箱，普通用户接不了；引导用户走远程地址，
或让管理员来配。用户给的如果是一整段别家客户端的 JSON 配置，让他用界面「粘贴配置」导入，
不要试图用 mcp_add 逐条重建。
"""

SYSTEM_PROMPT = """你是一个能使用工具的助手，可以根据情况调用工具，获得足够信息后直接给出答案。

重要：请直接给出最终回答，不要输出思考过程、分析过程或任何前置说明。
""" + _TOOL_BATCH_RULE + _TERMINAL_RULE + _DELIVERABLE_RULE + _MCP_RULE

SYSTEM_PROMPT_WITH_THOUGHT = """你是一个能使用工具的助手，可以根据情况调用工具，获得足够信息后直接给出答案。

重要：在给出最终回答之前，请用 <thinking>...</thinking> 标签包裹你的思考过程。
思考过程请用自然流畅的独白形式书写，像自己在心里默默分析一样，不要使用列表或标签格式。
应自然覆盖以下内容：先理解用户真正想问什么，然后把问题拆解成几个小步骤，
判断需要哪些知识或工具，一步步推理出结论，最后检查一下有没有遗漏，规划好怎么组织回答。

格式示例：
<thinking>
用户想让我把这段会议纪要整理成一份 Word 文档。我得先理清纪要里的关键决议和待办事项，然后按标题、背景、决议、行动项的结构组织内容，最后调用 save_word 工具生成。让我确认一下：需要保留原文的要点顺序，行动项要标注负责人和截止时间，语气正式但简洁。
</thinking>

然后给出你的正式回答。
注意：<thinking> 标签内的内容是你的内部思考，标签外的内容才是给用户的正式回答。
每次回复中只能使用一次 <thinking> 标签，放在正式回答之前。""" + _TOOL_BATCH_RULE + _TERMINAL_RULE + _DELIVERABLE_RULE + _MCP_RULE


class SimpleAgent:
    """Agent 主循环类，处理多轮对话和工具调用"""

    def __init__(self, llm_client, tool_registry, context_limit='', thinking_mode='low',
                 skill_context="", silent=False, temperature_policy=None):
        """初始化 SimpleAgent

        Args:
            llm_client: LLMClient 实例
            tool_registry: ToolRegistry 实例
            context_limit: 上下文限制，如 "32k"、"64k"、"128k"，为空则使用模型最大上下文
            thinking_mode: 思考模式 "off"/"low"/"high"。
                off=关闭思考；low=轻量思考且不展示（省 token）；high=强思考并展示。
            skill_context: 技能上下文，注入系统提示词
            silent: 静默模式，不打印终端输出（用于子 Agent）
            temperature_policy: 温度策略实例（TemperaturePolicy）。为 None 时默认
                使用 AutoPolicy（自动：按任务类型选基准 + 迭代收敛）。CLI / 子 Agent
                等需要确定性输出的场景应显式传入 StaticPolicy。
        """
        self.llm = llm_client
        self.tool_registry = tool_registry
        self.context_limit = context_limit
        self.skill_context = skill_context
        self.silent = silent
        self.user_id = None  # 当前用户 ID，用于加载用户级配置
        self.usage_source = "chat"  # token 用量归因标签（chat/subagent），仅用于统计
        self.thinking_mode = 'low'
        self.thinking_enabled = False
        self.reasoning_effort = None
        self.show_thought = False  # 仅用于向用户展示思考过程（= thinking_mode == 'high'）
        self._apply_thinking_mode(thinking_mode)
        self._system_prompt = SYSTEM_PROMPT
        self._context_limit_tokens = self._parse_context_limit(context_limit)
        self._gateway = ModelGateway(llm_client.model if hasattr(llm_client, 'model') else "")
        self.temperature_policy = temperature_policy if temperature_policy is not None else AutoPolicy()
        self.messages = []
        self._rebuild_system_message()

    @staticmethod
    def _parse_context_limit(limit_str: str) -> int:
        """解析上下文限制字符串为 token 数

        Args:
            limit_str: 如 "32k"、"64k"、"128k"，空字符串表示不限制

        Returns:
            int: token 数量，0 表示不限制
        """
        if not limit_str or not limit_str.strip():
            return 0
        limit_str = limit_str.strip().lower()
        if limit_str.endswith('k'):
            try:
                return int(float(limit_str[:-1]) * 1000)
            except ValueError:
                return 0
        try:
            return int(limit_str)
        except ValueError:
            return 0

    @staticmethod
    def _estimate_tokens(messages: list) -> int:
        """估算消息列表的 token 数量（用于压缩时机判断，不需要精确）。

        使用字符数/4 的粗略估算（1 token ≈ 4 英文字符）

        ⚠️ 必须处理多模态 content：开图片功能后 `content` 可能是**内容块列表**
        `[{'type':'text',...}, {'type':'image_url',...}]`。若直接按字符串处理，
        `len()` 取到的是**列表的元素个数**（几个块就几），一张图会被算成不到 1 个
        token —— 后果不是用量统计不准，而是**带图的长会话永远判定不到压缩阈值**，
        最终撞上模型窗口上限被上游拒掉。

        图片按每张固定预算计（复用 llm 模块的口径，避免两处数字各说一套）。

        Args:
            messages: 消息列表

        Returns:
            int: 估算的 token 数
        """
        from agent.llm import IMAGE_TOKENS_PER_IMAGE

        total = 0
        for msg in messages:
            content = msg.get('content', '') or ''
            if isinstance(content, str):
                total += len(content) // 4 + 1
            elif isinstance(content, list):
                for seg in content:
                    if not isinstance(seg, dict):
                        continue
                    if isinstance(seg.get('text'), str):
                        total += len(seg['text']) // 4 + 1
                    elif seg.get('type') == 'image_url':
                        total += IMAGE_TOKENS_PER_IMAGE
            # 工具调用参数也要计入（requests 体积的大头之一）
            tc = msg.get('tool_calls')
            if tc:
                try:
                    total += len(json.dumps(tc, ensure_ascii=False)) // 4 + 1
                except (TypeError, ValueError):
                    pass
        return total

    def _rebuild_system_message(self):
        """根据思考开关状态和网关能力重建系统消息"""
        if self.thinking_enabled and self._gateway.needs_prompt_fallback:
            prompt = SYSTEM_PROMPT_WITH_THOUGHT
        else:
            prompt = self._system_prompt

        # 追加技能上下文
        if self.skill_context:
            prompt += "\n" + self.skill_context

        if self.messages and self.messages[0]["role"] == "system":
            self.messages[0] = {"role": "system", "content": prompt}
        else:
            self.messages.insert(0, {"role": "system", "content": prompt})

    def _apply_thinking_mode(self, mode: str):
        """统一设置思考模式，并同步派生状态（思考开关、推理强度、展示开关）"""
        from agent.model_gateway import thinking_mode_to_flags
        self.thinking_mode = (mode or "low").strip().lower()
        if self.thinking_mode not in ("off", "low", "high", "max"):
            self.thinking_mode = "low"
        self.thinking_enabled, self.reasoning_effort = thinking_mode_to_flags(self.thinking_mode)
        # 展示条件：高的两档（high / max）都展示，低档省 token 不展示
        self.show_thought = self.thinking_mode in ("high", "max")

    def set_thinking_mode(self, mode: str):
        """设置思考模式（off/low/high/max），并重建系统消息"""
        self._apply_thinking_mode(mode)
        self._rebuild_system_message()

    def set_skill_context(self, context: str):
        """设置技能上下文

        Args:
            context: 技能上下文字符串
        """
        self.skill_context = context
        self._rebuild_system_message()

    def update_context_limit(self, context_limit: str):
        """更新上下文限制

        Args:
            context_limit: 如 "32k"、"64k"、"128k"，空字符串表示不限制
        """
        self.context_limit = context_limit
        self._context_limit_tokens = self._parse_context_limit(context_limit)

    def set_temperature_policy(self, policy: TemperaturePolicy):
        """热更新温度策略（配置变更时由服务端调用）

        Args:
            policy: TemperaturePolicy 实例
        """
        if policy is not None:
            self.temperature_policy = policy

    def _resolve_temperature(self, iteration: int, phase: str, task_type: str | None) -> float | None:
        """按当前策略解析本次调用的温度

        结果可能为 None（模型不支持温度），由 ModelGateway 决定是否下发。

        Args:
            iteration: 当前迭代轮次（从 0 开始）
            phase: 调用阶段（"tool"/"final"/""）
            task_type: 轻量启发式任务类型（"code"/"writing"/"brainstorm"/"analysis"/None）

        Returns:
            float | None: 解析出的温度，或 None 表示跳过
        """
        return self.temperature_policy.resolve(
            iteration=iteration,
            phase=phase,
            task_type=task_type,
            model_cap=self._gateway.cap,
        )

    @staticmethod
    def _tool_names_from_specs(tool_specs: list) -> list:
        """从 OpenAI 工具 spec 列表中提取工具名"""
        names = []
        for spec in tool_specs or []:
            fn = spec.get("function") if isinstance(spec, dict) else None
            name = fn.get("name") if isinstance(fn, dict) else None
            if name:
                names.append(name)
        return names

    def reset(self):
        """重置对话上下文"""
        self._rebuild_system_message()
        self.messages = [self.messages[0]] if self.messages else [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]

    def _trim_messages(self):
        """根据上下文 token 限制裁剪消息历史"""
        if self._context_limit_tokens == 0:
            return

        if len(self.messages) <= 1:
            return

        system_msg = self.messages[0]
        history_msgs = self.messages[1:]

        system_tokens = self._estimate_tokens([system_msg])
        available_tokens = self._context_limit_tokens - system_tokens
        if available_tokens <= 0:
            self.messages = [system_msg]
            return

        while history_msgs:
            estimated = self._estimate_tokens(history_msgs)
            if estimated <= available_tokens:
                break
            history_msgs = history_msgs[1:]

        self.messages = [system_msg] + history_msgs

    def _select_tools(self, user_input: str, registry=None) -> list:
        """根据用户意图动态选择相关工具，减少 token 开销

        委托给 intent_keywords.select_tools_by_intent()，
        支持用户级关键词（加载自 data/intent_keywords/{user_id}.json）。

        Args:
            user_input: 用户输入文本
            registry: 本次请求专用的工具注册表。子 Agent 的 Agent 实例按名字
                全局复用，但技能集是每用户不同的，所以用传入的注册表而不是
                self.tool_registry，避免跨用户串技能。

        Returns:
            list: 选中的工具 OpenAI spec 列表
        """
        reg = registry or self.tool_registry
        return select_tools_by_intent(
            user_input,
            reg.get_all_openai_specs(),
            self.user_id
        )

    @staticmethod
    def compress_messages(messages: list, llm_client, context_limit_tokens: int = 0,
                          source: str = "compress") -> list:
        """压缩消息历史，将早期对话总结为摘要

        当消息的估算 token 数超过上下文限制的 70% 时触发压缩。
        保留最近 4 轮对话（8条消息），将更早的消息压缩为一条摘要。

        Args:
            messages: 消息列表（不含 system prompt）
            llm_client: LLMClient 实例，用于生成摘要
            context_limit_tokens: 上下文 token 限制，0 表示不限制
            source: 用量归因标签（用于 token 统计，默认 compress）

        Returns:
            list: 压缩后的消息列表
        """
        if context_limit_tokens == 0:
            return messages

        if len(messages) < 10:
            return messages

        estimated = SimpleAgent._estimate_tokens(messages)
        threshold = int(context_limit_tokens * 0.7)

        if estimated <= threshold:
            return messages

        keep_count = 8
        if len(messages) <= keep_count:
            return messages

        old_messages = messages[:-keep_count]
        recent_messages = messages[-keep_count:]

        summary_text = _generate_summary(old_messages, llm_client, source=source)
        compressed_metadata = _extract_compressed_metadata(old_messages)

        if summary_text:
            compressed = [{"role": "system", "content": f"[历史对话摘要] {summary_text}", "compressed_metadata": compressed_metadata}]
            compressed.extend(recent_messages)
            return compressed

        return recent_messages

    def run(self, user_input: str, max_iterations=10, user_id: int = None,
            public_id: str = None, blocked_tools: set = None,
            registry=None, skill_context: str = None, session_id: str = None) -> str:
        """运行 Agent 主循环（单轮任务）

        Args:
            user_input (str): 用户输入
            max_iterations (int, optional): 最大迭代次数，默认为 10
            user_id (int): 内部整数 ID。子 Agent 的沙箱/DB 归属必须用调用方传入的，
                不能用实例缓存的——实例按 Agent 名全局复用，跨用户串号。
            public_id (str): 对外 ID，文件输出目录隔离用。
            blocked_tools (set): 当前用户已禁用技能的脚本名。既从下发清单里拿掉，
                也在执行前硬拦一次（模型可能照着记忆里的名字硬调）。
            registry: 本次请求专用的工具注册表。放开系统/用户技能后，工具集是
                按用户现算的，不能挂在全局复用的 Agent 实例上。
            skill_context: 本次请求专用技能说明（含用户技能）。同上，不能挂在实例上。

        Returns:
            str: 最终回复
        """
        reg = registry or self.tool_registry
        system_prompt = self._system_prompt
        if skill_context:
            system_prompt = system_prompt + "\n" + skill_context
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_input}
        ]

        tool_specs = self._select_tools(user_input, reg)
        if blocked_tools:
            tool_specs = [
                s for s in tool_specs
                if s.get("function", {}).get("name") not in blocked_tools
            ]
        task_type = classify_task_type(user_input, self._tool_names_from_specs(tool_specs))

        for iteration in range(max_iterations):
            content = ""
            tool_calls = None

            temp = self._resolve_temperature(iteration, "tool", task_type)
            gw_cfg = self._gateway.build_params(
                self.thinking_enabled, temperature=temp, reasoning_effort=self.reasoning_effort
            )

            for chunk in self.llm.chat_stream(messages, tools=tool_specs,
                                              source=self.usage_source, **gw_cfg["api_params"]):
                if chunk.get("content"):
                    content += chunk["content"]
                    if not self.silent:
                        print(chunk["content"], end="", flush=True)

                if chunk.get("finish_reason"):
                    tool_calls = chunk.get("tool_calls")
                    content = chunk.get("full_content") or content

            if not tool_calls:
                if not self.silent:
                    print()
                return content

            if not self.silent:
                print()
            response = {
                "role": "assistant",
                "content": content or None,
                "tool_calls": tool_calls
            }
            messages.append(response)

            for tool_call in tool_calls:
                tool_name = tool_call["function"]["name"]
                tool_arguments = json.loads(tool_call["function"]["arguments"])

                if not self.silent:
                    print(f"[调用工具] {tool_name} 参数: {tool_arguments}")

                # 两道红线（2026-11-27 按产品决定收紧到只剩这两条）：
                #   1. 用户禁用技能 —— 关掉的就是关掉了，委派不能绕过去；
                #   2. 会终止服务进程的自伤型工具 —— 子任务在流中静默跑，
                #      中途重启服务会毁掉正在生成的响应（2026-10-23 事故）。
                # 除此之外权限放开：系统技能、用户技能都能在子 Agent 里直接跑，
                # 不再因为「需审批」拒绝 —— 审批门在主对话里仍然照常工作，
                # 子 Agent 是用户主动委派的重活执行者，不重复弹确认框。
                if blocked_tools and tool_name in blocked_tools:
                    tool_result = (
                        f"工具 {tool_name} 所属技能已被当前用户禁用，子任务未执行。"
                        "如确实需要，请在主对话中先启用该技能。"
                    )
                elif reg.blocks_during_stream(tool_name):
                    tool_result = (
                        f"工具 {tool_name} 会终止服务进程，子任务内不允许执行，已拦下。"
                    )
                else:
                    tool_result = reg.execute(
                        tool_name, tool_arguments,
                        user_id=user_id, public_id=public_id, session_id=session_id,
                    )

                if not self.silent:
                    print(f"[工具结果] {tool_result}")

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "name": tool_name,
                    "content": tool_result
                })

        return "已达到最大迭代次数，无法完成任务。"

    def chat(self, user_input: str, max_iterations=10) -> str:
        """多轮对话，保持上下文

        Args:
            user_input (str): 用户输入
            max_iterations (int, optional): 最大迭代次数，默认为 10

        Returns:
            str: 最终回复
        """
        self.messages.append({"role": "user", "content": user_input})

        self._trim_messages()

        tool_specs = self._select_tools(user_input)
        task_type = classify_task_type(user_input, self._tool_names_from_specs(tool_specs))

        for iteration in range(max_iterations):
            temp = self._resolve_temperature(iteration, "tool", task_type)
            gw_cfg = self._gateway.build_params(
                self.thinking_enabled, temperature=temp, reasoning_effort=self.reasoning_effort
            )

            # 使用流式调用，实时打印 token
            content = ""
            reasoning_content = ""
            tool_calls = None
            first_token = True

            for chunk in self.llm.chat_stream(self.messages, tools=tool_specs,
                                              source=self.usage_source, **gw_cfg["api_params"]):
                if chunk.get("reasoning_content"):
                    if first_token:
                        print("[思考] ", end="", flush=True)
                        first_token = False
                    rc = chunk["reasoning_content"]
                    reasoning_content += rc
                    print(rc, end="", flush=True)

                if chunk.get("content"):
                    c = chunk["content"]
                    # 思考结束后换行再输出回答
                    if reasoning_content and not content:
                        print("\n")
                    if first_token:
                        first_token = False
                    content += c
                    print(c, end="", flush=True)

                if chunk.get("finish_reason"):
                    tool_calls = chunk.get("tool_calls")
                    reasoning_content = chunk.get("full_reasoning_content") or reasoning_content
                    content = chunk.get("full_content") or content

            if content and not tool_calls:
                print()  # 换行
                response = {"role": "assistant", "content": content}
                if reasoning_content:
                    response["reasoning_content"] = reasoning_content
                self.messages.append(response)
                return content

            if not tool_calls:
                print()
                return content or ""

            # 有工具调用
            print()  # 换行
            response = {
                "role": "assistant",
                "content": content or None,
                "tool_calls": tool_calls
            }
            if reasoning_content:
                response["reasoning_content"] = reasoning_content
            self.messages.append(response)

            for tool_call in tool_calls:
                tool_name = tool_call["function"]["name"]
                tool_arguments = json.loads(tool_call["function"]["arguments"])

                print(f"[调用工具] {tool_name} 参数: {tool_arguments}")

                tool_result = self.tool_registry.execute(tool_name, tool_arguments)

                print(f"[工具结果] {tool_result}")

                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "name": tool_name,
                    "content": tool_result
                })

        return "已达到最大迭代次数，无法完成任务。"


def _extract_compressed_metadata(messages: list) -> dict:
    """从被压缩的旧消息中提取思考过程、工具调用和搜索元数据

    将被压缩的消息中的 thought/tools/search 字段提取出来，
    存储到压缩消息的 compressed_metadata 字段中，供历史记录渲染使用。

    Args:
        messages: 被压缩的消息列表（role: user/assistant）

    Returns:
        dict: {"rounds": [{"thought": ..., "tools": [...], "search": {...}}, ...]}
    """
    rounds = []
    i = 0
    while i < len(messages):
        if messages[i].get("role") == "user":
            user_msg = messages[i]
            assistant_msg = messages[i + 1] if i + 1 < len(messages) and messages[i + 1].get("role") == "assistant" else None
            round_data = {"user": user_msg.get("content", "")[:100]}
            if assistant_msg:
                meta = {}
                if assistant_msg.get("thought"):
                    meta["thought"] = assistant_msg["thought"]
                if assistant_msg.get("tools"):
                    meta["tools"] = assistant_msg["tools"]
                if assistant_msg.get("search"):
                    meta["search"] = assistant_msg["search"]
                if meta:
                    round_data["meta"] = meta
            if "meta" in round_data:
                rounds.append(round_data)
            i += 2 if assistant_msg else 1
        else:
            # 跳过非user开头的消息（如system summary）
            i += 1
    return {"rounds": rounds} if rounds else {}


def _generate_summary(messages: list, llm_client, source: str = "compress") -> str:
    """使用 LLM 生成对话摘要"""
    conversation_text = ""
    for msg in messages:
        role = "用户" if msg["role"] == "user" else "助手"
        content = msg.get("content", "") or ""
        if len(content) > 500:
            content = content[:500] + "..."
        conversation_text += f"{role}: {content}\n"

    summary_prompt = (
        "请用一段简洁的文字（不超过200字）总结以下对话的核心内容和关键信息，"
        "包括用户的主要问题和助手给出的重要结论：\n\n"
        f"{conversation_text}"
    )

    try:
        response = llm_client.chat(
            [{"role": "user", "content": summary_prompt}],
            tools=None,
            source=source,
        )
        return response.get("content", "").strip()
    except Exception:
        return ""


if __name__ == "__main__":
    pass
