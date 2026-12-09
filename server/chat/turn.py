"""本轮上下文构建：文档/图片/技能/智能体/工具筛选与模型解析。

每个函数只回答「这一轮该发什么」，不负责发请求、不写会话。
数据库访问全部是函数内延迟导入，避免模块加载期拉起 server.database。
"""
import os

from agent.logger import get_logger
from server.user_tools import (
    is_foreign_user_tool as _is_foreign_user_tool,
    strip_prefix as _strip_tool_prefix,
)

logger = get_logger("chat")


def _get_disabled_skills(user_id: int) -> set:
    """获取当前用户禁用的技能名称集合（失败时返回空集，即不禁用任何技能）"""
    from server.database import get_disabled_system_skills
    try:
        return get_disabled_system_skills(user_id) or set()
    except Exception as e:
        logger.debug(f"获取禁用技能失败 (user={user_id}): {e}")
        return set()


def _collect_selected_skills(skill_registry, user_id: int, selected_skills: list) -> list:
    """把用户勾选的技能名解析成 Skill 对象列表（供置顶注入）。

    过滤规则：
      - 不存在的名字直接跳过（前端可能残留已卸载的技能）；
      - 已被用户禁用的不注入（勾选不能越过禁用开关）；
      - 最多取 5 个，防止一次勾选太多把系统提示撑爆。
    """
    if not selected_skills or not skill_registry:
        return []
    try:
        disabled = _get_disabled_skills(user_id)
    except Exception:
        disabled = set()
    try:
        user_skills = skill_registry.get_user_skills(user_id) or {}
    except Exception:
        return []
    chosen = []
    for name in selected_skills[:5]:
        if not isinstance(name, str) or not name.strip():
            continue
        skill = user_skills.get(name.strip())
        if skill is None or name in disabled:
            continue
        chosen.append(skill)
    return chosen


def _collect_selected_agents(selected_agents: list, user_id: int = None) -> list:
    """把用户勾选的智能体名收敛成白名单内的委派工具名。

    关键点：绝不把前端传来的字符串直接拼进提示词。否则用户（或伪造请求）
    可以注入任意指令。只有通用池或**本人个人池**里真实存在的名字才被接受。

    个人池在 AgentPool 里的键带 u{db_id}__ 前缀（防串用户），但模型看到的
    委派工具名是干净的 delegate_{name}，提示词里也必须用干净名 —— 这里统一
    返回干净名，归属由工具层的三层隔离兜底。
    """
    if not selected_agents:
        return []
    available = set()
    try:
        try:
            from __main__ import get_agent_pool
        except ImportError:
            from server.main import get_agent_pool
        pool = get_agent_pool()
        available |= {
            n for n in getattr(pool, "list_agents", lambda: [])()
            if not n.startswith("u") or "__" not in n
        }
    except Exception:
        pass
    if user_id:
        try:
            from server.database import get_user_agents
            available |= {
                a["agent_name"] for a in get_user_agents(user_id, enabled_only=True)
            }
        except Exception:
            pass
    chosen = []
    for name in selected_agents[:5]:
        if not isinstance(name, str):
            continue
        name = name.strip()
        if name in available and name not in chosen:
            chosen.append(name)
    return chosen


def _select_round_documents(dir_doc_names: list, uploaded_files: list,
                            last_round_files: list, message_text: str):
    """按需选择要注入文本上下文的文档（替代原来的全量注入）。

    背景：会话上传目录跨轮累积、从不清空。旧实现每轮把所有历史文档全文
    注入系统提示词，token 随文档数线性增长，大文档会话越来越慢。
    文档与图片不同 —— 文档有「基于我刚上传的文档…」的跨轮引用需求，
    不能简单按轮隔离，故按四类信号按需注入：

      1. **本轮上传/引用的文档**：uploaded_files 里的文档（含用户用
         「@ 引用对话中的文件」主动引用的历史文件 —— 它走同一通道）；
      2. **消息文本提到文件名的历史文档**：用户说「基于 report.docx 改成表格」，
         按文件名子串匹配（兼容不带扩展名的口语，如「report」）；
      3. **最近一轮上传的文档**：覆盖「刚才那个文档」这类无名称指代；
      4. **老会话降级**：历史消息里没有上传清单（本次改造前的会话），
         无法判断轮次 → 保持全量注入，兼容优先。

    返回 (要注入文本上下文的文件名 set, 是否需要按需模式)。
    """
    dir_doc_names = list(dir_doc_names or [])
    this_round = {str(f).strip() for f in (uploaded_files or []) if f}
    last_round = {str(f).strip() for f in (last_round_files or []) if f}
    text = (message_text or "").lower()

    if last_round_files is None:
        # 老会话：无历史上传清单 → 全量注入（旧行为）
        return set(dir_doc_names), False

    selected = set()
    # 1. 本轮上传/引用（目录里真实存在的才算，防前端乱传名字）
    selected |= {f for f in this_round if f in dir_doc_names}
    # 2. 消息文本提及（完整文件名直接匹配；去扩展名的主名需 ≥2 字符，
    #    单字母主名误匹配率太高，宁可漏匹配也不乱注入）
    for name in dir_doc_names:
        if name in selected:
            continue
        if name.lower() in text:
            selected.add(name)
            continue
        base = os.path.splitext(name)[0].lower()
        if len(base) >= 2 and base in text:
            selected.add(name)
    # 3. 最近一轮上传的文档（无名称指代兜底）
    #    ⚠️ 只在消息真的在指代上文时才回灌。之前是无条件注入 —— 用户传过一次 md
    #    之后，后面每一句「你是被什么拦截了吗」都会把那份文档重新塞进上下文，
    #    用户看到气泡挂着旧文档、模型也一直以为还在讨论它。
    #    指代信号：刚才/这个/那份/上面/继续/它 等；纯新话题一律不带。
    if _has_cross_turn_reference(text):
        selected |= {f for f in last_round if f in dir_doc_names}
    return selected, True


# 跨轮指代信号：命中其中任意一个，才认为用户在指代「刚才那个文档」。
# 判据刻意偏保守 —— 宁可让用户重传/引用一次，也不要把旧文档粘到无关提问上。
_CROSS_TURN_SIGNALS = (
    "刚才", "刚刚", "此前", "之前那个", "上面那个", "上面提到", "前面那个",
    "这个文档", "这份文档", "那个文档", "那份文档", "该文件", "这个文件",
    "它", "继续", "接着", "同上", "照着", "按刚才", "根据刚才",
)


def _has_cross_turn_reference(text: str) -> bool:
    """判断消息文本是否在指代「上一轮上传的文档」（无名称指代）。"""
    t = (text or "").lower()
    return any(sig in t for sig in _CROSS_TURN_SIGNALS)


_ENV_COUNT_CAP = 200


def _count_files(path: str) -> int:
    """目录下文件数（不递归子目录，前端/模型只需要量级）。"""
    n = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if n >= _ENV_COUNT_CAP:
                    break
                if e.is_file() and not e.name.startswith("."):
                    n += 1
                elif e.is_dir() and not e.name.startswith("."):
                    try:
                        n += sum(1 for _ in os.scandir(e.path)
                                 if _.is_file() and not _.name.startswith("."))
                    except OSError:
                        pass
    except OSError:
        pass
    return min(n, _ENV_COUNT_CAP)


def _build_environment_prompt(pub_id: str, session_id: str, user_id: int) -> str:
    """工作区环境自述：我在哪、这里有什么、该用什么工具。

    2026-12-08 实测：一个 25 次调用的任务里 15 次是 `ls` / `pwd` / `sed` /
    `grep` 探查环境，每次都是一轮完整模型调用（3–9 秒）。模型不是不会做，
    是信息不全只能摸。这里把「工作区路径 / 目录与文件数 / 技能目录 / 直连工具」
    一次性摆到面前，并明确「不要再用终端探查」。
    """
    if not pub_id or not session_id:
        return ""
    from agent.session_files import workspace_dir
    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ws = workspace_dir(project_root, str(pub_id), str(session_id))
    rel_ws = f"document_output/{pub_id}/workspaces/{session_id}"
    lines = ["", "", "【工作区环境】（已为你列好，不要再用 terminal_run 执行 ls / pwd / find / sed 探查）"]
    lines.append(f"- 根目录：{rel_ws}/（终端与文件工具的当前目录就是它，直接用相对路径）")

    if os.path.isdir(ws):
        try:
            entries = sorted(e.name for e in os.scandir(ws) if e.is_dir() and not e.name.startswith("."))
        except OSError:
            entries = []
        dirs = []
        for name in entries[:12]:
            n = _count_files(os.path.join(ws, name))
            if n or name in ("uploads", "files", "apps"):
                dirs.append(f"{name}/（{n} 个文件）")
        if dirs:
            lines.append("- 已有目录：" + "、".join(dirs))
        if not entries:
            lines.append("- 目录还是空的")
    else:
        lines.append("- 工作区还没建（第一次保存文件时会自动创建）")

    # 用户技能目录：模型改技能时应该直连，不要用终端搬文件
    skill_names = []
    try:
        sroot = os.path.join(project_root, "agent", "skills", "user", str(int(user_id)))
        if os.path.isdir(sroot):
            skill_names = sorted(d for d in os.listdir(sroot)
                                 if not d.startswith(".") and os.path.isdir(os.path.join(sroot, d)))
    except Exception:
        pass
    lines.append(
        f"- 技能目录：`agent/skills/user/{int(user_id)}/<技能名>/`；已有技能："
        + ("、".join(skill_names[:10]) if skill_names else "无")
    )

    lines.append(
        "- 工具约定：读文档正文用 `read_uploaded_document(path)`（支持分页）；"
        "看/改技能用 `list_skill_files` / `read_skill_file` / `write_skill_file`；"
        "看工作区文件用 `list_workspace_files`。**不要用 terminal_run 做这些事**，"
        "也不要用 `cp` 往技能目录搬脚本。"
    )
    lines.append(
        "- 保存文档后先看返回里的 `[自检]` / `[排版提示]`；有未通过项先按差异修正再回答，"
        "不要在未通过时说「已完成 / 100% 达标」。"
    )
    return "\n".join(lines)


def _build_doc_index_prompt(all_names: list, injected: set, on_demand: bool) -> str:
    """构建「会话文档清单」提示词片段。

    让模型知道本会话传过哪些文档、哪些的内容当前可见。用户引用了
    未注入的文档时，引导用户重新上传或用「@ 引用对话中的文件」，
    而不是让模型凭空猜测内容。
    """
    if not all_names:
        return ""
    lines = ["\n\n【本会话已上传的文档】（按上传时间倒序；标注「内容已注入」的其正文已包含在下方上下文中）"]
    for name in all_names:
        tag = "，内容已注入" if name in injected else "，内容未注入"
        lines.append(f"- {name}{tag}")
    if on_demand and len(injected) < len(all_names):
        lines.append(
            "若用户引用了「内容未注入」的文档，请提示用户重新上传该文件，"
            "或在输入框用「@ 引用对话中的文件」选中它 —— 不要凭空猜测未注入文档的内容。"
        )
    return "\n".join(lines)


def _build_upload_index_prompt(all_names: list, injected_docs: set,
                               round_files: list, image_exts) -> str:
    """构建「本会话上传文件」清单，明确告诉模型文件在工作区哪里。

    背景（2026-12-01）：上传文件原来存在 sessions/{sid}/uploads，工作区外；
    模型看不到目录、也没有路径提示，只能猜绝对路径或让终端去翻 —— 每次都要审批。
    现在统一进 workspaces/{sid}/uploads，这份清单负责把「相对路径」直接喂到模型嘴边。

    Args:
        all_names: 会话上传目录里的全部文件名（图片 + 文档）
        injected_docs: 正文已经注入上下文的文档名
        round_files: 前端上报的「本轮上传」文件名
        image_exts: 图片扩展名集合（小写，带点）
    """
    names = [str(n) for n in (all_names or []) if n]
    if not names:
        return ""
    this_round = {str(f).strip() for f in (round_files or []) if f}
    exts = {str(e).lower() for e in (image_exts or [])}
    lines = [
        "",
        "",
        "【本会话的上传文件】都在会话工作区的 uploads/ 下，"
        "用相对路径访问（不要用绝对路径，也不要到 document_output 根目录去找）：",
    ]
    for name in names[:20]:
        ext = os.path.splitext(name)[1].lower()
        if ext in exts:
            sent = "本轮已上传，内容是否可见取决于当前模型的视觉能力" if name in this_round \
                else "历史图片，本轮未随消息发送"
            lines.append(f"- uploads/{name}（图片；{sent}；需要 OCR/裁剪时读这个文件）")
        else:
            tag = "正文已注入" if name in (injected_docs or set()) else "正文未注入"
            lines.append(f"- uploads/{name}（文档；{tag}）")
    if len(names) > 20:
        lines.append(f"- ……另有 {len(names) - 20} 个文件未列出，用 list_workspace_files 查看")
    lines.append(
        "需要确认文件是否存在，用 list_workspace_files 或 `ls uploads/`；"
        "不要猜文件名，也不要复制到别的目录再读。"
    )
    return "\n".join(lines)


def _context_messages(messages: list) -> list:
    """裁出「这次要送给模型的那一段」历史。

    两条规则：
    1. `/reset` 是**上下文边界**：标记之前的消息仍留在会话里（用户能往回翻），
       但不再送给模型。边界 = 最后一条带 `context_reset` 的消息之后。
    2. 斜杠命令本身（`/reset`、`/help`）永远不送模型 —— 它们是指令，不是对话内容。

    为什么不做成"清空 messages"：那会把用户的对话记录一起删掉（2026-10-24 反馈
    「重置上下文后，之前的上下文丢失」）。记录该留，记忆该断，是两件事。
    """
    _start = 0
    for i, m in enumerate(messages or []):
        if isinstance(m, dict) and m.get("context_reset"):
            _start = i + 1
    out = []
    for m in (messages or [])[_start:]:
        if isinstance(m, dict) and (m.get("content") or "").strip().lower() in (
                "/reset", "reset", "/help", "help"):
            continue
        out.append(m)
    return out


def _select_round_images(dir_images: list, uploaded_files: list):
    """从会话目录的图片里挑出「本轮上传」的那些，并算出本轮被限额跳过的张数。

    为什么需要它：会话上传目录（document_output/{uid}/workspaces/{session_id}/uploads/）
    跨轮累积、从不清空。若把目录里所有图片都送进请求，第 N 轮会带上前 N-1 轮
    的全部图片（叠加）—— 视觉 token 按张计费，模型也分不清哪张对应当前问题。
    文档文本仍走全目录（跨轮引用是文档场景的特性，有版本标注），只限图片。

    Args:
        dir_images: build_context_parts 返回的本会话目录图片列表
            （已按其 max_images / max_total_bytes 限额剔除超限的那批）
        uploaded_files: 前端上报的本轮上传文件名

    Returns:
        (本轮图片列表, 本轮被跳过的张数)。skipped 按本轮口径算：
        本轮上传的图片总数（按扩展名判定，含被限额剔除的）− 实际放行的。
        不能沿用 build_context_parts 的全局 skipped —— 那里面混着历史图，
        会把「历史图超限」错报成本轮超限。
    """
    from agent.file_parser import IMAGE_EXTENSIONS

    dir_images = dir_images or []
    this_round = {str(f).strip() for f in (uploaded_files or []) if f}
    if not this_round:
        # 未上报本轮文件（旧客户端 / 重新生成）：本轮没有新图，不发历史图。
        # 图片从不写入会话历史，重发只会叠加与浪费。
        return [], 0
    # 本轮上传且确实躺在目录里的图片（两侧空白都 strip 后再比，防止前后端
    # 有一侧带了空格导致漏匹配 —— 漏匹配的后果是图被当历史图静默丢弃）
    kept = [im for im in dir_images if (im.get("filename") or "").strip() in this_round]
    n_round_images = sum(
        1 for f in this_round if os.path.splitext(f)[1].lower() in IMAGE_EXTENSIONS
    )
    skipped = max(0, n_round_images - len(kept))
    return kept, skipped


def _focus_skill_names(message: str, verdict: dict | None, available: set) -> set:
    """按分诊结果与消息文本挑出本轮要全文注入的技能（最多 2 个）。

    其余技能只留一行索引，保住可发现性的同时省 token。选多了等于没选，
    所以宁可少给：全文只给最匹配的一两个，工具描述本身已能说明"怎么用"。
    """
    if not available:
        return set()
    text = str(message or "")
    focus = set()
    # 显式点名技能：最高优先级（"用 web-fetch 读这个页面"）
    for name in available:
        if name and len(name) >= 3 and name.lower() in text.lower():
            focus.add(name)
    kind = verdict.get("type") if verdict else None
    # 生成类 → document 技能（形态规则全文在这里）
    if kind == 2 and "document" in available:
        focus.add("document")
    # 实时信息 → web-fetch 技能
    if kind == 5 and "web-fetch" in available:
        focus.add("web-fetch")
    # 技能类 → 按技能描述关键词再匹配一次（算数/时间/农历/字数等）
    if kind == 4:
        _hints = {
            "calculator": ("算", "计算", "加", "减", "乘", "除", "平方"),
            "datetime": ("时间", "几点", "日期", "今天"),
            "lunar-converter": ("农历", "阴历", "生肖", "干支", "八字"),
            "chinese-counter": ("字数", "汉字", "几个字"),
        }
        for name, words in _hints.items():
            if name in available and any(w in text for w in words):
                focus.add(name)
                break
    return focus


def _build_skill_context(user_id: int, skill_registry, selected_names=None,
                         message: str = "", verdict: dict | None = None) -> str:
    """构建用户技能上下文，注入系统提示词

    Args:
        user_id: 用户 ID
        skill_registry: SkillRegistry 实例
        selected_names: 本轮用户显式勾选的技能名。这些技能稍后会以「全文置顶」方式
            单独注入，这里必须跳过，否则同一份说明进两次 —— 白烧 token，
            而且两处措辞不完全一致时会把模型拉向两个方向。
        message: 本轮用户消息，用于挑聚焦技能。
        verdict: 分诊结果，用于挑聚焦技能。

    Returns:
        str: 技能上下文字符串
    """
    if skill_registry is None:
        return ""

    # 加载用户技能（从文件系统扫描，补充数据库技能）
    try:
        skill_registry.load_user_skills_from_fs(user_id)
    except Exception as e:
        logger.debug(f"加载文件系统用户技能失败 (user={user_id}): {e}")

    # 加载全部数据库用户技能（含被禁用者）：禁用状态交给 disabled_names 在
    # 上下文与工具层统一过滤，避免"禁用后工具仍可调用"的遗漏。
    from server.database import get_user_skills
    try:
        skill_registry.load_user_skills(
            user_id, get_user_skills(user_id)
        )
    except Exception as e:
        logger.debug(f"加载数据库用户技能失败 (user={user_id}): {e}")

    # 按需全文注入：先拿到启用技能全集，按分诊挑 1–2 个聚焦，其余只留索引。
    # 用户显式勾选的技能由调用方单独全文置顶，这里 skip 掉避免重复。
    try:
        enabled = skill_registry.get_enabled_skills(user_id, _get_disabled_skills(user_id))
        focus = _focus_skill_names(message, verdict, set(enabled or {}))
        if focus:
            logger.info(f"[ROUTER] 聚焦技能全文: {sorted(focus)}")
    except Exception as e:
        logger.debug(f"计算聚焦技能失败（降级为全部索引）: {e}")
        focus = set()

    # 注意：build_context 的第二个参数是「被禁用」的技能集合，
    # 不是「启用」的集合。传错会导致上下文里的技能被整体反选。
    return skill_registry.build_context(
        user_id, _get_disabled_skills(user_id),
        skip_names=set(selected_names or []),
        focus_names=focus,
    )


def _is_admin_user(user_id) -> bool:
    """当前用户是否管理员。取不到就按非管理员处理（最小权限）。

    异常一律返回 False：诊断工具被误藏只是少个入口，
    误放则是把管理员能力交给普通用户，两者代价不对等。
    """
    try:
        from server.database import get_user_role
        return get_user_role(user_id) == "admin"
    except Exception:
        return False


def _filter_disabled_tools(tool_specs: list, user_id: int, skill_registry,
                           disable_web_search: bool = False) -> list:
    """从工具列表中剔除已禁用技能的脚本，以及（可选）联网搜索工具

    仅从提示词里拿掉技能说明是不够的 —— 工具在服务启动时被全量注册，
    模型依然可以直接调用被禁用技能的脚本。这里在下发工具列表前做一次过滤。
    disable_web_search=True 时，即使已配置 Tavily，也完全不把 web_search 工具
    交给模型（比仅靠 prompt 约束更强，对齐『关闭即彻底不可用』的开关语义）。
    """
    if not tool_specs:
        return tool_specs

    blocked = set()

    # 1) 用户级禁用技能对应的脚本
    if skill_registry is not None:
        disabled = _get_disabled_skills(user_id)
        if disabled:
            try:
                blocked |= skill_registry.get_script_names_of(disabled, user_id)
            except Exception as e:
                logger.debug(f"解析禁用技能脚本失败 (user={user_id}): {e}")

    # 2) 联网搜索关闭时剔除 web_search 工具
    if disable_web_search:
        blocked.add("web_search")

    # 3) 诊断工具只对管理员暴露
    # 运行时本来就有 _require_admin 兜底（非 admin 调用会被拒），但让普通用户在
    # 工具清单里看见 diag_* 有三个坏处：暴露内部入口、诱导无效尝试、白烧迭代次数
    # （试一次失败一次，连续失败还会触发循环防护提前收尾）。
    if not _is_admin_user(user_id):
        blocked |= {
            spec.get("function", {}).get("name", "")
            for spec in tool_specs
            if spec.get("function", {}).get("name", "").startswith("diag_")
        }

    if not blocked:
        return tool_specs

    # 4) 别的用户的技能工具一律不下发（名字带 u{别人的id}__ 前缀）
    for spec in tool_specs:
        _n = spec.get("function", {}).get("name", "")
        if _is_foreign_user_tool(_n, user_id):
            blocked.add(_n)

    filtered = [
        spec for spec in tool_specs
        if spec.get("function", {}).get("name") not in blocked
    ]

    # 5) 自己的用户工具：把注册表里的 u{uid}__fetch_prices 还原成 fetch_prices
    # 再交给模型。前缀只是隔离手段，不该让模型看见（否则它会照着前缀去猜别人的名字）。
    for spec in filtered:
        fn = spec.get("function", {})
        if fn.get("name"):
            fn["name"] = _strip_tool_prefix(fn["name"])
    if len(filtered) != len(tool_specs):
        logger.info(
            f"已屏蔽 {len(tool_specs) - len(filtered)} 个工具 "
            f"(user={user_id}, web_search_off={disable_web_search}, "
            f"skills={sorted(disabled) if skill_registry is not None else []})"
        )
    return filtered


def _resolve_llm_client(user_id: int, session_id: str = None):
    """按「请求指定 → 会话记录 → 用户默认 → 平台默认」解析出本次要用的模型与凭据。

    传入 session_id 是必需的：会话中途换过模型后，后续每轮必须继续用同一个，
    否则用户切到 A 模型，下一句又被平台默认的 B 模型接走了。
    """
    from server.database import resolve_model_config, get_user_by_id
    from agent.llm import LLMClient
    # 管理员可以用被隐藏的模型（他要在管理端自己验证能不能跑），
    # 普通用户不行 —— 管理员一旦把模型全部隐藏，普通用户就必须用不了。
    _u = get_user_by_id(user_id) or {}
    _is_admin = _u.get("user_type") == "admin"
    cfg = resolve_model_config(user_id, session_id=session_id,
                               include_hidden=_is_admin)
    if not cfg.get("api_key"):
        return None, cfg
    llm = LLMClient(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url", ""),
        model=cfg.get("model_name", ""),
        session_id=session_id or "",
    )
    return llm, cfg
