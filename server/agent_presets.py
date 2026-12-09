"""Agent 预设：标准模式 / PTC 模式。

预设是「Agent 怎么用工具」的工作方式，不是模型参数：
- standard：每个工具直接下发给模型，由模型一轮一次调用（当前默认行为）。
- ptc：只下发 run_code，模型写 Python 程序，程序里通过生成的 SDK 调用工具；
  结果先在程序内筛选/聚合，再把最终产出交给模型。

文案只在这里维护一份，设置页与详情弹窗都从 GET /api/agent-presets 取。
"""

from __future__ import annotations

STANDARD = {
    "id": "standard",
    "name": "标准模式",
    "tag": "新任务默认",
    "slug": "standard",
    "summary": "处理代码、文件和资料，适合大多数任务。Agent 会按需使用检索、编辑和终端等工具。",
    "sections": [
        {
            "title": "工作方式",
            "body": (
                "Agent 直接调用工具来读写文件、检索资料和执行终端命令。包含 Skills、计划、"
                "目标、子 Agent、工作流、插件管理和上下文压缩等能力。\n\n"
                "对于平台相关问题以及你要求的插件或预设工作，platform_help 会引导 Agent "
                "查阅已安装的文档和源码；其指令仅在相关时加载。"
            ),
        },
        {
            "title": "什么时候选",
            "body": (
                "日常编程、文件处理和资料整理可以从这里开始。标准模式也能编写脚本、批量处理"
                "文件；PTC 改变的是工具调用方式，批量任务并不必须使用 PTC。"
            ),
        },
    ],
    "examples": [
        {
            "title": "修复一个问题",
            "prompt": "搜索表单连续提交两次后，结果会消失。请定位原因、修复问题并运行相关测试，最后说明原因和修改内容。",
            "expected": "代码修改、相关测试结果，以及问题原因说明。",
        },
        {
            "title": "整理项目资料",
            "prompt": "阅读项目中的 Markdown 记录，整理已经达成的结论和仍待确认的问题，并附上对应文件链接。",
            "expected": "一份带来来源引用的总结，方便回到原文核对。",
        },
    ],
    "prompt": "",
    "tool_mode": "direct",
}

PTC = {
    "id": "ptc",
    "name": "PTC 模式",
    "tag": "内置",
    "slug": "ptc",
    "summary": "包含标准模式的所有能力，更适合批量调用工具，并对结果进行筛选、整理、去重、统计或汇总的任务。",
    "sections": [
        {
            "title": "怎样调用工具",
            "body": (
                "PTC 是 Programmatic Tool Calling，即通过程序调用工具。Agent 通过 run_code "
                "编写 Python 程序，使用生成的工具 SDK 发起调用。程序可以组织循环、条件判断、"
                "错误处理，以及适合并发执行的调用。"
            ),
        },
        {
            "title": "哪些结果交给模型",
            "body": (
                "工具返回的数据先交给程序，经过筛选、计算或合并，再通过输出或返回值交给模型；"
                "图片结果会另行附加。程序中的工具调用仍会被记录，也仍受工具权限约束。"
            ),
        },
        {
            "title": "与标准模式的区别",
            "body": (
                "两种模式都能编程、批量处理文件。标准模式直接向模型提供各个工具；PTC 让模型"
                "用代码组织工具调用。当前 PTC 预设不启用工作流和插件管理工具，速度与 token "
                "用量取决于具体任务与结果处理方式。"
            ),
        },
    ],
    "examples": [
        {
            "title": "批量检查配置文件",
            "prompt": (
                "检查 configs/ 下所有 JSON 文件，按照 schema.json 找出缺失字段和不合法的值。"
                "每个问题写成 CSV 中的一行；读取失败的文件也记入报告，继续检查其余文件。保留原文件。"
            ),
            "expected": "问题汇总和一份 CSV 报告。程序可以对多份文件执行相同检查，处理单个文件的失败，再汇总结果。",
        },
        {
            "title": "汇总错误日志",
            "prompt": (
                "分析 logs/ 下的日志，按服务和错误类型统计次数，列出出现最多的十类错误，"
                "每类保留一条示例。完整统计另存为 CSV。"
            ),
            "expected": "高频错误摘要和完整统计表。中间数据可以先在程序中聚合，再把汇总交给模型。",
        },
    ],
    "prompt": (
        "\n\n【PTC 模式】本轮你只能使用 run_code 工具。把任务写成一段 Python 程序，"
        "在程序里使用 `import omni_tools` 调用平台工具（如 omni_tools.web_search(query=...)、"
        "omni_tools.save_word(filename=..., formatting=...)）。\n"
        "程序要求：\n"
        "1. 先读输入、再处理、最后打印/返回一份简洁结果（JSON 或文本），中间数据在程序内聚合；\n"
        "2. 对单个文件/条目的失败做 try/except，继续处理其余项，并在结果里记录失败原因；\n"
        "3. 需要写文件时调用 omni_tools 的 save_* 函数，路径用工作区相对路径；\n"
        "4. 不要尝试导入平台服务端模块或访问网络；工具调用都通过 omni_tools 完成；\n"
        "5. 程序打印的结果就是交给你的全部信息，所以只打印结论与必要样例，不要打印全量数据。"
    ),
    "tool_mode": "run_code",
}

PRESETS = [STANDARD, PTC]
_BY_ID = {p["id"]: p for p in PRESETS}
DEFAULT_PRESET = "standard"


def list_presets() -> list:
    """返回全部预设定义（深拷贝，防调用方改动常量）。"""
    import copy
    return copy.deepcopy(PRESETS)


def get_preset(preset_id: str) -> dict | None:
    p = _BY_ID.get(str(preset_id or "").strip())
    import copy
    return copy.deepcopy(p) if p else None


def normalize(preset_id: str) -> str:
    """非法/空值一律回落到标准模式。"""
    pid = str(preset_id or "").strip()
    return pid if pid in _BY_ID else DEFAULT_PRESET


def resolve_preset(user_id, session_id) -> dict:
    """解析本轮生效的预设：会话覆盖 > 用户默认 > 标准模式。"""
    from server.database import get_session_agent_preset, get_user_agent_preset
    pid = ""
    if session_id:
        try:
            pid = get_session_agent_preset(str(session_id)) or ""
        except Exception:
            pid = ""
    if not pid and user_id:
        try:
            pid = get_user_agent_preset(int(user_id)) or ""
        except Exception:
            pid = ""
    return get_preset(normalize(pid))
