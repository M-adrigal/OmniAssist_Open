"""复合任务规划（按需触发，2026-11-29）。

为什么是"按需"
--------------
主流多智能体实测：多智能体会吃掉约 15 倍 token；自用场景里多数消息是单步
问答或单产物生成，给每句话都派规划师是净亏。所以这里用**确定性规则**先判
是否为复合任务，只有明确命中才多花一次轻量模型调用做拆解；其余一律跳过。

触发判据（命中任一即规划）：
- 用户明确要求拆解/规划/分步/先…再…/分几步/并行/同时做
- 一次要多个不同形态的产物（"既要 Word 又要网页"/"报告加表格再加 PPT"）
- 明确的多子任务列举（"分别…和…"、"A 和 B 都做"）

任何超时/报错/解析失败一律静默降级：主 Agent 提示词本身就能处理多步任务，
规划只是让它少漏步骤，不是必需依赖。
"""
import os
import re
import yaml
import concurrent.futures

from agent.logger import get_logger

logger = get_logger("planner")

_PROFILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "profiles", "planner.yaml"
)
_TIMEOUT = 8
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2)

# 明确的多步骤/并行信号
_RE_EXPLICIT = re.compile(
    r"分[几步]|拆解|规划一下|先.{1,30}再|第一步|步骤|并行|同时(做|生成|处理)|"
    r"分别|各自|一条龙|一套|全流程|帮我安排|怎么安排|列个计划|做个计划",
    re.I,
)
# 多产物信号：一句话里点名了两种以上不同形态
_SHAPE_WORDS = (
    ("word", re.compile(r"\bword\b|文档|报告|合同|论文", re.I)),
    ("excel", re.compile(r"\bexcel\b|表格|清单|数据表", re.I)),
    ("ppt", re.compile(r"\bppt\b|幻灯片|演示|课件", re.I)),
    ("pdf", re.compile(r"\bpdf\b", re.I)),
    ("html", re.compile(r"页面|网页|网站|看板|仪表盘|可视化|应用|小工具", re.I)),
)


def should_plan(message: str, verdict: dict | None = None) -> bool:
    """是否值得为这句话多花一次规划调用。保守规则，宁可不规划。"""
    text = str(message or "")
    if not text.strip() or text.strip().startswith("/"):
        return False
    if _RE_EXPLICIT.search(text):
        return True
    kinds = [name for name, pat in _SHAPE_WORDS if pat.search(text)]
    return len(kinds) >= 2


def load_system_prompt() -> str:
    try:
        with open(_PROFILE_PATH, "r", encoding="utf-8") as f:
            profile = yaml.safe_load(f) or {}
        return (profile.get("system_prompt") or "").strip()
    except Exception as e:
        logger.warning(f"读取 planner 配置失败: {e}")
        return ""


def _call(llm, sys_prompt: str, message: str) -> str:
    resp = llm.chat(
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": message},
        ],
        tools=None,
        temperature=0,
        source="planner",
    )
    return (resp.get("content") or "") if isinstance(resp, dict) else ""


def make_plan(llm, message: str) -> str:
    """同步生成短计划。失败/超时返回空串（调用方跳过注入）。"""
    if not llm or not should_plan(message):
        return ""
    sys_prompt = load_system_prompt()
    if not sys_prompt:
        return ""
    try:
        future = _EXECUTOR.submit(_call, llm, sys_prompt, message)
        raw = future.result(timeout=_TIMEOUT)
    except concurrent.futures.TimeoutError:
        logger.warning(f"任务规划超时（>{_TIMEOUT}s），跳过")
        return ""
    except Exception as e:
        logger.warning(f"任务规划失败，跳过: {e}")
        return ""

    # 只保留形如 "1. xxx" / "1）xxx" / "- xxx" 的行，最多 5 条；挡住模型夹带
    # 的前后废话和超长行，避免把一大段正文塞回系统提示词。
    lines = []
    for ln in (raw or "").splitlines():
        ln = ln.strip()
        if re.match(r"^(\d+[\.、)）]|-)\s*.+", ln):
            lines.append(re.sub(r"^(\d+[\.、)）]|-)\s*", "", ln)[:80])
        if len(lines) >= 5:
            break
    if not lines:
        return ""
    logger.info(f"[PLANNER] 生成 {len(lines)} 步计划")
    return "\n".join(f"{i}. {t}" for i, t in enumerate(lines, 1))


def build_plan_hint(plan: str) -> str:
    """把计划转成注入主提示词的短段。空计划不注入。"""
    if not plan:
        return ""
    return (
        "\n\n【本轮任务规划·执行时请逐条完成，避免漏项】\n"
        + plan
        + "\n（以上是步骤建议；用户的最新要求优先，不必照搬与需求无关的步骤。）"
    )
