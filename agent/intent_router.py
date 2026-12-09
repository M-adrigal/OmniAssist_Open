"""需求分诊：确定性规则判断，结果硬接管本轮工具集。

设计取舍（2026-11-29 重写）
--------------------------
旧实现在主对话前调一次大模型做"类型+形态"分类，结果只注入一句
「供参考，仍以用户最新这句为准」——没人按它执行：关键词筛工具那一层
根本不读它，主提示词照样把三套路由规则全发一遍。等于多花一次模型调用
与 1–3 秒延迟，换来零收益。

现在改成两层，且两层用同一份判断：
1. ``classify(message)``：纯规则，零模型调用、零延迟。给「回答/生成/
   外部平台/技能/实时信息」五类 + 生成类形态。拿不准按"回答"保守处理。
2. ``select_tools(...)``：分诊结果**硬决定**本轮下发哪些工具。用户显式
   勾选的技能/智能体、该用户专属工具（u{uid}__ 前缀）强制保留，绝不被
   分诊误伤。

失败一律降级到"少砍工具"而不是"少给工具"：宁可多给几个工具浪费 token，
也不能把用户真正需要的工具砍掉导致任务做不出来。
"""

import re

_TYPE_LABELS = {
    1: "回答", 2: "生成", 3: "外部平台", 4: "技能", 5: "实时信息",
}
_VALID_SHAPES = {"word", "excel", "ppt", "pdf", "html", "text", "无"}

# ---- 类型识别规则（按优先级从上到下，命中即停）----
# 外部平台：要接/操作别的服务。放在最前，避免"帮我连飞书做个表"被判成生成。
_RE_EXTERNAL = re.compile(
    r"飞书|lark|notion|github|gitlab|邮箱|gmail|钉钉|企业微信|"
    r"\bmcp\b|接入|连接|对接|配置.{0,6}服务|授权|oauth|webhook|"
    r"加一个服务|添加服务|工具清单|配置清单",
    re.IGNORECASE,
)
# 实时信息：要"最新/现在/今天"的外部事实。
_RE_REALTIME = re.compile(
    r"新闻|股价|行情|汇率|天气|最新|实时|近期|今日|今天.{0,8}(多少|怎么|怎么样|有)|"
    r"版本|发布|查证|核实|教程|对比|评测|排名|(是|有)否存在|现在.{0,6}(价格|情况)",
    re.IGNORECASE,
)
# 技能：明确的现成内置能力。
_RE_SKILL = re.compile(
    r"算一下|计算|加减乘除|几号|星期|农历|阴历|生肖|天干地支|八字|"
    r"数.{0,3}字|字数|读(一下|取)?.{0,10}(网址|网页|链接)|抓取.{0,10}(页|网址|链接)",
    re.IGNORECASE,
)
# 生成：要一份能打开/下载的东西。
_RE_GENERATE = re.compile(
    r"生成|做一[个份]|做个|写一份|写一[个篇]|存成|保存成|导出|转成|"
    r"\bword\b|\bexcel\b|\bppt\b|\bpdf\b|表格|文档|报告|合同|论文|"
    r"幻灯片|演示|页面|网页|网站|看板|仪表盘|可视化|应用|小工具|游戏|"
    r"markdown|\bmd\b|笔记|清单|纪要|文案|方案|\bhtml\b|文件|"
    r"(?:没|没有|看不到).{0,8}(?:文件|页面|游戏|应用|结果|图表|表格)|"
    r"文件呢|文件在哪|打不开|重新生成|再生成|改一下|修改一下|修复",
    re.IGNORECASE,
)

# 生成形态（按优先级；"看板/页面"优先于"数据/表格"，避免看板被判成 Excel）
_SHAPE_RULES = [
    ("html", re.compile(r"页面|网页|网站|看板|仪表盘|可视化|应用|小工具|游戏|交互|能点|按钮|\bhtml\b|前端", re.I)),
    ("word", re.compile(r"\bword\b|文档|报告|合同|论文|说明书|纪要|方案|文案", re.I)),
    ("excel", re.compile(r"\bexcel\b|表格|清单|数据表|透视|\bxlsx\b|\bcsv\b", re.I)),
    ("ppt", re.compile(r"\bppt\b|幻灯片|演示|课件", re.I)),
    ("pdf", re.compile(r"\bpdf\b", re.I)),
    ("text", re.compile(r"markdown|\bmd\b|笔记|纯文本|代码|配置|日志|\byaml\b|\bjson\b|\bxml\b", re.I)),
]

# ---- 工具分组（从注册表真实工具名反推，不新增第二份名单的风险面）----
# 常驻基础：只读/无副作用，砍掉只会让简单问答缺能力。
_BASE_TOOLS = {"calculate", "count_chinese", "convert_lunar", "get_datetime", "fetch_url"}
_SAVE_TOOLS = {"save_word", "save_excel", "save_ppt", "save_pdf", "save_text"}
_SEARCH_TOOLS = {"web_search"}
_MCP_MANAGE_TOOLS = {"mcp_list", "mcp_probe", "mcp_add"}

# 文档类任务（word/excel/ppt/pdf）只给真正用得上的工具。
# 48 个工具全下发既占 prompt，也让模型在「读文件 / 探查 / 写文件」之间摇摆；
# 2026-12-08 实测这类任务 25 次调用里一半是无关能力与终端探查。
_DOC_SHAPES = {"word", "excel", "ppt", "pdf"}
_DOC_TOOLS = (_SAVE_TOOLS | {
    "read_text", "read_uploaded_document", "list_workspace_files",
    "list_skill_files", "read_skill_file", "write_skill_file", "compare_docx",
    "get_datetime", "calculate", "fetch_url", "web_search",
    # 文档任务里也常伴随「做个技能处理这类文档」，技能维护工具不能被误砍
    "create_user_skill", "update_user_skill", "delete_user_skill",
    "list_user_skills", "restore_user_skill", "sync_skills_to_db",
    "install_skill_template",
})
_SECRET_TOOLS = {"declare_secret", "list_user_secrets"}
# 改动2：运营/诊断/维护类工具移出对话主路，只有用户明确提及时才注入。
_REVIEW_TOOLS = {"review_recent_tasks", "analyze_and_suggest"}
_KEYWORD_TOOLS = {"update_intent_keywords"}
_MAINTENANCE_TOOLS = {
    "create_user_skill", "update_user_skill", "delete_user_skill",
    "list_user_skills", "restore_user_skill", "list_trashed_skills",
    "cleanup_trashed_skills", "sync_skills_to_db", "install_skill_template",
}
_DIAG_TOOLS_PREFIX = "diag_"

# 按需组的触发词：只有请求里出现这些词，才把对应组放进工具集。
_RE_REVIEW = re.compile(r"复盘|执行记录|任务记录|优化建议|失败模式|最近的任务", re.I)
_RE_DIAG = re.compile(r"日志|诊断|报错|错误|服务状态|检查环境|数据库查询|排查", re.I)
_RE_KEYWORD = re.compile(r"关键词|意图关键词", re.I)
# 技能维护：**按名词触发**，不信枚举的动词短语。
#
# 2026-12-03 事故：「帮我做一个可以输入股票代码……的 skill」没有命中
# 「创建技能 / 建一个…技能」这类短语，维护工具被整组砍掉，模型手里没有
# create_user_skill，只能把 SKILL.md 写成工作区文件并让用户自己上传——
# 用户看到的是「技能自动生成功能不管用了」。
# 枚举动词永远漏（做一个 / 加个 / 学会 / 换个写法 / 英文 skill），而漏一次
# 就是核心功能静默失效；这组只有 9 个工具，多给一组只是多几千 token。
# 因此改为「只要提到技能 / skill 就整组放回」，字面词仅用于不含名词的
# 维护说法（回收站、模板安装）。
_RE_MAINTENANCE = re.compile(
    # 英文写 skill 时前后常直接贴中文（「做一个skill」「…的skill吧」），
    # \b 在中文与 ASCII 之间不成立，别用词边界。
    r"技能|skill|回收站|安装.{0,10}模板",
    re.I,
)
_RE_MCP_MANAGE = re.compile(
    r"\bmcp\b|接入|连接|对接|配置.{0,6}服务|授权|oauth|密钥|secret|"
    r"api.?key|token|密码|飞书|lark|notion|github|钉钉|企业微信|邮箱|"
    r"工具清单|配置清单|哪些服务|服务为什么",
    re.I,
)
_RE_SECRET = re.compile(r"密钥|凭据|secret|api.?key|token|密码", re.I)


# 用户明确要求本轮不要调工具/不要再调某个调试动作。
# 这不是分诊提示，而是硬开关：命中后上层直接下发 tools=[]，模型只能回答。
_NO_TOOL_DIRECTIVE = re.compile(
    r"(?:不要|不用|别再|不要再|停止|禁止)(?:再)?(?:调用|使用|执行|运行|跑|调|改|动|碰)"
    r"[^。；\n]{0,16}(?:工具|命令|终端|脚本|ocr|模板)"
    r"|(?:不要|别|不用)(?:调用|用)?工具"
    r"|(?:停止|别再|不要)调试",
    re.IGNORECASE,
)


def forbids_tools(message: str) -> bool:
    """用户是否明确要求本轮不使用工具。"""
    return bool(_NO_TOOL_DIRECTIVE.search(message or ""))


def classify(message: str) -> dict | None:
    """纯规则判断用户需求类型与形态。空消息返回 None（调用方降级）。"""
    if not message or not str(message).strip():
        return None
    text = str(message).strip()
    shape = "无"
    if _RE_EXTERNAL.search(text):
        kind = 3
    elif _RE_REALTIME.search(text):
        kind = 5
    elif _RE_SKILL.search(text):
        kind = 4
    elif _RE_GENERATE.search(text):
        kind = 2
        for candidate, pattern in _SHAPE_RULES:
            if pattern.search(text):
                shape = candidate
                break
    else:
        kind = 1
    return {
        "type": kind,
        "label": _TYPE_LABELS[kind],
        "shape": shape,
        "basis": "规则分诊",
    }


def parse_verdict(text: str) -> dict | None:
    """兼容旧格式：把模型风格的 '类型=2｜形态=html' 解析成判断。

    现在主流程不再调模型，保留此函数仅为兼容历史调用/测试；格式漂移时
    返回 None（降级），不影响对话。
    """
    if not text:
        return None
    t = str(text).strip().replace("｜", "|").replace("＝", "=").replace("：", ":")
    m = re.search(r"类型\s*[=:]\s*([1-5])", t)
    if not m:
        return None
    kind = int(m.group(1))
    m_shape = re.search(r"形态\s*[=:]\s*([\w]+)", t)
    shape = (m_shape.group(1).lower() if m_shape else "无")
    if shape not in _VALID_SHAPES:
        shape = "无"
    return {"type": kind, "label": _TYPE_LABELS[kind], "shape": shape, "basis": "兼容解析"}


def _is_personal_tool(name: str) -> bool:
    """用户专属工具（MCP 工具、用户技能脚本）默认保留，不被分诊误砍。"""
    return bool(re.match(r"^u\d+__", name or ""))


def select_tools(message: str, verdict: dict | None, all_specs: list,
                 force_names: set = None, is_admin: bool = False) -> list:
    """分诊结果硬决定本轮工具集。

    策略是「按组做减法」而不是「白名单做加法」：未知工具（MCP、用户技能）
    默认保留，避免新增能力因为不在分类表里而永远下发不出来——这正是旧
    关键词筛选的致命伤。

    Args:
        message: 用户本轮输入（用于按需组的触发词）。
        verdict: classify() 的判断；None 表示降级（只砍运营类，其余全给）。
        all_specs: 已过滤禁用项后的全部工具 spec。
        force_names: 必须保留的工具名（用户显式勾选的技能/智能体工具）。
        is_admin: 管理员才可能拿到 diag_* 工具。

    Returns:
        本轮真正下发给模型的工具 spec 列表。
    """
    if not all_specs:
        return all_specs

    text = str(message or "")
    force = set(force_names or ())
    kind = verdict.get("type") if verdict else None

    # 按类型决定要砍的组。回答类砍得最多（它本不该调工具）。
    #
    # ⚠️ save_* 一律不砍：2026-11-29 的「镜头有点问题，需要修改一下」被判成
    # 「回答」，save_text 被从工具集里摘掉，模型没有写文件的能力，却照样在
    # 回答里说「文件已生成：xxx-v2.html」——用户看到产出文件凭空消失。
    # 分诊的原则是「宁可多给几个工具，也不能把任务真正需要的砍掉」，保存类
    # 正是最不能被误伤的一组：用户说「改一下」时，他指的是改文件，不是聊天。
    drop = set()
    # 搜索是很多“回答/生成”需求的真实主路径：问最新事实、先查再写、
    # 核实链接都需要它。不在分诊层砍；请求层明确关闭联网时再移除。
    if kind == 1:
        drop |= _MCP_MANAGE_TOOLS
    elif kind == 2:
        drop |= _MCP_MANAGE_TOOLS | _SECRET_TOOLS
    elif kind == 3:
        pass
    elif kind == 4:
        drop |= _MCP_MANAGE_TOOLS
    elif kind == 5:
        drop |= _MCP_MANAGE_TOOLS | _SECRET_TOOLS

    # 委派类工具：只有用户显式勾选智能体，或请求里出现明确的委派词时才给。
    # delegate_parallel / delegate_dynamic 同此规则。
    _RE_DELEGATE = re.compile(
        r"委派|交给|让.*专家|多个专家|并行|分工|子智能体|拆解.*任务|"
        r"(?:临时|创建|新建|定义).{0,16}(?:专家|智能体|角色|agent)|"
        r"(?:专家|智能体).{0,8}(?:写|做|分析|回答|处理)",
        re.I,
    )
    keep_delegate = bool(force) or bool(_RE_DELEGATE.search(text)) or kind == 3
    # 用户在消息里直接点名某个智能体（"用 my_writer 写一段"）也要保留，
    # 否则只有从面板勾选才能用，自然语言里提名字反而失效。
    if not keep_delegate:
        for _spec in all_specs:
            _n = _spec.get("function", {}).get("name", "")
            if _n.startswith("delegate_") and len(_n) > 9 and _n[9:].lower() in text.lower():
                keep_delegate = True
                break

    # 运营/诊断/维护/关键词：默认全砍，明确提及才放行（改动2 + 改动3）。
    if not _RE_REVIEW.search(text):
        drop |= _REVIEW_TOOLS
    if not _RE_DIAG.search(text):
        drop |= {s["function"]["name"] for s in all_specs
                 if s.get("function", {}).get("name", "").startswith(_DIAG_TOOLS_PREFIX)}
    if not _RE_KEYWORD.search(text):
        drop |= _KEYWORD_TOOLS
    if not _RE_MAINTENANCE.search(text):
        drop |= _MAINTENANCE_TOOLS
    # 外部平台类必须保留 mcp_* 工具（它是这类需求的主路径），不能用通用
    # 触发词二次砍掉——否则「帮我连飞书」分诊对了、工具却没了。
    if kind != 3 and not _RE_MCP_MANAGE.search(text):
        drop |= _MCP_MANAGE_TOOLS
    if kind != 3 and not _RE_SECRET.search(text):
        drop |= _SECRET_TOOLS
    if not is_admin:
        drop |= {s["function"]["name"] for s in all_specs
                 if s.get("function", {}).get("name", "").startswith(_DIAG_TOOLS_PREFIX)}

    result = []
    for spec in all_specs:
        name = spec.get("function", {}).get("name", "")
        if name in force or _is_personal_tool(name):
            result.append(spec)
            continue
        if name.startswith("delegate_"):
            if keep_delegate:
                result.append(spec)
            continue
        if name in drop:
            continue
        result.append(spec)

    # 文档类任务再做一次白名单收口：只留文档读写/保存/对照与基础查询。
    # 用户技能工具（_is_personal_tool）与显式勾选始终保留，避免误伤。
    shape = (verdict or {}).get("shape")
    if kind == 2 and shape in _DOC_SHAPES:
        narrowed = []
        for spec in result:
            name = spec.get("function", {}).get("name", "")
            if name in _DOC_TOOLS or name in force or _is_personal_tool(name):
                narrowed.append(spec)
        result = narrowed
    return result


def needs_mcp_context(message: str, verdict: dict | None) -> bool:
    """是否值得为本轮注入 MCP 使用规则（~580 字符）。

    分诊判为外部平台类，或消息里出现接入/密钥/服务清单类词时才需要。
    与 select_tools 里的按需组判据同源，避免两处语义漂移。
    """
    if verdict and verdict.get("type") == 3:
        return True
    return bool(_RE_MCP_MANAGE.search(str(message or "")))


def build_hint(verdict: dict | None) -> str:
    """兼容旧调用：已不再注入主提示词（分诊现在硬接管工具集，不靠文字软提示）。

    保留函数与测试契约；主流程不再调用它。
    """
    return ""
