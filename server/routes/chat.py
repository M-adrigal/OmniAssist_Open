"""聊天路由：HTTP/SSE 入口 + ReAct 循环。

实现按职责拆到了 server/chat/：
  events / tasks / deps / files          无业务状态的叶子
  turn / persistence / commands / search 本轮上下文、落库、命令、搜索
  streaming                              流式解析与线程池桥接
本文件只保留三件事：请求校验与任务桥接（5 个端点）、审批分类（_classify_tool_calls）、
以及主循环 _stream_chat（约 1,100 行，下一步拆 server/chat/loop.py）。

⚠️ 这里的导入同时充当 re-export：server/main.py、routes/sessions.py、memory.py、
avatar.py、approval.py 与 tests/test_* 仍从 server.routes.chat 取这些名字。
"""

import asyncio
import json
import os
import re
import time
import threading
import uuid
import zlib
from functools import partial
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from server.models import ChatRequest
from agent.intent_router import (
    classify as _classify_intent, select_tools as _select_tools_by_verdict,
    forbids_tools as _user_forbids_tools,
)
from agent.model_gateway import ModelGateway, thinking_mode_to_flags
from agent.logger import get_logger, set_context, clear_context
from agent.parallel_executor import ParallelToolExecutor, execute_gated
from agent.loop_guard import new_loop_state, evaluate as _eval_loop_guard, _call_signature
from server.user_tools import (
    ensure_user_tools as _ensure_user_tools,
    is_foreign_user_tool as _is_foreign_user_tool,
    resolve_tool_name as _resolve_tool_name,
    strip_prefix as _strip_tool_prefix,
)

router = APIRouter(prefix="/api/chat", tags=["chat"])
logger = get_logger("chat")

# 安全限制
MAX_MESSAGE_LENGTH = 10000      # 单条消息最大字符数

MAX_SESSION_TITLE_LENGTH = 200  # 会话标题最大字符数

# 生成应用时的视觉方向池：解决「每个应用都是深色底 + 蓝紫径向渐变」。
# 每轮按 session_id + 历史长度取一个方向，同一轮稳定、不同轮/不同会话会换。
_APP_VISUAL_DIRECTIONS = (
    "浅色纸感：米白/暖灰底，深墨文字，细边框与留白，不要渐变光斑。",
    "极简单色：纯白或纯黑底 + 一个高饱和强调色，大量留白，硬边界，不要装饰性渐变。",
    "深色单色科技：炭黑底 + 青绿或琥珀单色强调，细网格/噪点纹理，不要蓝紫大光斑。",
    "暖色复古：奶油、砖红、橄榄绿，衬线标题，轻微纸张纹理，避免冷色霓虹。",
    "冷色编辑风：雾蓝/灰蓝底，深蓝文字，杂志式分栏与细线分隔，不要发光渐变。",
    "高对比霓虹：黑底 + 荧光黄/青单色，粗硬边框，少量高亮，不要柔和径向渐变。",
    "玻璃拟态：浅色或中性底 + 半透明卡片与模糊，强调色避开默认蓝紫。",
    "自然大地色：沙色、苔绿、赤陶，圆角与柔和阴影，像实体材料而不是科技大屏。",
    "杂志排版：黑白为主 + 一个品牌色，大标题、严格网格、细线分隔，少用阴影。",
    "手绘涂鸦：纸张纹理、手写字体、胶带/贴纸和歪斜边框，颜色像马克笔。",
    "赛博终端：黑底、等宽字、荧光绿/琥珀、扫描线与命令行式布局。",
    "日系清新：白/浅木色底、低饱和绿/蓝、细线与大量留白，轻轻一层纹理。",
    "奢华暗金：深棕/黑底、香槟金、衬线标题、细金线和低对比阴影。",
    "孟菲斯波普：高饱和撞色、几何色块、粗黑边、错位阴影，拒绝性冷淡。",
    "数据仪表盘：深海军蓝/石墨底、单色数据强调、网格和等宽数字，信息密度高。",
    "水彩柔光：低饱和水彩晕染、圆角、留白和轻阴影，避免硬边与纯黑。",
)

# 用户明确提到风格/配色/背景时，种子只能让路：系统提示里先声明「以用户为准」。
_STYLE_HINT_RE = re.compile(
    r"(风格|配色|颜色|色调|背景|壁纸|深色|浅色|暗色|亮色|黑色|白色|蓝色|绿色|红色|紫色|金色|"
    r"简约|极简|复古|赛博|科技|可爱|卡通|手绘|杂志|玻璃|霓虹|像素|水彩|大地色|莫兰迪|"
    r"孟菲斯|暗黑|明亮|渐变|纹理|主题|dark|light|minimal|retro|neon|pastel|gradient|theme|style)",
    re.I,
)

from server.routes.auth import get_current_user
from server.stores.approval import approval_store
from server.stores.trust import trust_store, audit_log
from server.database import resolve_model_config
from server.agent_audit import agent_audit

from server.chat.commands import _handle_command
from server.chat.deps import _run_sync, get_dependencies, get_session_store
from server.chat.events import (
    _MAX_ANSWER, _MAX_SEARCH, _MAX_THOUGHT, _MAX_TOOL_RESULT,
    _content_to_text, _mask_tool_args, _redact_secrets,
    _sanitize_messages, _sanitize_search, _sanitize_tool_call, sse,
)
from server.chat.files import (
    _build_existing_output_files_prompt, _build_image_blocks,
    _collect_new_output_files, _snapshot_output_files, _snapshot_output_state,
    _split_output_images,
)
from server.chat.persistence import (
    _compress_if_needed, _generate_title, _load_session_messages,
    _persist_messages, _post_process_done, _save_assistant_message_immediate,
    _save_session_messages, _save_user_message_immediate,
)
from server.chat.search import (
    SCENARIO_CONFIG, _classify_query, _do_web_search, _do_web_search_deepseek,
)
from server.chat.streaming import (
    LLMIdleTimeout, _build_mcp_prompt, _extract_cached_tool_context,
    _split_thinking, _stream_llm_async,
)
from server.chat.tasks import (
    SessionTask, cleanup_old_tasks, get_all_task_statuses, get_running_task,
    remove_running_task, set_running_task,
)
from server.chat.turn import (
    _build_doc_index_prompt, _build_environment_prompt, _build_skill_context, _build_upload_index_prompt,
    _collect_selected_agents,
    _collect_selected_skills, _context_messages, _filter_disabled_tools,
    _focus_skill_names, _get_disabled_skills, _is_admin_user,
    _resolve_llm_client, _select_round_documents, _select_round_images,
)


def _is_role_exempt(user_id: int) -> bool:
    """角色级免确认：持有 tools:execute_sensitive 权限的角色可跳过敏感操作确认。

    通过数据库 permissions 表判断（role = user_type）。默认无此权限。
    """
    try:
        from server.database import get_user_role, check_permission
        role = get_user_role(user_id)
        return bool(role) and check_permission(role, "tools", "execute_sensitive")
    except Exception:
        return False


def _skill_manifest_summary(skill: dict) -> str:
    try:
        from agent import skill_manifest
        return skill_manifest.summary((skill or {}).get("manifest") or {})
    except Exception:
        return ""


def _approval_detail(tool: str, args: dict, workspace: str = "") -> str:
    """审批卡的人类可读上下文；不改变权限判断，只把“参数”翻译成“要做什么”。"""
    try:
        if tool in ("terminal_run", "terminal_write", "terminal_close"):
            cmds = args.get("commands") or args.get("command") or args.get("data") or ""
            if isinstance(cmds, (list, tuple)):
                cmd_text = "；".join(str(x) for x in cmds)
            else:
                cmd_text = str(cmds)
            cmd_text = cmd_text.replace("\n", " ").strip()
            if len(cmd_text) > 180:
                cmd_text = cmd_text[:180] + "…"
            try:
                from server.terminal_policy import classify_terminal_commands
                _p = classify_terminal_commands(cmds, workspace=workspace)
                reason = _p.get("reason") or ""
            except Exception:
                reason = ""
            return "执行位置：会话终端" + (f"（{reason}）" if reason else "") + \
                (f"；命令：{cmd_text}" if cmd_text else "")
        if tool in ("u1__query_weather", "query_weather"):
            city = args.get("city", "")
            days = args.get("days", 7)
            mode = args.get("mode", "all")
            return f"技能：和风天气；城市 {city}；{days} 天；模式 {mode}（沙箱内执行）"
        if tool.endswith("delete_user_skill") or tool == "delete_user_skill":
            return f"删除技能：{args.get('name', '')}（会移入可恢复备份，但当前会话看不到它）"
        if tool.endswith("declare_secret"):
            return f"声明待填写密钥：{args.get('key_name', '')}；值必须由用户填写"
        if tool in ("run_command",):
            return "在隔离沙箱中执行命令（不直接访问宿主家目录/数据库）"
    except Exception:
        pass
    return ""


def _approval_signature(name: str, args: dict) -> str:
    """审批记忆的签名：工具名 + 参数的稳定哈希（同参同操作才算同一个）。"""
    import hashlib
    try:
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        payload = str(args)
    return f"{name}:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]





# 访问范围硬边界：只读模式不给写/执行工具；工作区模式不给管理员/宿主机诊断工具。
_READ_BLOCK_PREFIXES = (
    "save_", "run_command", "terminal_run", "terminal_write", "terminal_close", "terminal_",
    "compose_image", "screenshot_app", "use_vendor", "browser_click",
    "browser_screenshot", "create_", "update_", "delete_", "restore_",
    "cleanup_", "install_", "mcp_add", "diag_",
)
_WORKSPACE_BLOCK_PREFIXES = ("diag_", "mcp_add", "restart_")


def _tool_in_access_scope(name: str, mode: str, is_admin: bool) -> bool:
    n = str(name or "")
    if mode == "read":
        return not any(n.startswith(p) for p in _READ_BLOCK_PREFIXES)
    if mode == "workspace":
        return not any(n.startswith(p) for p in _WORKSPACE_BLOCK_PREFIXES)
    return is_admin


def _classify_tool_calls(registry, tool_calls, session_id: str, user_id: int,
                         iteration: int = None, workspace: str = None) -> tuple:
    """把本轮工具调用分为（免审批， 待审批）两类。

    规则：
    - **自伤型**（block_during_stream，会终止服务进程）：一律进待审批并标
      selfharm —— 流中执行会自杀（2026-10-23 事故），且**永不进批准记忆**
      （否则批准重启一次 = 24 小时内可静默再重启）；
    - 需审批且「同工具+同参数」本会话已批准过 → 归入免审批（批量场景的关键），
      参数一变仍会询问；
    - 其余按注册表 risk_level 推断。

    抽成模块级函数的原因：分流规则曾以「逻辑副本」形式写在测试里，主逻辑改了
    副本没改，测试照样绿 —— 假绿比没有测试更糟。现在测试直接调这个真函数。
    """
    _safe, _pending = [], []
    for tc in tool_calls:
        _tname = tc["function"]["name"]
        _targs = json.loads(tc["function"]["arguments"])
        # 模型看到的是**剥掉前缀的短名字**（`demo__write_note` / `fetch_prices`），
        # 注册表里存的却是隔离用的键（`u12__demo__write_note`）。
        # 拿短名字直接查 needs_approval 会查不到 → 一律当成 safe → **该审的跳过审批**。
        # 所以先用注册表的解析函数换回键，再做风险判定；签名仍用短名字
        # （同一个人在同一个会话里，短名字就是唯一身份，换了反而会让「批准过的」失效）。
        _tkey = _resolve_tool_name(registry, _tname, user_id)
        # 终端快速通道（2026-12-01 放宽）：
        # - 工作区内写文件 / 跑 node/python / cat > .scratch/x / cp / mkdir 等
        #   生成与验证动作直接放行，不再几十次点「允许」；
        # - 删除、安装依赖、联网、提权、越出工作区、后台常驻仍走审批；
        # - terminal_write 只是向已启动的 PTY 写输入，除高危字样外也放行。
        if _tname in ("terminal_run", "terminal_write"):
            try:
                if _tname == "terminal_run":
                    from server.terminal_policy import classify_terminal_commands
                    _policy = classify_terminal_commands(
                        _targs.get("commands") or _targs.get("command") or "",
                        workspace=workspace,
                    )
                else:
                    from server.terminal_policy import classify_terminal_write
                    _policy = classify_terminal_write(_targs.get("data"), workspace)
            except Exception as e:
                _policy = {"auto_approve": False, "reason": f"策略判定失败: {e}"}
            if _policy.get("auto_approve"):
                _safe.append({"tc": tc, "name": _tname, "args": _targs})
                continue
        if registry.blocks_during_stream(_tkey):
            _pending.append({"tc": tc, "name": _tname, "key": _tkey, "args": _targs,
                             "sig": _approval_signature(_tname, _targs),
                             "selfharm": True})
            continue
        # 用户勾选「本轮同类后续都允许」后，只对非高危工具放行；
        # terminal_run / 删除 / 安装 / 联网类不进入这个范围。
        if (not registry.blocks_during_stream(_tkey)
                and _tname not in ("terminal_run", "terminal_write", "terminal_close")
                and not _tname.startswith(("delete_", "install_", "restart_"))
                and (approval_store.is_scope_allowed(session_id, user_id, _tname)
                     or approval_store.is_scope_allowed(session_id, user_id, _tkey))):
            _safe.append({"tc": tc, "name": _tname, "args": _targs})
            continue
        _tool_meta = registry.tools.get(_tkey, {}) if hasattr(registry, "tools") else {}
        _skill_meta = (_tool_meta or {}).get("skill") if isinstance(_tool_meta, dict) else None
        if _skill_meta:
            try:
                from server.stores import skill_trust
                if skill_trust.is_trusted(
                        user_id, _skill_meta.get("name", ""),
                        _skill_meta.get("version", 1), _skill_meta.get("code_hash", "")):
                    _safe.append({"tc": tc, "name": _tname, "args": _targs})
                    continue
            except Exception as e:
                logger.warning(f"读取 Skill 信任失败（按未信任处理）: {e}")

        if registry.needs_approval(_tkey, _targs):
            # 「同工具+同参数」本会话已批准过 → 不再重复打扰。
            # 批量场景（同一脚本逐个文件跑）用户批一次就够了；
            # 参数一变仍会询问，放行的只是用户批过的那个操作
            _asig = _approval_signature(_tname, _targs)
            if approval_store.is_allowed(session_id, user_id, _asig):
                _safe.append({"tc": tc, "name": _tname, "args": _targs})
                agent_audit.record_event(
                    "approval_remembered", session_id=session_id,
                    user_id=user_id, tool=_tname, iteration=iteration)
            else:
                _pending.append({"tc": tc, "name": _tname, "key": _tkey,
                                 "args": _targs, "sig": _asig,
                                 "skill": _skill_meta})
        else:
            _safe.append({"tc": tc, "name": _tname, "args": _targs})
    return _safe, _pending


def _run_deferred_tools(deferred: list, session_id: str, user_id: int,
                        iteration: int = None, pub_id: str = None,
                        registry=None, usage_sink=None):
    """在本轮流式响应完全结束、消息已落库之后，执行被推迟的自伤型工具。

    背景（2026-10-23 事故）：Agent 在流式生成途中调用 diag_restart_service，
    服务在输出到一半时把自己关掉 → 生成器损坏（generator already executing），
    该轮助手消息一条都没落库 → 用户刷新后上下文只剩自己的提问。

    推迟到此刻执行的意义：
      · 助手消息已写入 DB → 即使进程随即退出，本轮内容不会丢；
      · done 事件已发出 → 前端不会卡在"生成中"；
      · 审批仍走正常流程（该工具 risk_level=exec，本就需要用户确认）。
    """
    if not deferred:
        return
    for p in deferred:
        name = p.get("name")
        args = p.get("args") or {}
        _t0 = time.time()
        try:
            result = registry.execute(_resolve_tool_name(registry, name, user_id), args, user_id=user_id, public_id=pub_id,
                                      usage_sink=usage_sink, session_id=session_id)
        except Exception as e:
            result = f"Error executing tool '{name}': {e}"
        _dur = int((time.time() - _t0) * 1000)
        agent_audit.record_tool(
            session_id, user_id, name, arguments=args, result=result,
            error=isinstance(result, str) and result.startswith("Error"),
            duration_ms=_dur, iteration=iteration,
            risk_level=registry.get_risk_level(name) if registry else None,
            deferred=True,
        )
        logger.info(f"延迟工具执行完成 (session={session_id}, tool={name}, {_dur}ms)")


_HUMAN_ACTION_RE = re.compile(r"【需要你操作】([\s\S]{1,3000})")
# 方案二选一 / 路线 A/B / 安装依赖不是「离开对话才能完成」的外部动作，
# 不能生成 human_action 操作卡；否则用户会看到一张需要点「我已完成」的卡。
_HUMAN_ACTION_NOT_EXTERNAL = re.compile(
    r"二选一|路线\s*[AB]|方案\s*[AB]|npm\s+(?:pack|install)|安装依赖|下载后",
    re.IGNORECASE,
)


def _extract_human_action(text: str) -> str:
    """提取模型写给人类的真实外部操作清单；没有标记返回空串。"""
    m = _HUMAN_ACTION_RE.search(text or "")
    if not m:
        return ""
    content = m.group(1).strip()
    if _HUMAN_ACTION_NOT_EXTERNAL.search(content):
        return ""
    return content


async def _stream_chat(message: str, session_id: str = None, web_search: str = "off",
                    user_id: int = None, public_id: str = None, show_thought: bool = False,
                    selected_skills: list = None, uploaded_files: list = None,
                    selected_agents: list = None, hidden_user_message: bool = False):
    # 文件输出隔离使用对外不透明 public_id；缺失时回退到整数 user_id（兼容旧调用）
    pub_id = public_id if public_id is not None else user_id
    set_context(user_id=user_id, session_id=session_id)

    # Agent 预设：标准模式（直接给工具）/ PTC 模式（只给 run_code，程序里调工具）
    from server.agent_presets import resolve_preset
    _preset = resolve_preset(user_id, session_id)
    logger.info(f"[PRESET] {_preset['id']} (user={user_id}, session={session_id or '-'})")

    # ---- 需求分诊（确定性规则，零模型调用）----
    # 判断结果硬决定本轮工具集（见下方 _select_tools_by_verdict），不再只是
    # 一句「供参考」的软提示。旧实现为分诊多调一次大模型、慢 1–3 秒，且结果
    # 没人执行（关键词筛选那层根本不读它）——2026-11-29 改成规则后彻底去掉。
    # 斜杠命令不走模型，无需分诊。
    _verdict = _classify_intent(message) if not message.strip().startswith("/") else None
    logger.info(
        f"[ROUTER] 类型={_verdict['type']}({_verdict['label']}) "
        f"形态={_verdict['shape']}" if _verdict else "[ROUTER] 命令/空消息，跳过分诊"
    )

    # 角色级免确认（tools:execute_sensitive），整个对话只判定一次
    _role_exempt = _is_role_exempt(user_id)
    agent, _, registry, _, skill_registry = get_dependencies()
    store = get_session_store()

    # 仅记录元数据，不记录用户输入内容（避免敏感信息落入终端/日志文件）
    logger.info(f"收到消息 (user={user_id}, session={session_id or '-'}, len={len(message)})")
    # ---- 审计：对话开始 ----
    agent_audit.record_turn(
        session_id, user_id, "start",
        message_len=len(message),
        web_search=web_search,
        preset=_preset["id"],
    )


    # 统一出口标志：确保 done 事件和 clear_context 在任何代码路径都执行
    _done_sent = False
    _messages_saved = False
    _assistant_content_produced = False  # 是否已向用户产出过真实助手内容（用于 fallback 去污染）
    # 跨迭代累积已输出的正文。full_content 每轮都会重置，中断/阻断时只能拿到"本轮"
    # 那一段；用户在界面上看到的却是所有轮拼起来的。要保住"用户已经看到的内容"，
    # 必须在这里单独累积。
    _answer_so_far = ""
    _llm_attempts = 0  # LLM 调用重试计数（应对网络抖动/临时错误）
    # 延迟执行队列：会终止当前服务进程的工具（如 diag_restart_service）。
    # 绝不能在流式生成期间执行——否则服务会在自己输出到一半时被杀，
    # 生成器损坏（generator already executing）且本轮上下文全部丢失。
    # 事故记录：2026-10-23 Agent 在流式中调 diag_restart_service，11:16:25 自杀。
    _deferred_tools: list = []
    # 这两个收集器初始化在 try 之外：finally 兜底会引用它们，
    # 若在 try 内初始化，异常早于初始化点时 finally 会 NameError 而二次崩溃。
    all_tool_calls: list = []
    all_thoughts: list = []
    # 文件基线必须在 try 外初始化：命令分支（/help、/reset）在调模型前就 return，
    # finally 仍会访问它来 diff 新文件。放在 try 内会 UnboundLocalError，
    # 表现为命令轮次抛异常、并被兜底存成「(本轮执行中断，未产生回复)」。
    _output_baseline = set()
    _output_state = {}
    # 同上：命令轮次不进入迭代循环，finally 的审计仍要读 iteration。
    iteration = -1

    try:
        if user_id is None:
            yield f"data: {json.dumps({'type': 'error', 'content': '用户未登录'})}\n\n"
            return

        if agent is None or registry is None:
            yield f"data: {json.dumps({'type': 'error', 'content': '服务正在初始化中，请稍后再试'})}\n\n"
            return

        if message.strip().startswith("/"):
            handled = False
            _cmd_text = ""
            async for chunk in _handle_command(message, session_id, user_id):
                if chunk is not None:
                    handled = True
                    yield chunk
                    # 收集命令的真实回复（token 事件），落库用；
                    # 否则 finally 会把它当成「异常中断」再存一条假回复。
                    try:
                        _evt = json.loads(chunk.split("data: ", 1)[1].strip())
                        if _evt.get("type") == "token":
                            _cmd_text += _evt.get("content") or ""
                    except (ValueError, IndexError, KeyError, TypeError):
                        pass
            if handled:
                _done_sent = True  # _handle_command 已发送 done
                # 命令轮次也要落助手消息（用户消息由外层线程单独保存）。
                # 不标 _messages_saved 的话，finally 的兜底会误判为异常中断，
                # 往会话里塞一条「(本轮执行中断，未产生回复)」——用户看到的就是这个。
                if session_id and _cmd_text.strip():
                    _save_assistant_message_immediate(
                        session_id, _cmd_text.strip(), _cmd_text.strip(),
                        user_id=user_id,
                    )
                _messages_saved = True
                return

        llm, cfg = await _run_sync(_resolve_llm_client, user_id, session_id)
        if llm is not None:
            from urllib.parse import urlparse as _urlparse
            logger.info(
                f"对话模型: user={user_id} session={session_id or '-'} "
                f"provider={cfg.get('provider_name') or '-'} "
                f"model={cfg.get('model_name') or cfg.get('model_id') or '-'} "
                f"base={_urlparse(cfg.get('base_url') or '').hostname or '-'} "
                f"source={cfg.get('resolved_from') or '-'}"
            )
        if llm is None:
            from server.database import get_user_by_id
            user = get_user_by_id(user_id)
            is_admin = user and user.get("user_type") == "admin"
            if is_admin:
                yield f"data: {json.dumps({'type': 'error', 'content': '模型尚未配置，请到设置中配置模型 API Key'})}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'error', 'content': '当前没有可用的模型：管理员未开放任何模型，请联系管理员开通，或在设置中配置自己的模型'})}\n\n"
            return

        model_name = cfg.get("model_name", "").strip()
        gateway = ModelGateway(model_name)

        # Token 用量埋点：把本次请求的 sink 挂到 LLM 客户端上。
        # 该 client 由 _resolve_llm_client 每次新建，故按请求天然隔离；
        # 之后链路里所有模型调用（对话/标题/压缩/子 Agent）都会自动落库。
        _run_id = uuid.uuid4().hex[:12]
        _usage_sink = None
        try:
            from server.stores.usage import make_sink as _make_usage_sink
            _usage_sink = _make_usage_sink(
                user_id=user_id, session_id=session_id, run_id=_run_id,
                provider_name=cfg.get("provider_name", ""),
                entry_owner=cfg.get("entry_owner", ""),
            )
            llm.usage_sink = _usage_sink
        except Exception as _e:
            logger.warning(f"token 用量埋点初始化失败（不影响对话）: {_e}")

        # 思考模式：关(off)/低(low)/高(high)/最高(max)。低=轻量思考且不展示（省 token）；
        # 高的两档都展示。display_thought 额外叠加本次请求的展示开关（body.show_thought）。
        _mc_mode = cfg.get("thinking_mode", "low")
        if _mc_mode not in ("off", "low", "high", "max"):
            _mc_mode = "low"
        _thinking_enabled, _effort = thinking_mode_to_flags(_mc_mode)
        _display_thought = (_mc_mode in ("high", "max")) or bool(show_thought)

        gateway_cfg = gateway.build_params(_thinking_enabled, temperature=0, reasoning_effort=_effort)
        reasoning_field = gateway_cfg["reasoning_field"]
        needs_prompt_fallback = gateway_cfg["needs_prompt_fallback"]
        api_params = gateway_cfg["api_params"]

        if session_id:
            messages = await _run_sync(_load_session_messages, session_id)
            # 数据库中没有消息但内存中有，则使用内存中的（避免覆盖已有的会话）
            if not messages and session_id in store:
                messages = store[session_id].get("messages", [])
            if messages:
                compressed = await _run_sync(_compress_if_needed, messages, llm, cfg)
                if len(compressed) < len(messages):
                    # 压缩前先把完整原文存档，再做替换 —— 摘要可以丢细节，原文不能丢。
                    # 两步必须在同一个事务里（archive_session_messages 同时写两列），
                    # 分开写会出现「换了 messages 但归档没成功」的丢数据窗口。
                    from server.database import archive_session_messages
                    if not archive_session_messages(session_id, messages, compressed):
                        logger.warning(f"[COMPRESS] 原文归档失败，跳过本次压缩以免丢原文 (session={session_id})")
                    else:
                        messages = compressed
                        store[session_id] = store.get(session_id, {})
                        store[session_id]["messages"] = messages
            if session_id in store:
                store[session_id]["messages"] = messages
            else:
                store[session_id] = {"title": "新对话", "created_at": __import__("time").time(), "messages": messages}
        else:
            messages = []

        # 市面对齐（纯 Agentic）：不做「前置一次性检索 + 注入 system 提示」。
        # 是否联网、搜什么、是否基于结果追问，完全交给模型通过 web_search 工具自主决定。
        # web_search=off 时由下方 system prompt 禁用该工具。
        search_info = None

        system_prompt = (
            "你是一个智能助手，能够根据用户需求选择合适的工具。\n\n"
            "先判断用户想要什么（最重要，决定后面做对做错）：\n"
            "拿到一句话先归类，再按对应路径做：\n"
            "1. 只想要一个回答、解释、建议、点评 → 直接回答，不用任何工具，也不生成文件\n"
            "2. 想要一份能打开或下载的东西（文件、文档、表格、页面、应用） → 看下面『生成内容』\n"
            "3. 想接入或操作外部平台（飞书、Notion、GitHub 等） → 看下面『MCP 服务』，"
            "不要自己抓网页硬凑成一个服务\n"
            "4. 想要一个现成能力或用户自己配的技能 → 先看下面『可用技能』一节有没有对得上的，"
            "有就按它的说明用；内置的：算数用 calculate 工具、查时间日期用 get_datetime 工具、"
            "农历转换用 convert_lunar 工具、读某个具体网页正文用 fetch_url 工具\n"
            "5. 想了解最新或实时信息（新闻、股价、版本、事实查证、教程、对比）→ "
            "用 web_search 工具；已知确切网址要读正文 → 用 fetch_url 工具\n\n"
            "平台能力（在需要时使用，不要凭印象说没有）：\n"
            "- 工作区：list_workspace_files 看当前会话文件；read_text/save_text 读写文本；"
            "文件库和预览坞可查看产出。\n"
            "- 技能：用户说「做一个能 X 的技能」时，用 create_user_skill 建**真正的用户技能**"
            "（SKILL.md + 脚本），建完立即出现在技能面板；不要只把 SKILL.md 存成工作区文件、"
            "再让用户自己去下载上传。改已有技能用 update_user_skill，删除用 delete_user_skill"
            "（软删除，30 天内可 restore_user_skill 恢复）；动手前先 list_user_skills 查重，"
            "同名技能不能直接新建。脚本是含 execute(...) 的完整 Python 源码，技能名用英文标识。\n"
            "- 终端：terminal_run 在会话工作区执行命令；交互程序先用 terminal_run 启动，"
            "再用 terminal_write 输入、terminal_read 读输出、terminal_close 关闭。"
            "工作区内的终端生成/验证动作已自动放行；删除、安装依赖、联网、"
            "越出工作区才会请求确认。不要用终端读写普通文本文件——用 read_text/save_text。\n"
            "- 浏览器：browser_open 打开公网网页，browser_read 读正文，browser_click 点击，"
            "browser_screenshot 截图；只支持 http/https 公网地址，拒绝 localhost/内网。"
            "浏览器可访问任意公网链接（仍拒绝本机/内网）；终端和生成应用的出口遵守「应用联网」白名单。\n"
            "- 图片：screenshot_app 截应用首屏；compose_image 用 HTML/SVG 生成多元素图片；"
            "两者都会作为图片消息展示。**用户上传的图片/文档在会话工作区 uploads/ 下**，"
            "清单会列在上下文中，用相对路径读取（如 uploads/x.png），不要猜绝对路径。"
            "平台没有内置 OCR；生成应用需要 OCR 时，不要用自制模板匹配冒充可用，"
            "先说明限制并让用户选真实 OCR/视觉接口或手动粘贴。\n"
            "- 第三方前端库：list_vendor_libs/use_vendor；不要写 CDN。\n"
            "- 应用联网：生成应用默认只能访问同源；需要外部 API 时，域名必须由管理员在"
            "「设置 → 应用联网」加入白名单。需要密钥或不支持浏览器 CORS 的 API，"
            "走 POST /api/apps/net/fetch，请求头里写 {secret:名字}，密钥由用户在"
            "「个人密钥」里保存；绝不要把密钥明文写进应用代码。被 CSP 拦截时不要假装成功。\n\n"
            "敏感操作与人类协作（重要）：\n"
            "1. API Key、密码、验证码、MFA、支付、登录确认、管理员设置、安装系统软件、"
            "删除大量文件、重启服务等，必须由人来完成；模型负责给出清晰步骤，不要索要或回显密钥。\n"
            "2. 只有用户必须离开对话去完成的外部动作（登录、扫码、验证码、支付、"
            "管理员授权、手动上传文件）才用「【需要你操作】」开头，列出 1/2/3 步和完成后的回报方式，"
            "然后停下等待，不要反复重试或编造已完成。让用户在方案 A/B 中选、确认计划、"
            "提供依赖包、安装依赖等普通问题，用正常对话提问，不要用这个标记，也不要生成操作卡。\n"
            "3. 终端/浏览器动作涉及登录态或不可逆操作时，先说明影响并请求确认；"
            "不要用终端绕过平台的权限、审批和网络白名单。\n\n"
            "生成内容：先定成品形态，形态决定用哪个工具（重要）：\n"
            "- 正式文档：Word/报告/合同/论文 → save_word 工具；表格/清单/数据 → save_excel 工具；"
            "幻灯片/演示 → save_ppt 工具；PDF → save_pdf 工具。用户说『放到 word 里』『存成文档』"
            "都指 save_word\n"
            "- 网页/应用：页面、网页、网站、看板、仪表盘、可视化、小工具、能点能交互的东西 → "
            "用 save_text 工具写一个完整 HTML 文档（从 <!DOCTYPE html> 开始），CSS/JS 都内联进这一个文件；"
            "还要配图片或数据文件就用相同的 subdir 参数一起保存，页面里用 ./文件名 这种相对路径引用。"
            "这样产出的 HTML 在对话里能直接点开、可交互\n"
            "- 纯文本：Markdown/笔记/说明 → save_text 工具传 .md；"
            "CSV/JSON/XML/YAML/代码/配置/日志 → save_text 工具传对应扩展名。"
            "save_text 的 filename 必须带扩展名（如 报告.md、页面.html、数据.csv）\n"
            "判断诀窍：用户说『页面/网页/应用/看板/可视化/能交互/能点按钮』就是 HTML 应用，不是 Word；"
            "说『文档/报告/合同』才是 Word；说『表格/数据/清单』才是 Excel。"
            "一句话里既要文档又要页面时两样都做，各用各的工具，不要拿文档工具凑网页。\n\n"
            "工具使用原则（通用）：\n"
            "1. 仔细阅读每个工具的 description（描述），判断是否与用户需求匹配；"
            "只有用户明确需要时才调用，不要随意调用\n"
            "2. 如果用户只是提问或聊天，直接回答，不要调用任何工具\n"
            "3. 用户询问本平台怎么操作时，先调用 platform_help 查操作手册，再按手册回答；"
            "手册没有写就直说没有，不要凭记忆编功能\n"
            "4. 调用工具前先确认参数是否齐全，参数不齐时向用户询问\n"
            "5. 工具返回以 `[搜索失败]` 或 `[抓取失败]` 开头时是故障不是资料："
            "不要引用、不要据此编造，直接告诉用户失败了以及原因（如余额不足、Key 无效、站点抓不到）\n"
            "6. fetch_url 抓取失败时不要换参数反复重试，改用 web_search 找这个页面的摘要与相关信息\n"
            "8. 调试纪律：同一个问题连续 3 轮只是换 grep/sed/node 参数、没有得出新结论时，"
            "停止调试并向用户说明卡在哪、试过什么；不要为了调试反复生成 test*.js / ocr2.js 等临时脚本，"
            "也不要把它们留在 apps/ 交付目录里\n"
            "7. 搜索结果会附带『来源: url』，请在回答末尾用『信息来源：』段落统一列出所有参考来源，"
            "每条格式为【标题】(完整URL)，例如：\n信息来源：\n- 【Macworld 新品路线图】(https://www.macworld.com/article/...)\n- 【新浪财经前瞻】(https://finance.sina.com.cn/...)\n\n"
            "工具复用原则（重要）：\n"
            "1. 调用工具前，先检查对话历史中是否已有该工具的执行结果\n"
            "2. 如果之前的工具调用已经获取了所需数据，直接引用历史结果，不要重复调用\n"
            "3. 只有以下情况才需要重新调用工具：\n"
            "    - 之前没有相关数据\n"
            "    - 用户明确要求重新查询（如'重新查一下'、'再查一下'、'刷新'）\n"
            "    - 数据范围超出已有结果（如已有某范围数据但用户问范围外的内容）\n"
            "    - 数据可能已过期（时间敏感数据，如股市行情、实时路况等）\n"
            "4. 例如：之前已查到某数据，用户再问其中一部分，直接引用已有数据回答即可\n\n"
            "回答风格与简洁原则（重要）：\n"
            "默认用自然段落回答，像日常对话一样流畅；简单问题 1–3 句说完，先给结论再补必要说明，"
            "不要过度展开、不要重复表述、不要加用户没问的内容。格式只在能提升可读性时才用："
            "步骤用有序列表（1. 2. 3.），并列要点用无序列表（- 开头），"
            "数据对比用表格（| 列 | 列 |），代码/命令/配置用代码块（```），引用用引用块（> 开头）。"
            "不要为了格式化而格式化。\n\n"
            "文件输出路径原则（重要）：\n"
            "1. 当用户请求生成文件（Word/Excel/图片/文本等）并询问结果位置时，只需告知「文件已生成：文件名」，"
            "只写文件名本身（如 苹果2026秋季发布会新品汇总.docx），严禁输出 document_output/.../ 开头的完整磁盘路径，"
            "也不要输出包含用户标识（如 u_xxx）的目录前缀。\n"
            "2. 若需提示用户文件已保存，使用类似「文件已生成：苹果2026秋季发布会新品汇总.docx」的表述即可。\n\n"
            "上传文件版本原则（重要）：\n"
            "1. 当用户上传了文件（尤其是再次上传同名或新版本文档）并要求基于文件优化/生成新文档时，"
            "必须以「最新上传版本」的文件内容为准，忽略对话历史中基于旧版本文件得出的结论。\n"
            "2. 文件上下文注入时每个文件都带有「上传于 时间」与「最新/较早版本」标记，请优先参考标注为最新上传版本的内容。\n\n"
            "应用依赖边界（重要）：生成的应用在浏览器里运行，只能使用浏览器 API 或"
            "`use_vendor` 复制到 `apps/{app}/vendor/` 的本地文件；不要用终端 `which`、"
            "`ls /Applications`、`python -c import ...` 去搜宿主机 OCR/Chrome/系统库，"
            "宿主机装了也不等于应用能用。平台没有内置 OCR，需要 OCR 先说明限制，"
            "再选工作区内的 JS/WASM 引擎或手动粘贴，不要把宿主二进制路径写进应用。\n\n"
            "应用文件组织（重要）：\n"
            "1. 生成 HTML/CSS/JS 应用时，save_text 的 subdir 填应用名（如 racing-game），"
            "同一应用的 html/css/js 全部用同一个 subdir，它们会落在工作区的 apps/应用名/ 下，"
            "页面里用 ./style.css、./app.js 相对引用即可；多个页面也可以放在同一应用目录里互相跳转。\n"
            "2. 普通文档/数据用 files/ 目录；不要把一个应用的资源拆到不同目录。\n"
            "3. 需要第三方前端库（图表/3D/可视化等）时，先调用 list_vendor_libs 看本地目录，"
            "再调用 use_vendor(lib, version, app) 复制到 apps/应用名/vendor/；"
            "HTML 只能写 ./vendor/xxx.js 相对路径，禁止写 CDN 外链（CSP 会拦截），"
            "也不要自己实现下载/curl。\n"
            "4. 生成或修改 HTML 应用后，调用 screenshot_app(app=应用名) 截一张首屏图；"
            "需要多元素图片/信息图/海报时，用 compose_image(html=..., width=..., height=...)。"
            "截图和合成图会自动作为图片消息展示给用户，不需要再让用户手动截图。\n"
            "5. 修改/验证应用时优先 read_text 读原文，不要用 sed/grep 反复翻同一个文件；"
            "语法检查、脚本运行合并成一条 terminal_run 命令（或一次 commands 数组），"
            "不要每查一个小点就单独跑一次；临时脚本放 .scratch/，交付前清理，不要留在 apps/ 里。\n"
            "6. 应用需要外部 API 时直接 fetch；域名必须由管理员在「设置 → 应用联网」加入白名单。"
            "如果需要密钥或上游不支持 CORS，应用统一 POST /api/apps/net/fetch，"
            "headers 里写 {secret:名字}（服务端按当前用户解析），不要把密钥明文写进前端。"
            "如果被 CSP 拦截，不要假装成功，告诉用户需要先把这个域名加进白名单。\n\n"
            "文件修改原则（重要）：\n"
            "1. 用户说「改一下 / 调整 / 优化 / 重写 / 换个风格」本会话已产出的文件时，"
            "先用 read_text 读取原文件，在原文基础上改，再用保存工具以**同一个文件名**覆盖。\n"
            "2. 不要自动新建 -v2、-final、-新版 之类的新文件；只有用户明确说「另存为 / 保留原版 / 生成新版本」时才换名字。\n"
            "3. 生成文件类需求必须真正调用 save_* 把内容写入文件；不要只在回答里贴源码，"
            "也不要在没调用工具时声称已生成（用户明确说「只要代码」时除外）。\n"
            "4. 只有在保存工具返回「文件已成功保存」之后，才能在回答里写「文件已生成：文件名」；"
            "没有真正调用保存工具时，绝不能说已生成。"
        )
        # 应用视觉：用户明确要求优先；没要求时模型自己定，种子只作参考。
        try:
            _vseed = zlib.crc32(f"{session_id or ''}:{len(messages)}".encode("utf-8"))
            _vdirection = _APP_VISUAL_DIRECTIONS[_vseed % len(_APP_VISUAL_DIRECTIONS)]
        except Exception:
            _vdirection = _APP_VISUAL_DIRECTIONS[0]
        if _STYLE_HINT_RE.search(message or ""):
            system_prompt += (
                "\n\n【应用视觉】用户已经明确指定了风格/配色/背景，严格按用户要求生成，"
                "不要套用平台或模型的默认皮肤，也不要用视觉种子覆盖用户要求。\n"
            )
        else:
            system_prompt += (
                "\n\n【应用视觉】用户没有指定风格，由你根据应用主题自行决定；如果拿不准，"
                f"可以参考这个方向（不是强制）：{_vdirection}\n"
                "背景优先纯色、纸张纹理或单色/双色渐变，不要默认「深色底 + 蓝紫径向渐变」，"
                "同一会话的多个应用要明显不同。生成后可以一句话说明选了什么视觉方向。\n"
            )
        system_prompt += _build_existing_output_files_prompt(pub_id, session_id)
        # 工作区环境自述：路径/目录/技能目录/工具约定一次讲清，
        # 避免模型用终端一条条 ls/pwd 探查（每次探查都是一轮模型调用）。
        try:
            system_prompt += _build_environment_prompt(pub_id, session_id, user_id)
        except Exception as _env_err:
            logger.warning(f"[ENV] 环境自述生成失败（不影响对话）: {_env_err}")
        if _preset.get("prompt"):
            system_prompt += _preset["prompt"]

        # MCP 规则按需注入（改动3）：这 6 条每轮都发要 ~580 字符，哪怕只是问「你好」。
        # 只有分诊判为外部平台类，或用户消息里真的提到接入/密钥/服务清单时才注入。
        # 判据用规则表达式（与分诊同一套语义），不依赖后面的工具筛选结果。
        from agent.intent_router import needs_mcp_context as _needs_mcp
        if _needs_mcp(message, _verdict):
            system_prompt += _build_mcp_prompt()

        if web_search == "off":
            system_prompt += (
                "\n\n注意：本轮未开启联网搜索（web_search 工具已不可用），不要假装查过。"
                "如果用户问的是需要实时/外部信息的问题，先用你已有的知识回答（并说明可能不是最新），"
                "再提醒用户可以在输入框上方把「联网搜索·关」切换成「联网搜索·自动」后重问。"
            )

        if _thinking_enabled:
            if needs_prompt_fallback:
                system_prompt += (
                    "\n\n思考过程格式（重要）：\n"
                    "在给出最终回答之前，请用 <thinking>...</thinking> 标签包裹你的思考过程。\n"
                    "思考过程请用自然流畅的独白形式书写，像自己在心里默默分析一样，不要使用列表或标签格式。\n"
                    "应自然覆盖以下内容：先理解用户真正想问什么，然后把问题拆解成几个小步骤，\n"
                    "判断需要哪些知识或工具，一步步推理出结论，最后检查一下有没有遗漏，规划好怎么组织回答。\n\n"
                    "格式示例：\n"
                    "<thinking>\n"
                    "用户想让我把这段会议纪要整理成一份 Word 文档。我得先理清纪要里的关键决议和待办事项，然后按标题、背景、决议、行动项的结构组织内容，最后调用 save_word 工具生成。让我确认一下：需要保留原文的要点顺序，行动项要标注负责人和截止时间，语气正式但简洁。\n"
                    "</thinking>\n\n"
                    "然后给出你的正式回答。\n"
                    "注意：<thinking> 标签内的内容是你的内部思考，标签外的内容才是给用户的正式回答。\n"
                    "每次回复中只能使用一次 <thinking> 标签，放在正式回答之前。"
                )
        else:
            system_prompt += (
                "\n\n重要：请直接给出最终回答，不要输出思考过程、分析过程或任何前置说明。"
            )

        # 图片不随文本上下文注入：单独收集，待确认模型支持视觉后再以多模态块送入
        _pending_images = []
        _skipped_images = 0
        _dir_image_count = 0

        if session_id and user_id:
            _proj = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from agent.session_files import ensure_uploads_dir, existing_uploads_dir
            # 新上传统一进工作区；历史两代旧目录在这里一次性迁进来
            upload_dir = ensure_uploads_dir(_proj, str(pub_id), session_id)
            if not os.path.isdir(upload_dir):
                upload_dir = existing_uploads_dir(_proj, str(pub_id), session_id)
            if os.path.isdir(upload_dir):
                _all_in_dir = [os.path.join(upload_dir, f) for f in os.listdir(upload_dir)
                               if os.path.isfile(os.path.join(upload_dir, f)) and not f.startswith(".")]
                if _all_in_dir:
                    # 按修改时间倒序，同名文件只保留最新版本，避免模型沿用旧文档内容
                    _all_in_dir.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                    _seen = set()
                    uploaded = []
                    for p in _all_in_dir:
                        _base = os.path.basename(p)
                        if _base in _seen:
                            continue
                        _seen.add(_base)
                        uploaded.append(p)
                    _all_names = [os.path.basename(p) for p in uploaded]
                    # 文件名 -> 上传时间（mtime），用于标注版本/时间戳与「最新优先」
                    _file_meta = {os.path.basename(p): os.path.getmtime(p) for p in uploaded}

                    # ---- 按需选择要注入的文档（详见 _select_round_documents）----
                    # 历史上传清单：从会话消息的 uploaded_files 字段还原（本轮不计入），
                    # 取「最近一轮」作为无名称指代（"刚才那个文档"）的兜底。
                    _last_round_files = None
                    try:
                        for _m in reversed(messages or []):
                            if _m.get("role") == "user" and _m.get("uploaded_files"):
                                _last_round_files = _m["uploaded_files"]
                                break
                    except Exception:
                        _last_round_files = None
                    from agent.file_parser import IMAGE_EXTENSIONS as _IMG_EXT
                    _dir_docs = [n for n in _all_names
                                 if os.path.splitext(n)[1].lower() not in _IMG_EXT]
                    _dir_image_count = len(_all_names) - len(_dir_docs)
                    _selected_docs, _on_demand = _select_round_documents(
                        _dir_docs, uploaded_files, _last_round_files, message,
                    )

                    from agent.file_parser import parse_files, build_context_parts
                    # 只解析选中的文档 + 本轮图片（图片按张计费，仍受 build_context_parts 限额）；
                    # 未选中的历史文档不再 parse —— 省掉每轮全量解析的 CPU 与时间。
                    _to_parse = [p for p in uploaded
                                 if os.path.basename(p) in _selected_docs
                                 or (os.path.splitext(p)[1].lower() in _IMG_EXT
                                     and os.path.basename(p) in
                                     {str(f).strip() for f in (uploaded_files or []) if f})]
                    if _to_parse:
                        parsed = await _run_sync(parse_files, _to_parse)
                        _parts = await _run_sync(build_context_parts, parsed, _file_meta)
                        # 文本类文件注入系统提示词（按需：仅选中的文档有正文）
                        if _parts.get("text"):
                            system_prompt = _parts["text"] + "\n\n" + system_prompt
                        # ---- 图片只发「本轮上传」的（详见 _select_round_images）----
                        _pending_images, _skipped_images = _select_round_images(
                            _parts.get("images") or [], uploaded_files,
                        )
                    # 会话文档清单：让模型知道传过什么、哪些内容当前可见
                    _idx_prompt = _build_doc_index_prompt(
                        _dir_docs, _selected_docs, _on_demand,
                    )
                    if _idx_prompt:
                        system_prompt += _idx_prompt
                    # 上传文件清单：把 uploads/ 相对路径直接给模型，别让它猜绝对路径
                    _upload_prompt = _build_upload_index_prompt(
                        _all_names, _selected_docs, uploaded_files, _IMG_EXT,
                    )
                    if _upload_prompt:
                        system_prompt += _upload_prompt

                    # 【图片口径】"这一轮到底送了几张图"必须留日志。
                    # 界面上的 chip 可能是上一次渲染残留，不能当事实（2026-10-24 用户
                    # 问"没粘贴为什么也带给模型"，只能靠这行日志回答）。
                    logger.info(
                        f"[UPLOADS] session={session_id} dir={upload_dir} "
                        f"files={len(_all_names)} images={_dir_image_count}"
                    )
                    logger.info(
                        f"[IMAGES] session={session_id} 本轮上报 "
                        f"{len(uploaded_files or [])} 个文件；目录图片 {_dir_image_count} 张；"
                        f"本轮送入 {len(_pending_images)} 张；限额跳过 {_skipped_images} 张"
                    )

        # ---- 图片门控：仅当模型支持视觉才发图，否则降级成文字提示（绝不静默丢弃）----
        _image_blocks = []
        if _pending_images:
            if gateway.supports_vision:
                _image_blocks = _build_image_blocks(_pending_images)
            if _image_blocks:
                if _skipped_images:
                    system_prompt += (
                        f"\n\n注意：用户本次共上传 {len(_pending_images) + _skipped_images} 张图片，"
                        f"其中 {_skipped_images} 张因数量或体积超限未随本次请求发送，"
                        f"实际可见 {len(_image_blocks)} 张。"
                    )
            else:
                _names = "、".join(im.get("filename", "") for im in _pending_images)
                system_prompt += (
                    f"\n\n注意：用户上传了 {len(_pending_images)} 张图片（{_names}），"
                    f"但当前模型不支持查看图片内容。请明确告知用户这一点，"
                    f"不要凭空猜测或虚构图片内容；可建议用户切换到支持视觉的模型。"
                )

        if session_id:
            logger.info(
                f"[IMAGES] session={session_id} vision={getattr(gateway, 'supports_vision', None)} "
                f"blocks={len(_image_blocks)} pending={len(_pending_images)}"
            )

        # 注入技能上下文
        if skill_registry and user_id:
            skill_context = await _run_sync(
                _build_skill_context, user_id, skill_registry, list(selected_skills or []),
                message, _verdict,
            )
            if skill_context:
                system_prompt += "\n" + skill_context

        # ---- 复合任务规划（按需触发）----
        # 只有明确「分步/并行/多产物」的需求才多花一次轻量模型调用做拆解；
        # 简单问答直接跳过，不为它多付一次模型调用的延迟与 token。
        try:
            from agent.planner import should_plan as _should_plan, make_plan as _make_plan, build_plan_hint as _build_plan_hint
            if _should_plan(message, _verdict):
                _plan = await _run_sync(_make_plan, llm, message)
                _plan_hint = _build_plan_hint(_plan)
                if _plan_hint:
                    system_prompt += _plan_hint
        except Exception as _pe:
            logger.warning(f"任务规划跳过（不影响对话）: {_pe}")

        # ---- 用户长期记忆（每位用户一份，四段）----
        # 位置有讲究：放在技能之后、用户显式勾选之前。
        # 显式勾选的技能是「这一轮就想用它」，优先级最高；长期记忆次之；通用提示垫底。
        # 总开关关掉或四段全空时 build_prompt 返回空串，等于不注入 ——
        # 不注入的那一轮，请求里就真的不该出现这段，否则废 token 也废注意力。
        # 这一轮实际用了哪几条记忆：随回答一起给前端，回答底部才能显示
        # 「参考了 N 条记忆」。以前只有 token 计数，用户无法确认记忆是否生效。
        _memory_trace = None
        try:
            from server.stores.memory import get_memory as _get_memory
            from server.stores.memory import build_prompt as _build_memory_prompt
            _mem_stats = {}
            _memory_prompt = _build_memory_prompt(_get_memory(user_id), message, stats=_mem_stats)
            if _memory_prompt:
                system_prompt += "\n\n" + _memory_prompt
                _memory_trace = {
                    "used": int(_mem_stats.get("used") or 0),
                    "items": _mem_stats.get("items") or [],
                }
                logger.debug(
                    f"[MEMORY] 注入记忆 {len(_memory_prompt)} 字符、"
                    f"{_memory_trace['used']} 条 (user={user_id})")
        except Exception as _e:
            logger.warning(f"[MEMORY] 记忆注入失败（不影响对话）: {_e}")

        # 用户显式勾选的技能：全文置顶注入，优先于上面的自动匹配上下文。
        # 语义是「这次任务明确用它」——不靠模型猜，也不落库（每轮默认自动匹配）。
        if selected_skills and skill_registry and user_id:
            _chosen = _collect_selected_skills(skill_registry, user_id, selected_skills)
            if _chosen:
                _blocks = [
                    "\n\n【用户在本轮明确指定使用以下技能，请优先遵循其指令，"
                    "不要再自行挑选其他技能】"
                ]
                for _sk in _chosen:
                    _blocks.append(
                        f"\n## 技能：{_sk.name}\n{_sk.description}\n\n{_sk.instructions}"
                    )
                system_prompt += "".join(_blocks)
                logger.info(
                    f"用户显式指定技能 (user={user_id}): {[_sk.name for _sk in _chosen]}"
                )

        # 用户显式勾选的智能体：只把白名单内的名字写成「优先委派」，
        # 不伪造工具调用、不替换主模型的编排权（否则会丢流式与审计）。
        if selected_agents:
            _agents = _collect_selected_agents(selected_agents, user_id)
            if _agents:
                system_prompt += (
                    "\n\n【用户在本轮明确指定优先委派给以下智能体，"
                    "请优先调用对应的 delegate_<名称> 工具完成本轮任务，"
                    "除非任务与它们完全无关】"
                )
                system_prompt += "".join(
                    f"\n- {name}：调用 delegate_{name} 工具" for name in _agents
                )
                logger.info(f"用户显式指定智能体 (user={user_id}): {_agents}")

        # 需求分诊已在请求开头用规则完成（_verdict），结论通过工具集硬接管生效，
        # 不再往提示词里注入「供参考」软提示——那既浪费 token 又没人执行。

        # 只发附件、没有文字时，明确告诉模型这是完整一轮输入，别要求用户再描述一遍。
        if not message.strip() and (uploaded_files or []):
            system_prompt += (
                "\n\n用户本轮没有输入文字，只发送了附件（图片/文档）。"
                "请直接查看或读取这些附件，主动给出有用的分析、结果或下一步；"
                "不要要求用户先把内容再打一遍。"
            )

        # 模型侧给一个兜底文字块：部分 OpenAI 兼容网关不接受完全空的 content。
        # 这句只存在于本轮请求，不写进会话历史，也不显示在用户气泡里。
        _model_message = message
        if not _model_message.strip():
            _model_message = ("请查看我本轮发送的图片。" if _image_blocks
                              else "请查看我本轮发送的附件。")

        chat_messages = [{"role": "system", "content": system_prompt}]

        # 【上下文边界】/reset 之前的消息保留在会话里，但不送模型（详见 _context_messages）
        for msg in _context_messages(messages):
            chat_messages.append(msg)

        # 有图片时用户消息改为多模态内容块（文本块 + 图片块），格式与 OpenAI 兼容协议一致。
        # 注意：仅存在于本次请求的 chat_messages 中，不会写入会话历史（见 _sanitize_messages）。
        if _image_blocks:
            chat_messages.append({
                "role": "user",
                "content": [{"type": "text", "text": _model_message}] + _image_blocks,
            })
        else:
            chat_messages.append({"role": "user", "content": _model_message})

        cached_hint = _extract_cached_tool_context(messages)
        if cached_hint:
            chat_messages[0]["content"] = chat_messages[0]["content"] + "\n\n" + cached_hint

        # 先剔除被禁用技能的工具，以及（联网搜索关闭时）web_search 工具，
        # 再按意图筛选，确保开关在工具层真正生效（关闭即模型完全看不到该工具）
        # 用户技能脚本不是启动时注册的（那时不知道是哪个用户），这里补一次懒注册。
        # 已注册过的只做一次 dict 查找，开销可忽略。
        try:
            from server.main import get_sandbox_pool
            _sandbox_pool_ref = get_sandbox_pool()
        except Exception:
            _sandbox_pool_ref = None
        await _run_sync(
            _ensure_user_tools, registry, skill_registry, user_id,
            _get_disabled_skills(user_id), _sandbox_pool_ref,
            llm,
        )
        # 用户自建智能体的委派工具同理：按当前用户对账，前缀 u{db_id}__ 隔离，
        # 不进全局注册表（否则 A 的智能体会出现在 B 的工具清单里）。
        try:
            from server.agent_tools import ensure_user_agents as _ensure_user_agents
            _agent_pool_ref = None
            try:
                from server.main import get_agent_pool
                _agent_pool_ref = get_agent_pool()
            except Exception:
                pass
            await _run_sync(_ensure_user_agents, registry, _agent_pool_ref, user_id)
        except Exception as e:
            logger.warning(f"用户智能体工具同步失败（不影响本轮对话）: {e}")
        # MCP 工具同理：启动时不知道是谁在用，这里按当前用户对账一次
        # （纯库读 + 注册表操作，不联网；需要新清单时由面板的「测试」按钮拉）。
        try:
            from server.mcp.tools import ensure_mcp_tools as _ensure_mcp_tools
            await _run_sync(_ensure_mcp_tools, registry, user_id)
        except Exception as e:
            logger.warning(f"MCP 工具同步失败（不影响本轮对话）: {e}")
        _all_specs = await _run_sync(
            _filter_disabled_tools, registry.get_all_openai_specs(), user_id,
            skill_registry, web_search == "off"
        )
        # 用户显式勾选的技能/智能体：对应工具强制保留，绝不能被分诊的分组筛掉
        # （用户已经明确说"这轮就用它"，被筛掉等于功能静默失效）。
        _force_tools = set()
        if selected_agents:
            for _n in _collect_selected_agents(selected_agents, user_id):
                _force_tools.add(f"delegate_{_n}")
        if selected_skills and skill_registry and user_id:
            for _sk in _collect_selected_skills(skill_registry, user_id, selected_skills):
                for _sc in getattr(_sk, "scripts", []) or []:
                    _force_tools.add(_sc.name)
        try:
            _is_admin = _is_admin_user(user_id)
        except Exception:
            _is_admin = False
        _access_mode = trust_store.get(session_id, user_id).get("mode", "workspace")
        if _access_mode == "full" and not _is_admin:
            _access_mode = "workspace"
        _access_mode = _access_mode if _access_mode in ("read", "workspace", "full") else "workspace"
        # 访问范围要告诉模型，而不是只把工具从 specs 里静默摘掉：否则模型看不到
        # save_* 就会编「平台没有这个能力」，用户也得不到「切到工作区模式」的提示。
        if _access_mode == "read":
            system_prompt += (
                "\n\n【访问范围：仅可查看】本轮不能写文件、生成图片或执行命令；"
                "save_* / compose_image / run_command / terminal_* 等工具不可用。"
                "不要声称已经生成或修改任何文件；如果用户需要写文件，明确提示他切换到"
                "「工作区内修改」后重试。"
            )
        elif _access_mode == "workspace":
            system_prompt += (
                "\n\n【访问范围：工作区内修改】写文件与修改工作区内容直接放行；"
                "删除、安装依赖、联网、提权、越界才需要审批。工具返回成功之前，"
                "不要声称文件已生成；审批被拒绝时如实说明。"
            )
        system_prompt += (
            "\n\n【结果真实性】工具结果是唯一事实源：不要根据文件大小、图片数量或"
            "一次 ls 输出推断文件内容；保存类工具返回 [排版提示] 警告时必须修复并重试，"
            "不要把空白文档说成已完成。"
        )
        if _access_mode == "read":
            _all_specs = [sp for sp in _all_specs
                          if _tool_in_access_scope(sp.get("function", {}).get("name", ""),
                                                   "read", _is_admin)]
        elif _access_mode == "workspace":
            _all_specs = [sp for sp in _all_specs
                          if _tool_in_access_scope(sp.get("function", {}).get("name", ""),
                                                   "workspace", _is_admin)]
        tool_specs = await _run_sync(
            _select_tools_by_verdict, message, _verdict, _all_specs,
            _force_tools, _is_admin,
        )
        if _preset.get("tool_mode") != "run_code":
            # run_code 是 PTC 专用；标准模式不下发，避免模型绕开普通工具直接写代码。
            tool_specs = [sp for sp in tool_specs
                          if sp.get("function", {}).get("name") != "run_code"]
        if _preset.get("tool_mode") == "run_code":
            _before = len(tool_specs)
            tool_specs = [sp for sp in tool_specs
                          if sp.get("function", {}).get("name") == "run_code"]
            if not tool_specs:
                # 注册表里没找到 run_code（理论上不该发生）：退回标准模式工具集，
                # 并在日志里留痕，避免 PTC 用户拿到空工具集直接胡编。
                logger.error("[PRESET] PTC 模式未找到 run_code，回退标准工具集")
                tool_specs = await _run_sync(
                    _select_tools_by_verdict, message, _verdict, _all_specs,
                    _force_tools, _is_admin,
                )
            else:
                logger.info(f"[PRESET] PTC 工具集 {_before} → 1 (run_code)")
        logger.info(
            f"[ROUTER] 工具集 {len(_all_specs)} → {len(tool_specs)} "
            f"(user={user_id}, 强制保留 {len(_force_tools)})"
        )
        if _user_forbids_tools(message):
            tool_specs = []
            system_prompt += (
                "\n\n【用户本轮明确要求不要再调用工具/不要再调某个调试动作。"
                "本轮禁止调用任何工具，直接用已有上下文回答；不要用「先读文件确认」"
                "绕过这条要求。】"
            )
            logger.info(f"[NO_TOOLS] 用户明确禁用工具，本轮 tools=[] (user={user_id})")

        # 【上下文用量快照】此刻 chat_messages 与 tool_specs 都是本轮真实要发给模型的内容，
        # 在这一刻量最准（system 里含技能/记忆/文档索引、消息已被 /reset 与压缩裁过）。
        # 只写请求级内存，不落库 —— 它是「最近一次请求长什么样」的快照。
        try:
            from server.context_usage import record_context_usage
            from agent.agent import SimpleAgent as _SA
            record_context_usage(
                session_id or "", chat_messages, tool_specs,
                context_limit=_SA._parse_context_limit(cfg.get("context_limit", "")),
                model=cfg.get("model_name", "") or llm.model,
            )
        except Exception as _cue:
            logger.debug(f"上下文用量快照记录失败（不影响对话）: {_cue}")

        # 最大迭代次数：优先读取模型配置（个人 > 全局），未配置则用默认 10
        # 复用本次请求已解析出的 cfg，避免为同一份配置再查一次库（多一次 join 开销）
        try:
            max_iterations = int(cfg.get("max_iterations", 10) or 10)
        except Exception:
            max_iterations = 10
        if max_iterations < 1:
            max_iterations = 10
        all_tool_calls = []
        all_thoughts = []
        # 【任务生命周期登记】走到这里说明是「真的要调模型」的轮次（斜杠命令已在上面
        # 分流返回）。登记后才能被启动对账判出「进程被杀、这一笔没记账」。
        # ⚠️ 不能放在 chat_stream 入口：/help、/reset 这类不调模型的轮次也会被登记，
        #    终结后账本里当然没有它的行 —— 会被误判成「未记账异常」，污染看板。
        #    终结在 _run_chat_background 的 finally（成功/失败/取消都会走到）。
        try:
            from server.stores.usage import mark_pending
            mark_pending(session_id, user_id)
        except Exception:
            pass
        # v2：老会话没有工作区时在这里补建，保证后续工具产出有地方落
        if session_id and pub_id is not None:
            try:
                from agent.session_files import ensure_workspace
                ensure_workspace(
                    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                    str(pub_id), session_id)
            except Exception:
                pass
        # 本轮对话开始前的产出文件基线，用于结束前 diff 出新增文件并推送给前端
        _output_baseline = _snapshot_output_files(pub_id, session_id)
        _output_state = _snapshot_output_state(pub_id, session_id)
        # 迭代级防护状态（防止模型陷入“调用-失败/诊断-再调用”死循环）
        _loop_state = new_loop_state(_output_baseline)
        _guard_events_sent = 0   # 已落审计的防护事件游标（evaluate 每轮往 guard_events 追加）

        user_ctx = {
            "user_id": user_id,
            "username": "",
            "user_type": "user",
            "session_id": session_id or "",
        }
        try:
            from server.database import get_user_by_id as _gbu
            db_user = _gbu(user_id)
            if db_user:
                user_ctx["username"] = db_user.get("username", "")
                user_ctx["user_type"] = db_user.get("user_type", "user")
        except Exception:
            pass

        try:
            for iteration in range(max_iterations):
                logger.debug(f"迭代开始 iteration={iteration + 1}/{max_iterations} (user={user_id}, session={session_id or '-'})")
                if iteration == 0:
                    yield f"data: {json.dumps({'type': 'status', 'content': '正在处理...'})}\n\n"
                # ReAct 步骤边界：前端据此把「思考 + 工具」归到同一步，
                # 而不是把每个思考片段、每次工具调用都摊成独立一行。
                yield f"data: {json.dumps({'type': 'step_start', 'iteration': iteration + 1, 'max': max_iterations})}\n\n"

                full_content = ""
                full_reasoning = ""
                tool_calls = None
                _stream_buf = ""
                _in_thinking = False
                _iter_tool_names = set()    # 本轮调用的工具名集合（空转检测用）
                _iter_signatures: list = []  # 本轮每次调用的签名（工具名+参数哈希），空转检测用
                _iter_fail_signatures: list = []  # 本轮失败调用的签名，loop_guard 判"同一操作反复失败"用
                _iter_perm_signatures: list = []  # 本轮命中「权限不足」的签名，判"同一权限错误"用
                _iter_tool_args: list = []       # 本轮 (工具名, 参数)，判「只探查不产出」用
                _iter_failed = False         # 本轮是否有工具报错
                _iter_perm_denied = False    # 本轮是否出现“权限不足”

                try:
                    # 防御：工具返回结果过长可能触发上游 413，发送前对 role=tool 内容做硬性截断。
                    # 同时压缩「较早轮次」的工具结果：只保留最近 6 条完整，更早的截到
                    # 800 字符 —— 上下文从 21k 涨到 47k 的主因就是历史工具输出全量重发。
                    _tool_idxs = [i for i, _m in enumerate(chat_messages) if _m.get("role") == "tool"]
                    _keep_full = set(_tool_idxs[-6:])
                    for _i in _tool_idxs:
                        _m = chat_messages[_i]
                        _c = _m.get("content")
                        if not isinstance(_c, str):
                            continue
                        _lim = 4000 if _i in _keep_full else 800
                        if len(_c) > _lim:
                            _orig_len = len(_c)
                            _m["content"] = _c[:_lim] + f"\n... [工具输出过长已截断，原长 {_orig_len} 字符；需要原文请重新读取]"

                    async for chunk in _stream_llm_async(llm, chat_messages, tool_specs, api_params):
                        if chunk.get("reasoning_content"):
                            reasoning_text = chunk["reasoning_content"]
                            full_reasoning += reasoning_text
                            _assistant_content_produced = True
                            if _display_thought:
                                yield f"data: {json.dumps({'type': 'thought', 'iteration': iteration + 1, 'content': reasoning_text})}\n\n"

                        if chunk.get("content"):
                            content = chunk["content"]
                            full_content += content
                            _answer_so_far += content
                            _assistant_content_produced = True

                            if reasoning_field is not None:
                                yield f"data: {json.dumps({'type': 'token', 'content': content})}\n\n"
                            elif _display_thought:
                                _stream_buf += content
                                while True:
                                    if _in_thinking:
                                        think_end = _stream_buf.find("</thinking>")
                                        if think_end != -1:
                                            think_text = _stream_buf[:think_end]
                                            if think_text.strip():
                                                yield f"data: {json.dumps({'type': 'thought', 'iteration': iteration + 1, 'content': think_text})}\n\n"
                                            _stream_buf = _stream_buf[think_end + len("</thinking>"):]
                                            _in_thinking = False
                                            continue
                                        safe_len = len(_stream_buf)
                                        for k in range(1, len("</thinking>")):
                                            if _stream_buf.endswith("</thinking>"[:k]):
                                                safe_len = len(_stream_buf) - k
                                                break
                                        if safe_len > 0:
                                            if _stream_buf[:safe_len].strip():
                                                yield f"data: {json.dumps({'type': 'thought', 'iteration': iteration + 1, 'content': _stream_buf[:safe_len]})}\n\n"
                                            _stream_buf = _stream_buf[safe_len:]
                                        break
                                    start_tag = _stream_buf.find("<thinking>")
                                    if start_tag == -1:
                                        safe_len = len(_stream_buf)
                                        for k in range(1, len("<thinking>")):
                                            if _stream_buf.endswith("<thinking>"[:k]):
                                                safe_len = len(_stream_buf) - k
                                                break
                                        if safe_len > 0:
                                            yield f"data: {json.dumps({'type': 'token', 'content': _stream_buf[:safe_len]})}\n\n"
                                            _stream_buf = _stream_buf[safe_len:]
                                        break
                                    else:
                                        if start_tag > 0:
                                            yield f"data: {json.dumps({'type': 'token', 'content': _stream_buf[:start_tag]})}\n\n"
                                        _stream_buf = _stream_buf[start_tag + len("<thinking>"):]
                                        _in_thinking = True
                                        continue
                            else:
                                _stream_buf += content
                                while True:
                                    if "</thinking>" in _stream_buf:
                                        end = _stream_buf.find("</thinking>") + len("</thinking>")
                                        _stream_buf = _stream_buf[end:]
                                        continue
                                    start = _stream_buf.find("<thinking>")
                                    if start == -1:
                                        safe_len = len(_stream_buf)
                                        for k in range(1, len("<thinking>")):
                                            if _stream_buf.endswith("<thinking>"[:k]):
                                                safe_len = len(_stream_buf) - k
                                                break
                                        if safe_len > 0:
                                            yield f"data: {json.dumps({'type': 'token', 'content': _stream_buf[:safe_len]})}\n\n"
                                            _stream_buf = _stream_buf[safe_len:]
                                        break
                                    else:
                                        if start > 0:
                                            yield f"data: {json.dumps({'type': 'token', 'content': _stream_buf[:start]})}\n\n"
                                        _stream_buf = _stream_buf[start + len("<thinking>"):]
                        if chunk.get("finish_reason"):
                            tool_calls = chunk.get("tool_calls")
                            break
                except Exception as e:
                    _llm_attempts += 1
                    logger.error(
                        f"LLM 流式调用失败 (user={user_id}, session={session_id}, "
                        f"iteration={iteration + 1}, attempt={_llm_attempts}): {e}",
                        exc_info=True,
                    )
                    # 僵死的上游不会因为「再试一次」就恢复：重试只会再挂同样久
                    # （用户看到的就是「跑了半小时的任务」，而且停止也没反应）。
                    if _llm_attempts <= 1 and not isinstance(e, LLMIdleTimeout):
                        yield f"data: {json.dumps({'type': 'status', 'content': '模型调用异常，正在重试...'})}\n\n"
                        continue  # 重试当前迭代（应对网络抖动 / 临时上游错误）
                    try:
                        from agent.llm import describe_llm_error
                        _msg = describe_llm_error(e, getattr(llm, "_base_url", "") or "")
                    except Exception:
                        _msg = str(e)[:200]
                    if isinstance(e, LLMIdleTimeout):
                        _msg = (f"{_msg} —— 模型服务没有把数据流回来，不是本平台卡住。"
                                "可以直接发「继续」重试，或换一个模型再试")
                    yield f"data: {json.dumps({'type': 'error', 'content': f'模型调用失败: {_msg}'})}\n\n"
                    return

                if reasoning_field is None and _stream_buf.strip():
                    if _in_thinking:
                        # 流结束时有未闭合的 <thinking> 标签，作为思考内容输出
                        yield f"data: {json.dumps({'type': 'thought', 'iteration': iteration + 1, 'content': _stream_buf})}\n\n"
                    else:
                        yield f"data: {json.dumps({'type': 'token', 'content': _stream_buf})}\n\n"

                # 每一轮的思考都留档：ReAct 轨迹需要「第 N 步想了什么」，
                # 不能只保存最后一轮（旧实现只看得到收尾那段）。
                _iter_thought = ""
                if reasoning_field is not None:
                    if full_reasoning and _display_thought:
                        _iter_thought = full_reasoning
                else:
                    _inline_thinking, _ = _split_thinking(full_content)
                    if _inline_thinking and _display_thought:
                        _iter_thought = _inline_thinking
                if _iter_thought:
                    all_thoughts.append(_iter_thought)

                if not tool_calls:
                    if all_tool_calls:
                        yield f"data: {json.dumps({'type': 'tool_summary', 'tools': all_tool_calls})}\n\n"

                    if reasoning_field is not None:
                        answer = full_content
                    else:
                        thinking, answer = _split_thinking(full_content)

                    # 声称“文件已生成”但本轮没有成功保存：不要静默保留假声明
                    _save_ok = any(
                        (t.get("name") or "").startswith("save_") and not t.get("error")
                        for t in (all_tool_calls or [])
                    )
                    if answer and not _save_ok and re.search(r"文件(?:已|已经)生成\s*[：:]", answer):
                        _claim_note = (
                            "\n\n> ⚠️ 本轮没有实际写入文件（没有成功调用保存工具），"
                            "上面的「文件已生成」不作数。请重新发送需求。"
                        )
                        answer += _claim_note
                        yield f"data: {json.dumps({'type': 'token', 'content': _claim_note}, ensure_ascii=False)}\n\n"
                        agent_audit.record_event(
                            "file_claim_without_save",
                            session_id=session_id, user_id=user_id,
                            detail=(answer or "")[:200],
                        )

                    # 结束前推送本轮新增/被改写的产出文件，让前端在对话内可见可下载。
                    # 图片单独走 images，由前端渲染成气泡内图片，而不是文件卡片。
                    _all_new_files = _collect_new_output_files(
                        pub_id, _output_baseline, session_id, baseline_state=_output_state)
                    _new_files, _new_images = _split_output_images(_all_new_files)
                    # 生成/改动了应用首屏时自动补截图；模型显式调用过 screenshot_app
                    # 的话 preview.png 已在 _new_images 里，不会重复截。
                    try:
                        from server.screenshot_service import auto_screenshot_apps
                        _new_images += await asyncio.to_thread(
                            auto_screenshot_apps, _new_files, _new_images, pub_id, session_id)
                    except Exception as _se:
                        logger.warning(f"[SCREENSHOT] 自动截图跳过: {_se}")
                    if _new_files or _new_images:
                        yield f"data: {json.dumps({'type': 'files_created', 'files': _new_files, 'images': _new_images}, ensure_ascii=False)}\n\n"

                    # 不再生成 human_action 操作卡：文本回复已经足够，用户直接回一句话
                    # 即可。保留 Markdown 正文，只去掉裸标记，避免历史消息里再出现卡片。
                    _human_action = ""
                    if "【需要你操作】" in (answer or ""):
                        answer = (answer or "").replace("【需要你操作】", "").lstrip()
                        full_content = (full_content or "").replace("【需要你操作】", "").lstrip()
                    _ast_saved = _save_assistant_message_immediate(
                        session_id, answer, full_content,
                        search_info, all_thoughts, all_tool_calls, user_id,
                        files=_new_files if _new_files else None,
                        images=_new_images if _new_images else None,
                        human_action=None,
                        memory=_memory_trace,
                    )

                    yield f"data: {json.dumps({'type': 'done', 'memory': _memory_trace}, ensure_ascii=False)}\n\n"
                    _done_sent = True

                    # 后处理（标题生成等非关键操作）放到后台任务，避免阻塞流关闭
                    _captured = {
                        "session_id": session_id, "store": store, "message": message,
                        "answer": answer, "full_content": full_content,
                        "search_info": search_info, "all_thoughts": all_thoughts,
                        "all_tool_calls": all_tool_calls, "llm": llm,
                        "user_id": user_id, "iteration": iteration,
                        "_assistant_already_saved": _ast_saved,
                        "human_action": _human_action,
                    }
                    threading.Thread(target=_post_process_done, kwargs=_captured, daemon=True).start()
                    _messages_saved = True

                    # ⛔ 延迟执行自伤型工具：此刻消息已落库、done 已发出，
                    #    即使服务随即被关闭，本轮上下文与回复也不会丢。
                    if _deferred_tools:
                        _run_deferred_tools(
                            _deferred_tools, session_id, user_id,
                            iteration=iteration, pub_id=pub_id,
                            registry=registry, usage_sink=_usage_sink,
                        )
                    return

                assistant_msg = {
                    "role": "assistant",
                    "content": full_content,
                    "tool_calls": tool_calls
                }
                if full_reasoning:
                    assistant_msg["reasoning_content"] = full_reasoning
                chat_messages.append(assistant_msg)

                # ===== 工具执行（含敏感操作审批门）=====
                # 1) 分流：免审批 / 待审批（自伤型一律待审批并标 selfharm，
                #    批准后延迟到本轮结束、消息落库之后才执行 —— 流中执行会自杀）
                # 传工作区路径：终端策略据此判断「路径是否在工作区内」，工作区内的
                # 写文件/跑脚本自动放行；删除、安装、联网、越界仍走审批。
                _workspace = None
                try:
                    from agent.session_files import workspace_dir as _ws_dir
                    _proj = os.path.dirname(os.path.dirname(os.path.dirname(
                        os.path.abspath(__file__))))
                    _workspace = _ws_dir(_proj, str(pub_id), session_id)
                except Exception:
                    _workspace = None
                _safe, _pending = _classify_tool_calls(
                    registry, tool_calls, session_id, user_id, iteration,
                    workspace=_workspace)

                # 2) 敏感工具审批门（逐项否决；会话信任 / 角色免确认则跳过）
                # 终端工作区内命令已在 _classify_tool_calls 中直接归入免审批；
                # 删除/安装/联网/提权仍在这里逐项确认。
                _results_by_id = {}
                if _pending:
                    _trusted = trust_store.is_trusted(session_id, user_id)
                    _skip = _trusted or _role_exempt
                    if _skip:
                        # 免确认：直接执行，前端展示「已免确认」提示而非确认卡片
                        _reason = (
                            "本会话为「完全访问权限」，敏感操作将直接执行"
                            if _trusted
                            else "账号已授权免确认 (tools:execute_sensitive)，敏感操作将直接执行"
                        )
                        _items = [{
                            "item_id": p["tc"].get("id", ""),
                            "tool": p["name"],
                            "args": _mask_tool_args(p["name"], p["args"]),
                            "risk": registry.get_risk_level(p.get("key") or p["name"]),
                            "desc": registry.describe_tool_risk(p.get("key") or p["name"], p["args"]),
                            "detail": _approval_detail(p["name"], p["args"], _workspace or ""),
                            "skill": p.get("skill"),
                            "skill_summary": _skill_manifest_summary(p.get("skill")),
                        } for p in _pending]
                        audit_log("APPROVAL_SKIP", session=session_id, user=user_id,
                                   reason=_reason, tools=[i["tool"] for i in _items])
                        logger.info(f"敏感操作免确认直接执行 (session={session_id}, reason={_reason})")
                        # ---- 审计：免确认路径同样留痕（用户没看到审批，但操作确实执行了）----
                        agent_audit.record_approval_decision(
                            session_id, user_id, "skipped", {"_": "auto-approved"},
                            wait_ms=0,
                            items=[{"name": it["tool"], "args": it["args"]} for it in _items],
                            iteration=iteration,
                            skipped_reason=_reason,
                        )
                        yield f"data: {json.dumps({'type': 'approval_skipped', 'session_id': session_id, 'reason': _reason, 'items': _items}, ensure_ascii=False)}\n\n"
                        for p in _pending:
                            if p.get("selfharm"):
                                # 自伤型工具即使在免确认模式也只「批准并延迟」：
                                # 流中执行会杀掉正在进行的生成（2026-10-23 事故）
                                _deferred_tools.append({"tc": p["tc"], "name": p["name"], "args": p["args"]})
                                _results_by_id[p["tc"].get("id", "")] = {
                                    "name": p["name"], "arguments": p["args"],
                                    "result": "已免确认批准：将在本轮回复完成后执行（服务将重启，连接会短暂中断）",
                                    "error": False,
                                    "tool_call_id": p["tc"].get("id", ""),
                                }
                            else:
                                _results_by_id[p["tc"].get("id", "")] = None  # 待执行
                            yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"
                    else:
                        _items = [{
                            "item_id": p["tc"].get("id", ""),
                            "tool": p["name"],
                            "args": _mask_tool_args(p["name"], p["args"]),
                            "risk": registry.get_risk_level(p.get("key") or p["name"]),
                            "desc": registry.describe_tool_risk(p.get("key") or p["name"], p["args"]),
                            "detail": _approval_detail(p["name"], p["args"], _workspace or ""),
                            "skill": p.get("skill"),
                            "skill_summary": _skill_manifest_summary(p.get("skill")),
                        } for p in _pending]
                        _gid, _ = approval_store.create(session_id, user_id, _items)
                        _task_for_approval = get_running_task(session_id)
                        if _task_for_approval:
                            _task_for_approval.mark_waiting_approval()
                        yield f"data: {json.dumps({'type': 'approval_required', 'group_id': _gid, 'session_id': session_id, 'items': _items}, ensure_ascii=False)}\n\n"
                        # ---- 审计：记录发起了哪些敏感操作、等待用户决策 ----
                        agent_audit.record_approval_requested(
                            session_id, user_id, _gid,
                            [{"name": it["tool"], "args": it["args"]} for it in _items],
                            iteration=iteration,
                        )
                        _approval_t0 = time.time()
                        # 不设审批超时：用户未处理时任务保持等待，页面刷新/重连可恢复卡片。
                        _decisions = await approval_store.wait(_gid)
                        _task_for_approval = get_running_task(session_id)
                        if _task_for_approval:
                            _task_for_approval.mark_running()
                        # ---- 审计：记录用户的决策与等待时长 ----
                        agent_audit.record_approval_decision(
                            session_id, user_id, _gid, _decisions,
                            wait_ms=int((time.time() - _approval_t0) * 1000),
                            items=[{"name": it["tool"], "args": it["args"]} for it in _items],
                            iteration=iteration,
                        )
                        yield f"data: {json.dumps({'type': 'approval_resolved', 'group_id': _gid, 'decisions': _decisions}, ensure_ascii=False)}\n\n"
                        approval_store.cleanup(_gid)
                        # 用户批准的签名记入会话白名单：同操作再执行不再询问。
                        # ⛔ 自伤型工具（会终止服务进程，如重启服务）**永不记忆**——
                        # 否则「批准重启一次」变成 24 小时内模型可静默再重启
                        _approved_sigs = [
                            p["sig"] for p in _pending
                            if _decisions.get(p["tc"].get("id", "")) == "approve"
                            and not registry.blocks_during_stream(p.get("key") or p["name"])
                        ]
                        if _approved_sigs:
                            approval_store.remember_allowed(session_id, user_id, _approved_sigs)
                        for p in _pending:
                            _iid = p["tc"].get("id", "")
                            _dec = _decisions.get(_iid)
                            if p.get("selfharm"):
                                # 自伤型工具：批准 → 延迟到本轮结束后执行（流中执行会自杀）；
                                # 拒绝/跳过 → 不执行。**永不进批准记忆**（上面已过滤），
                                # 每次重启都要重新确认
                                if _dec == "approve":
                                    _deferred_tools.append({"tc": p["tc"], "name": p["name"], "args": p["args"]})
                                    _results_by_id[_iid] = {
                                        "name": p["name"], "arguments": p["args"],
                                        "result": "已确认：将在本轮回复完成后执行（服务将重启，连接会短暂中断）",
                                        "error": False,
                                        "tool_call_id": _iid,
                                    }
                                else:
                                    _results_by_id[_iid] = {
                                        "name": p["name"], "arguments": p["args"],
                                        "result": "Error: 用户未批准该操作（服务不会重启）", "error": True,
                                        "tool_call_id": _iid,
                                    }
                                yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"
                                continue
                            if _dec == "approve":
                                _results_by_id[_iid] = None  # 待执行
                                yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"
                            elif _dec == "skip":
                                # 跳过：不执行该工具，返回中性提示，流程继续
                                _results_by_id[_iid] = {
                                    "name": p["name"], "arguments": p["args"],
                                    "result": "⏭️ 用户已跳过此操作（未执行）",
                                    "skipped": True, "error": False,
                                    "tool_call_id": _iid,
                                }
                                yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"
                            else:
                                _results_by_id[_iid] = {
                                    "name": p["name"], "arguments": p["args"],
                                    "result": "Error: 用户已拒绝执行该敏感操作", "error": True,
                                    "tool_call_id": _iid,
                                }
                                yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"

                # 3) 无需审批的工具：标记执行并发送 tool_call
                for p in _safe:
                    _results_by_id[p["tc"].get("id", "")] = None
                    yield f"data: {json.dumps({'type': 'tool_call', 'name': p['name'], 'arguments': p['args'], 'id': p['tc'].get('id', ''), 'iteration': iteration + 1}, ensure_ascii=False)}\n\n"

                # 4) 汇总待执行列表，按 并行/串行 执行
                _to_exec = [p for p in (_safe + _pending)
                            if _results_by_id.get(p["tc"].get("id", "")) is None]
                _scope_blocked = [p for p in _to_exec
                                  if not _tool_in_access_scope(p["name"], _access_mode, _is_admin)]
                for p in _scope_blocked:
                    _results_by_id[p["tc"].get("id", "")] = {
                        "name": p["name"], "arguments": p["args"],
                        "result": f"Error: 当前访问范围（{_access_mode}）不允许执行 {p['name']}",
                        "error": True, "tool_call_id": p["tc"].get("id", ""),
                    }
                _to_exec = [p for p in _to_exec if p not in _scope_blocked]
                if len(_to_exec) > 0:
                    if len(_to_exec) == 1:
                        # 拆成两步：在 f-string 的替换字段里再嵌一个用「同种引号」的
                        # f-string，只有 Python 3.12+ 支持（PEP 701）。项目声明 3.10+，
                        # 这样写会让 chat.py 在 3.10/3.11 上导入即 SyntaxError —— 服务
                        # 根本起不来，而单测因为不 import 本模块，全绿也发现不了。
                        _one_status = json.dumps(
                            {"type": "status",
                             "content": f"正在调用工具: {_to_exec[0]['name']}..."}
                        )
                        yield f"data: {_one_status}\n\n"
                    else:
                        yield f"data: {json.dumps({'type': 'status', 'content': f'正在并行调用 {len(_to_exec)} 个工具...'})}\n\n"
                if len(_to_exec) == 0:
                    batch_results = [_results_by_id[tc.get("id", "")] for tc in tool_calls]
                elif len(_to_exec) == 1:
                    p = _to_exec[0]
                    try:
                        # 走 execute_gated 而不是 registry.execute：单工具同样要过
                        # 全局/单用户额度闸门，否则「一次只发一个」就能绕过全部上限。
                        # 异常与错误串的识别都在 execute_gated 内部完成。
                        result_str, error = await _run_sync(
                            execute_gated, registry,
                            _resolve_tool_name(registry, p["name"], user_id), p["args"],
                            user_id=user_id, public_id=pub_id, usage_sink=_usage_sink,
                            session_id=session_id,
                        )
                    except Exception as e:
                        result_str = f"工具执行错误: {str(e)}"
                        error = True
                    _results_by_id[p["tc"].get("id", "")] = {
                        "name": p["name"], "arguments": p["args"],
                        "result": result_str, "error": error,
                        "tool_call_id": p["tc"].get("id", ""),
                    }
                    batch_results = [_results_by_id[tc.get("id", "")] for tc in tool_calls]
                else:
                    _executor = ParallelToolExecutor()
                    _exec_res = await _run_sync(_executor.execute_batch, [p["tc"] for p in _to_exec], registry, user_id=user_id, public_id=pub_id, usage_sink=_usage_sink, session_id=session_id)
                    _map = {r["tool_call_id"]: r for r in _exec_res}
                    for p in _to_exec:
                        _results_by_id[p["tc"].get("id", "")] = _map.get(p["tc"].get("id", ""), {
                            "name": p["name"], "arguments": p["args"],
                            "result": "Error: 工具执行结果缺失", "error": True,
                            "tool_call_id": p["tc"].get("id", ""),
                        })
                    batch_results = [_results_by_id[tc.get("id", "")] for tc in tool_calls]

                for i, tool_call in enumerate(tool_calls):
                    r = batch_results[i]
                    yield f"data: {json.dumps({'type': 'tool_result', 'name': r['name'], 'content': r['result'], 'id': r.get('tool_call_id', ''), 'iteration': iteration + 1, 'skipped': bool(r.get('skipped')), 'error': bool(r.get('error'))}, ensure_ascii=False)}\n\n"

                    all_tool_calls.append({
                        "iteration": iteration + 1,
                        "name": r["name"],
                        "arguments": r["arguments"],
                        "result": r["result"],
                        "error": r["error"],
                        "skipped": bool(r.get("skipped")),
                    })

                    # ---- 审计：记录每次工具调用（名称/参数/结果摘要/成败）----
                    agent_audit.record_tool(
                        session_id, user_id, r["name"],
                        arguments=r.get("arguments"),
                        result=r.get("result"),
                        error=r.get("error"),
                        iteration=iteration,
                        risk_level=registry.get_risk_level(r["name"]),
                    )
                    # 调用签名供 loop_guard 判"是否在重复同一件事"
                    _iter_signatures.append(_call_signature(r["name"], r.get("arguments")))

                    chat_messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "name": r["name"],
                        "content": r["result"],
                    })

                    # 记录本轮事实（实际决策在迭代末尾统一做，避免按工具名计数失效）
                    _iter_tool_names.add(r["name"])
                    _iter_tool_args.append((r["name"], r.get("arguments")))
                    if r["error"]:
                        _iter_failed = True
                        _iter_fail_signatures.append(
                            _call_signature(r["name"], r.get("arguments")))
                    _rr = r.get("result") or ""
                    if isinstance(_rr, str) and (
                        "权限不足" in _rr or "permission denied" in _rr.lower() or "无权限" in _rr
                    ):
                        _iter_perm_denied = True
                        # 签名供防护 2 判「同一权限错误」：首次豁免、第 2 次才硬停
                        _iter_perm_signatures.append(
                            _call_signature(r["name"], r.get("arguments")))

                # === 迭代级防护：防止模型陷入“调用-失败/诊断-再调用”死循环 ===
                # 三道防护（失败宽限 / 权限豁免+硬停 / 空转重复检测）统一在此判定
                _stop_msg, _stop_answer = _eval_loop_guard(
                    _loop_state, partial(_snapshot_output_files, pub_id, session_id),
                    _iter_failed, _iter_perm_denied, _iter_tool_names,
                    _iter_signatures, _iter_fail_signatures,
                    _iter_perm_signatures, _iter_tool_args,
                )
                # 防护 5 的「先提醒」：把提示作为系统消息塞回本轮上下文，
                # 不中断任务，让模型下一轮直接动手而不是继续 ls/pwd。
                _guard_nudge = _loop_state.pop("nudge", None)
                if _guard_nudge:
                    # 挂在最后一条工具结果里，而不是新增 system 消息：
                    # 部分 OpenAI 兼容网关只接受开头一条 system，中途插入会 400。
                    _nudge = "\n\n【系统提醒】" + _guard_nudge
                    if chat_messages and chat_messages[-1].get("role") == "tool":
                        chat_messages[-1]["content"] = (chat_messages[-1].get("content") or "") + _nudge
                    else:
                        chat_messages.append({"role": "user", "content": _guard_nudge})
                # 防护触发/豁免事件落审计（豁免不中断任务，但没有记录就永远调不了参）
                _new_events = _loop_state.get("guard_events", [])[_guard_events_sent:]
                _guard_events_sent = len(_loop_state.get("guard_events", []))
                for _evt in _new_events:
                    agent_audit.record_event(
                        "loop_guard", session_id=session_id, user_id=user_id,
                        rule=_evt.get("rule"), detail=_evt.get("detail"),
                        iteration=iteration,
                    )
                if _stop_msg is not None:
                    # 先推送本轮可能已产生的产出文件/图片，保证用户可见
                    _stop_all_files = _collect_new_output_files(
                        pub_id, _output_baseline, session_id, baseline_state=_output_state)
                    _stop_files, _stop_images = _split_output_images(_stop_all_files)
                    try:
                        from server.screenshot_service import auto_screenshot_apps
                        _stop_images += await asyncio.to_thread(
                            auto_screenshot_apps, _stop_files, _stop_images, pub_id, session_id)
                    except Exception as _se:
                        logger.warning(f"[SCREENSHOT] 中断时自动截图跳过: {_se}")
                    if _stop_files or _stop_images:
                        yield f"data: {json.dumps({'type': 'files_created', 'files': _stop_files, 'images': _stop_images}, ensure_ascii=False)}\n\n"
                    yield f"data: {json.dumps({'type': 'status', 'content': '检测到工具调用异常，提前结束'})}\n\n"
                    if all_tool_calls:
                        yield f"data: {json.dumps({'type': 'tool_summary', 'tools': all_tool_calls})}\n\n"
                    if not _done_sent:
                        # 中断时不要把用户已经看到的回答丢掉：能保住多少保多少，
                        # 说明追加在后面（正文为空时才只存说明）。
                        _kept = _answer_so_far.strip()
                        _saved_text = (f"{_kept}\n\n---\n{_stop_answer}" if _kept else _stop_answer)
                        _save_assistant_message_immediate(
                            session_id, _saved_text, "",
                            search_info, all_thoughts, all_tool_calls, user_id,
                            files=_stop_files if _stop_files else None,
                            images=_stop_images if _stop_images else None,
                        )
                        _done_sent = True
                    yield f"data: {json.dumps({'type': 'error', 'content': _stop_msg})}\n\n"
                    _captured = {
                        "session_id": session_id, "store": store, "message": message,
                        "answer": _stop_answer, "full_content": "",
                        "search_info": search_info, "all_thoughts": all_thoughts,
                        "all_tool_calls": all_tool_calls, "llm": llm,
                        "user_id": user_id, "iteration": iteration,
                        "_assistant_already_saved": True,
                    }
                    threading.Thread(target=_post_process_done, kwargs=_captured, daemon=True).start()
                    _messages_saved = True
                    return

            if all_tool_calls:
                yield f"data: {json.dumps({'type': 'tool_summary', 'tools': all_tool_calls})}\n\n"
            logger.info(
                f"已达最大迭代次数 max_iterations={max_iterations} "
                f"(user={user_id}, session={session_id or '-'}, "
                f"使用工具={[t['name'] for t in all_tool_calls]})"
            )
            yield f"data: {json.dumps({'type': 'error', 'content': '已达到最大迭代次数'})}\n\n"
        except Exception as e:
            logger.error(f"对话处理异常 (user={user_id}, session={session_id}): {e}", exc_info=True)
            yield f"data: {json.dumps({'type': 'error', 'content': f'对话处理异常: {str(e)[:200]}'})}\n\n"


    finally:
        if not _done_sent:
            # 异常/中断退出时仍推送本轮新增的产出文件，保证用户可见
            _new_files = _collect_new_output_files(pub_id, _output_baseline, session_id, baseline_state=_output_state)
            if _new_files:
                yield f"data: {json.dumps({'type': 'files_created', 'files': _new_files}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        # Fallback: 异常/中断退出时兜底保存。
        # ⚠️ 2026-10-23 事故：原逻辑只在「已产出真实助手内容」时才写助手消息，
        #    流在 iteration=5 就断掉（还没产出文本）→ 助手消息一条没落库 →
        #    用户刷新后上下文只剩自己的提问，看不到"这一轮发生过什么"。
        # 现在改为：无论是否产出文本，都落一条**明确说明中断原因**的助手记录，
        # 并把本轮已执行的工具调用一并带上，便于回看。
        if not _messages_saved and session_id and message and not hidden_user_message:
            try:
                # 以库里的最新消息为基准：用户消息在流开始时已经落过库
                # （_save_user_message_immediate）。旧实现无条件再 append 一次，
                # 于是「服务重启/手动停止」后历史里会出现两条一样的提问
                # （2026-12-08 现场：用户消息重复，模型以为用户问了两遍）。
                _fb = _load_session_messages(session_id) or []
                if not any(m.get("role") == "user" and m.get("content") == message for m in _fb):
                    _fb.append({"role": "user", "content": message})
                _used = [t.get("name") for t in (all_tool_calls or []) if t.get("name")]
                if _assistant_content_produced:
                    _kept_fb = _answer_so_far.strip()
                    _fb.append({
                        "role": "assistant",
                        "content": _kept_fb if _kept_fb else "(本轮已中断，未形成最终回答；本轮工具记录已保留。回复「继续」可接着做。)",
                    })
                else:
                    _detail = f"（已调用工具：{'、'.join(_used)}）" if _used else ""
                    _fb.append({
                        "role": "assistant",
                        "content": f"(本轮执行中断，未产生回复{_detail}。回复“继续”可接着做。)",
                    })
                if all_tool_calls:
                    _fb.append({
                        "role": "assistant",
                        "content": "",
                        "tools": all_tool_calls,
                    })
                _persist_messages(session_id, _fb, None, user_id)
                logger.warning(f"消息通过 fallback 保存 (session={session_id}, has_content={_assistant_content_produced}, tools={len(all_tool_calls or [])})")
            except Exception as e:
                logger.error(f"Fallback 保存消息失败 (session={session_id}): {e}")
        agent_audit.record_turn(
            session_id, user_id, "finish" if _done_sent else "abort",
            iterations=iteration + 1,
            tools_used=[t.get("name") for t in (all_tool_calls or [])],
            assistant_saved=_messages_saved,
            deferred_tools=[p.get("name") for p in (_deferred_tools or [])],
        )
        clear_context()


async def _run_chat_background(task: SessionTask, message: str, session_id: str,
                                web_search: str, user_id: int, show_thought: bool,
                                public_id: str = None, selected_skills: list = None,
                                uploaded_files: list = None, selected_agents: list = None,
                                hidden_user_message: bool = False):
    """后台运行聊天任务：消费 _stream_chat 生成器，将事件放入 SessionTask 缓冲区。

    与客户端连接解耦 — 即使客户端断开，任务也继续运行直到完成。
    """
    try:
        async for event in _stream_chat(
            message=message,
            session_id=session_id,
            web_search=web_search,
            user_id=user_id,
            show_thought=show_thought,
            public_id=public_id,
            selected_skills=selected_skills,
            uploaded_files=uploaded_files,
            selected_agents=selected_agents,
            hidden_user_message=hidden_user_message,
        ):
            task.add_event(event)
    except asyncio.CancelledError:
        approval_store.cancel_session(session_id)
        if getattr(task, "_bg_task", None) is not None and getattr(task._bg_task, "stopped_by_user", False):
            logger.info(f"后台任务被用户取消 (session={session_id})")
        else:
            # 服务关闭 / 外部取消：这类中断会同时带走所有运行中的任务，
            # 日志里必须能直接看出来，不能和用户点停止混为一谈。
            logger.warning(f"后台任务被服务关闭/外部取消 (session={session_id})")
        try:
            task.add_event(f"data: {json.dumps({'type': 'done'})}\n\n")
        except Exception:
            pass
        task.mark_failed("cancelled")
        asyncio.get_running_loop().call_later(
            300, lambda: remove_running_task(session_id, task))
    except Exception as e:
        logger.error(f"后台聊天任务异常 (session={session_id}): {e}", exc_info=True)
        try:
            task.add_event(f"data: {json.dumps({'type': 'error', 'content': f'内部错误: {str(e)}'})}\n\n")
            task.add_event(f"data: {json.dumps({'type': 'done'})}\n\n")
        except Exception:
            pass
        task.mark_failed(str(e))
    else:
        task.mark_completed()
        # 任务完成后延迟清理（保留 5 分钟供前端查询状态）。
        # 必须带上 task 做身份比对：否则清理旧任务时可能误删同会话的新任务
        # （见 remove_running_task 的注释）。
        asyncio.get_running_loop().call_later(
            300, lambda: remove_running_task(session_id, task))
    finally:
        # 任务生命周期终结登记：跑了这里（完成/失败/取消）就不是「中断」。
        # 进程被杀的场景进不了 finally —— 那类留给启动对账标 interrupted。
        try:
            from server.stores.usage import finalize_pending
            finalize_pending(session_id)
        except Exception:
            pass


async def _subscribe_to_task(task: SessionTask):
    """订阅任务事件并转发给客户端 SSE。

    模型长时间不吐 token 时（深度思考/上游慢），这里每 10 秒发一条 SSE
    注释心跳：代理和浏览器不会把空闲连接判死，前端也不会看到「连接已断」。
    """
    q = await task.subscribe()
    started = asyncio.get_running_loop().time()
    try:
        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=10)
            except asyncio.TimeoutError:
                # 用 data 事件而不是纯注释：前端能把「还在等模型」显示出来，
                # 同时这条事件也维持了 SSE 连接。正文一开始输出就会被收起。
                elapsed = int(asyncio.get_running_loop().time() - started)
                yield (f"data: {json.dumps({'type': 'heartbeat', 'elapsed': elapsed, 'content': f'模型仍在响应…已等待 {elapsed}s'}, ensure_ascii=False)}\n\n")
                continue
            if event is None:  # 流结束信号
                break
            yield event
    finally:
        task.unsubscribe(q)


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.post("/human-resume/{session_id}")
async def human_resume(session_id: str, request: Request):
    """人类完成操作后，在同一会话里续跑一轮（不写入可见用户消息）。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    from server.database import get_session
    s = get_session(session_id)
    if not s or s.get("user_id") != user["db_id"]:
        raise HTTPException(status_code=404, detail="会话不存在")
    existing = get_running_task(session_id)
    _alive = bool(existing and (
        existing.status in ("running", "waiting_approval")
        or (existing._bg_task and not existing._bg_task.done())
    ))
    if _alive:
        raise HTTPException(status_code=409, detail="该会话有正在执行的任务")
    msgs = s.get("messages") or []
    last = msgs[-1] if msgs else {}
    if last.get("role") != "assistant" or not last.get("human_action"):
        raise HTTPException(status_code=400, detail="没有待继续的 human handoff")
    message = "我已完成上述操作，请基于当前结果继续。"
    task = SessionTask(session_id, message, user["db_id"])
    task.hidden_user_message = True
    try:
        set_running_task(session_id, task)
    except RuntimeError:
        raise HTTPException(status_code=409, detail="该会话有正在执行的任务")
    task._bg_task = asyncio.create_task(
        _run_chat_background(task, message, session_id, "off", user["db_id"], False,
                             public_id=user["public_id"],
                             hidden_user_message=True)
    )
    return {"started": True, "session_id": session_id}


@router.post("/stream")
async def chat_stream(body: ChatRequest, request: Request):
    # 附件本身就是一轮输入：允许只发截图/文档，不强制补文字。
    if not body.message.strip() and not (body.uploaded_files or []):
        raise HTTPException(status_code=400, detail="消息和附件不能同时为空")

    # 消息长度限制
    if len(body.message) > MAX_MESSAGE_LENGTH:
        raise HTTPException(status_code=413, detail=f"消息过长，最大允许 {MAX_MESSAGE_LENGTH} 字符，当前 {len(body.message)} 字符")

    user = get_current_user(request)

    # 验证会话：必须存在【且属于本人】。
    # 只判存在会让任意登录用户拿着他人 session_id 读其全部历史、并把消息写进他人会话。
    # 不存在与非本人统一返回 404（与 sessions.py 口径一致，不泄露会话是否存在）。
    if body.session_id:
        from server.database import get_session
        _s = get_session(body.session_id)
        if not _s or _s.get("user_id") != user["db_id"]:
            raise HTTPException(status_code=404, detail="会话不存在")

    # 检查该会话是否已有正在运行的任务
    existing = get_running_task(body.session_id)
    _alive = bool(existing and (
        existing.status in ("running", "waiting_approval")
        or (existing._bg_task and not existing._bg_task.done())
    ))
    if _alive:
        raise HTTPException(status_code=409, detail="该会话有待审批/执行中的任务，请先处理")

    # 创建后台任务
    task = SessionTask(body.session_id, body.message, user["db_id"])
    try:
        set_running_task(body.session_id, task)
    except RuntimeError:
        raise HTTPException(status_code=409, detail="该会话有正在执行的任务，请等待完成")

    # 【任务生命周期登记】注意：不在这里登记，改在 _stream_chat 真正要调模型之前
    # （见下方 mark_pending 调用处的注释）—— 否则 /help、/reset 这类不调模型的
    # 轮次会被启动对账判成「已终结但一笔账没记」的异常任务，造成假的未记账告警。

    # 【立即持久化用户消息】刷新/断连后不再丢失用户输入
    # 用独立线程写库，不阻塞 SSE 响应
    _sid_for_save = body.session_id
    _msg_for_save = body.message
    _uid_for_save = user["db_id"]
    _files_for_save = body.uploaded_files or []
    threading.Thread(
        target=_save_user_message_immediate,
        args=(_sid_for_save, _msg_for_save, _uid_for_save, _files_for_save),
        daemon=True,
    ).start()

    # 启动后台 asyncio.Task（与客户端连接解耦）
    task._bg_task = asyncio.create_task(
        _run_chat_background(task, body.message, body.session_id, body.web_search, user["db_id"], body.show_thought, public_id=user["public_id"], selected_skills=body.selected_skills, uploaded_files=body.uploaded_files, selected_agents=body.selected_agents)
    )

    # 返回 SSE 响应（订阅任务事件）
    return StreamingResponse(
        _subscribe_to_task(task),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post("/regenerate/{session_id}")
async def regenerate_last_turn(session_id: str, request: Request):
    """重新生成最后一轮回答。

    做法不是「再问一次」，而是先把最后一条用户消息及其之后的回复从历史里删掉，
    再把这条消息原样交回前端重新发一次 /stream —— 于是：
    - 用户消息会由 /stream 重新追加一遍，历史里不会出现两条一样的提问；
    - 助手回复、思考过程、工具调用、产出文件全部重新生成，不复用旧结果；
    - 上一轮若中途出错（回答是报错文本），重新生成也能把那条脏回复清掉。
    """
    user = get_current_user(request)
    from server.database import get_session as db_get_session
    session = db_get_session(session_id)
    # 统一 404：不把「这个 ID 存在」这个事实泄漏给非归属用户
    if not session or session.get("user_id") != user["db_id"]:
        raise HTTPException(status_code=404, detail="会话不存在")

    running = get_running_task(session_id)
    if running and running.status == "running":
        raise HTTPException(status_code=409, detail="该会话有正在执行的任务，请等待完成")

    # 直接用刚才这次读取的结果，不再多查一次库（两步之间若有新消息写入，反而会截错位置）
    messages = session.get("messages") or []
    last_user = -1
    for idx in range(len(messages) - 1, -1, -1):
        if (messages[idx] or {}).get("role") == "user":
            last_user = idx
            break
    if last_user < 0:
        raise HTTPException(status_code=400, detail="没有可重新生成的消息")

    text = (messages[last_user].get("content") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="最后一条消息为空，无法重新生成")
    # 指令（/reset 等）不是提问，重放会重复执行一次副作用
    if text.startswith("/"):
        raise HTTPException(status_code=400, detail="指令消息不支持重新生成")

    _save_session_messages(session_id, messages[:last_user], user_id=user["db_id"])
    logger.info(
        f"[REGENERATE] session={session_id} 丢弃 {len(messages) - last_user} 条消息后重跑"
        f"（user_id={user['db_id']}）"
    )
    return {"message": text, "dropped": len(messages) - last_user}


@router.get("/subscribe/{session_id}")
async def subscribe_to_stream(session_id: str, request: Request):
    """订阅正在运行的任务事件流（用于切换 session 后重连）"""
    user = get_current_user(request)
    task = get_running_task(session_id)
    if not task:
        raise HTTPException(status_code=404, detail="没有正在运行的任务")
    if task.user_id != user["db_id"]:
        raise HTTPException(status_code=403, detail="无权访问")

    return StreamingResponse(
        _subscribe_to_task(task),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post("/stop/{session_id}")
async def stop_task(session_id: str, request: Request):
    """停止正在运行的后台任务（含「正在等你审批」的状态）。"""
    user = get_current_user(request)
    task = get_running_task(session_id)
    if not task:
        raise HTTPException(status_code=404, detail="没有正在运行的任务")
    if task.user_id != user["db_id"]:
        raise HTTPException(status_code=403, detail="无权操作")

    # ⚠️ 判据以后台 asyncio.Task 是否还活着为准，**不要看 task.status**。
    # 旧实现写的是 `if task.status != "running": 400 任务已结束`，而等审批时
    # status 是 waiting_approval —— 恰恰是最需要停的场景被挡成 400。前端
    # 的 stopGeneration 又不检查 res.ok，于是「点了停止，界面转一下又恢复，
    # 后台任务继续跑」，日志里连一条取消记录都没有（2026-12-03 用户反馈）。
    if not task.can_stop():
        # 任务已经结束：清掉可能残留的待审批记录，避免刷新后又弹出来
        approval_store.cancel_session(session_id)
        return {"success": True, "message": "任务已结束"}

    bg = task._bg_task
    if bg is not None and not bg.done():
        # 区分「用户按了停止」和「服务关闭把任务一起取消」：两者都会走
        # CancelledError，但日志与状态不能都写成「用户取消」（2026-12-08
        # 服务重启期间的用户任务被记成「用户取消」，排查时差点找错方向）。
        bg.stopped_by_user = True
        bg.cancel()
    # 等待审批中的任务被取消后，卡片不能继续可点：一并标记为该会话作废
    approval_store.cancel_session(session_id)
    logger.info(f"已取消 session {session_id} 的后台任务（status={task.status}）")
    return {"success": True, "message": "任务已停止"}


@router.get("/commands", response_model=list[dict])
def get_commands():
    return [
        {"command": "/help", "description": "显示帮助信息", "category": "通用"},
        {"command": "/reset", "description": "重置对话上下文", "category": "对话"},
    ]
