import json
import os
import inspect

# 系统技能里真正会写磁盘/执行命令的例外；其余系统技能仍按只读处理。
_SYSTEM_WRITE_SKILLS = {
    "save_word", "save_excel", "save_pdf", "save_ppt", "save_text", "use_vendor",
}
_SYSTEM_EXEC_SKILLS = {"run_command"}


def classify_skill_risk(script) -> tuple:
    """根据技能执行模式与来源判定工具的审批风险。

    这是风险分级的**唯一真相源**：主进程注册系统/用户技能、子 Agent 注册内部
    工具都调用它。历史上它只活在 server/main.py 里，子 Agent 另走一套默认
    safe 的注册路径 —— 同一个脚本在主对话里要审批、进了子 Agent 就静默执行，
    这个落差正是 2026-11-27 补的洞。

    Returns:
        (risk_level, require_approval, risk_description)
    """
    mode = getattr(script, "execution_mode", "local_execution")
    is_sys = getattr(script, "is_system", True)
    if mode == "local_execution":
        if is_sys:
            # 系统技能不是天然只读：save_* / use_vendor 会落盘，run_command 会执行
            # 命令。过去一律按 read 放行，导致工作区模式下写文件不弹审批，
            # 只读模式下 run_command 还能用 tee 绕过写边界。
            _name = str(getattr(script, "name", "") or "")
            if _name in _SYSTEM_WRITE_SKILLS:
                # 工作区内的生成/修改直接放行；删除/安装仍由终端策略逐项拦截。
                return ("write", False, "系统技能：生成/覆盖工作区文件")
            if _name in _SYSTEM_EXEC_SKILLS:
                # run_command 的沙箱命令白名单本身已排除 rm/安装器；写文件直接放行。
                return ("exec", False, "系统技能：执行沙箱命令")
            return ("read", False, "系统技能：在沙箱中执行自定义代码（已隔离）")
        return ("exec", True, "执行你自定义的 Python 代码（沙箱隔离，执行前需你确认）")
    if mode == "http_request":
        if is_sys:
            return ("read", False, "系统技能：向外部接口发起请求")
        return ("write", True, "向外部地址发起自定义请求（执行前需你确认）")
    return ("safe", False, "")


class ToolRegistry:
    """工具注册管理类，用于注册、管理和执行工具"""

    def __init__(self):
        """初始化 ToolRegistry，创建空的工具字典"""
        self.tools = {}

    def register_tool(self, name, description, parameters, func,
                      risk_level: str = "safe", risk_description: str = None,
                      require_approval: bool = None,
                      block_during_stream: bool = False,
                      skill_name: str = None, skill_version: int = 1,
                      skill_code_hash: str = "", skill_manifest: dict = None):
        """注册一个工具

        Args:
            name (str): 工具名称
            description (str): 工具描述
            parameters (dict): JSON Schema 格式的参数定义
            func (callable): 可调用的函数对象
            risk_level (str): 风险等级 safe/read/write/exec/admin，决定是否需要审批
            risk_description (str): 人类可读的风险说明模板，可用 {arg} 占位填充参数
            require_approval (bool|None): 显式覆盖是否需审批；None 时按 risk_level 推断
                （write/exec/admin 默认需审批，safe/read 不需）
            block_during_stream (bool): 该工具会终止当前服务进程（如重启服务），
                禁止在流式响应生成期间执行——否则服务会在自己输出到一半时被杀，
                导致生成器损坏（generator already executing）且本轮上下文全部丢失。
                典型事故：2026-10-23 Agent 在流式中调 diag_restart_service。
        """
        self.tools[name] = {
            "name": name,
            "description": description,
            "parameters": parameters,
            "function": func,
            "risk_level": risk_level,
            "risk_description": risk_description,
            "require_approval": require_approval,
            "block_during_stream": block_during_stream,
            "skill": ({
                "name": skill_name,
                "version": int(skill_version or 1),
                "code_hash": str(skill_code_hash or ""),
                "manifest": skill_manifest or {},
            } if skill_name else None),
        }

    def get_all_openai_specs(self):
        """获取符合 OpenAI 要求的工具列表

        Returns:
            list: 每个工具格式为 {"type": "function", "function": {...}}
        """
        specs = []
        for tool in self.tools.values():
            specs.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["parameters"]
                }
            })
        return specs

    def execute(self, name, arguments: dict, user_id: int = None, public_id: str = None,
                usage_sink=None, session_id: str = None) -> str:
        """根据工具名和参数执行对应的函数

        Args:
            name (str): 工具名称
            arguments (dict): 参数字典
            user_id (int): 可选，当前用户内部整数 ID，用于权限判定 / DB 关联
            public_id (str): 可选，当前用户对外不透明 ID，用于文件输出隔离
            usage_sink (callable): 可选，本次请求的 token 用量回传钩子。
                工具内部若间接调用了模型（子 Agent 委派、技能模拟执行、HTTP 结果整理），
                用的都是全局 LLM 客户端（没有 per-request 的 sink）。在此处把钩子
                绑到当前线程，这些子调用就能正确归因，不会漏记。

        Returns:
            str: 执行结果的字符串形式，出错时返回错误信息
        """
        if name not in self.tools:
            return f"Error: Tool '{name}' not found"
        
        try:
            # 注入可信上下文参数（_user_id / _public_id）。注意：仅当目标函数声明接受时才注入，
            # 否则直调函数（如 _web_search_tool、各 lambda）未声明 _public_id 时会抛
            # `got an unexpected keyword argument '_public_id'`。
            # agent_pool._make_tool_func 与 create_local_executor 的 executor 均为 **kwargs 形式，
            # 会接收并自行 pop 这两个参数，再将其转发给沙箱用于文件隔离。
            func = self.tools[name]["function"]
            call_args = dict(arguments)
            injected = {}
            if user_id is not None:
                injected['_user_id'] = user_id
            if public_id is not None:
                injected['_public_id'] = public_id
            if session_id is not None:
                injected['_session_id'] = session_id
            if injected:
                try:
                    params = inspect.signature(func).parameters
                    accepts_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                except (ValueError, TypeError):
                    accepts_var_kw = True
                    params = {}
                for k, v in injected.items():
                    if accepts_var_kw or k in params:
                        call_args[k] = v
            if usage_sink is not None:
                from agent.llm import usage_scope
                with usage_scope(usage_sink):
                    result = func(**call_args)
            else:
                result = func(**call_args)
            if isinstance(result, dict):
                return json.dumps(result, ensure_ascii=False)
            return str(result)
        except Exception as e:
            return f"Error executing tool '{name}': {str(e)}"

    def load_from_json(self, filepath, func_mapping):
        """从 JSON 文件加载工具定义并注册

        Args:
            filepath (str): JSON 文件路径
            func_mapping (dict): 函数名到函数对象的映射字典
        """
        with open(filepath, 'r', encoding='utf-8') as f:
            tools_data = json.load(f)
        
        for tool_data in tools_data:
            name = tool_data["name"]
            if name in func_mapping:
                self.register_tool(
                    name=name,
                    description=tool_data["description"],
                    parameters=tool_data["parameters"],
                    func=func_mapping[name]
                )

    def unregister_tool(self, name: str) -> bool:
        """从注册中心移除一个工具

        Args:
            name: 工具名称

        Returns:
            bool: 移除成功返回 True，工具不存在返回 False
        """
        if name in self.tools:
            del self.tools[name]
            return True
        return False

    def list_tools(self) -> dict:
        """列出所有已注册的工具及其描述

        Returns:
            dict: {tool_name: {"description": str, "parameters": dict, ...}}
        """
        return {
            name: {
                "description": info.get("description", ""),
                "parameters": info.get("parameters", {}),
            }
            for name, info in self.tools.items()
        }

    # ===== 风险 / 审批 相关 =====

    def needs_approval(self, name: str, args: dict = None) -> bool:
        """该工具执行前是否需要用户确认。"""
        t = self.tools.get(name)
        if not t:
            return False
        ra = t.get("require_approval")
        if ra is not None:
            return bool(ra)
        return t.get("risk_level", "safe") in ("write", "exec", "admin")

    def get_risk_level(self, name: str) -> str:
        return self.tools.get(name, {}).get("risk_level", "safe")

    def blocks_during_stream(self, name: str) -> bool:
        """该工具是否禁止在流式响应生成期间执行（会终止服务进程的工具）。"""
        return bool(self.tools.get(name, {}).get("block_during_stream", False))

    def describe_tool_risk(self, name: str, args: dict) -> str:
        """生成人类可读的风险说明（用参数填充模板，失败回退到工具描述）。"""
        t = self.tools.get(name, {})
        template = t.get("risk_description")
        if template and isinstance(args, dict):
            try:
                return template.format(**args)
            except Exception:
                return template
        return t.get("description", name)


if __name__ == "__main__":
    pass
