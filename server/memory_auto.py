"""长期记忆的自动提取（P1 最小闭环）。

边界：
- 只在回答完成后异步跑，绝不阻塞聊天；
- 只从**用户明确说过的内容**提炼，助手自己的推测不直接入库；
- focus / recent 的高置信度新增可自动生效，work / personal 一律进待确认；
- 不做 UPDATE/SUPERSEDE/冲突处理（P2 再做），本模块只处理 ADD；
- 每条都带来源会话、消息序号、原话证据，用户可在记忆面板审阅。

所有入口都允许注入 llm/messages/conn，便于单测；生产路径才去查库、解析模型。
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime

from agent.logger import get_logger

logger = get_logger("memory_auto")

MAX_NEW_MESSAGES = 8
MAX_AUTO_OPS = 5
MIN_AUTO_CONFIDENCE = 0.65
THROTTLE_SECONDS = 30
DEBOUNCE_SECONDS = float(os.environ.get("MEMORY_AUTO_DEBOUNCE", "3") or 3)

_SECRET_RE = re.compile(
    r"(api[_ -]?key|apikey|password|passwd|secret|token|authorization|bearer|"
    r"oc_sk_|sk-[A-Za-z0-9]|-----BEGIN)",
    re.IGNORECASE,
)

_timers = {}
_timer_lock = threading.Lock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_messages(session_id: str):
    from server.database import get_session
    s = get_session(session_id) or {}
    return s.get("messages") or []


def _message_text(m) -> str:
    if not isinstance(m, dict):
        return ""
    c = m.get("content")
    return c if isinstance(c, str) else ""


def build_auto_extract_prompt(conversation: str, current: dict) -> str:
    """结构化 ADD 提取。只允许用户明确表达的内容。"""
    from server.stores import memory as ms
    known = []
    for key, title in ms.SECTION_ORDER:
        items = (current.get("items") or {}).get(key) or []
        if items:
            known.append(f"{title}：" + "；".join(str(e.get("content") or "") for e in items))
    sections = "、".join(f"{s['key']}（{s['title']}）" for s in ms.SECTION_REGISTRY)
    return (
        "你是长期记忆提取器。阅读最近对话，只找出**用户明确说过、以后还会反复用到**的"
        "稳定事实、偏好、长期关注或近期动态。\n"
        "不要记录助手自己的推测、建议、工具输出、一次性请求、命令或密码/API Key。\n"
        "只输出 JSON，不要 markdown，不要解释。格式：\n"
        '{"operations":[{"op":"ADD","section":"focus","subject":"project.memory",'
        '"content":"正在推进个人 Agent 长期记忆系统","confidence":0.9,'
        '"evidence":"用户原话"}]}\n'
        f"section 只能是：{sections}。最多 {MAX_AUTO_OPS} 条；没有就输出 "
        '{"operations":[]}。\n'
        "op 只能是 ADD / UPDATE / SUPERSEDE / DELETE。ADD 表示新增；UPDATE/SUPERSEDE "
        "表示用户明确改了同一 subject 的事实（subject 必须与旧条目一致）；DELETE 表示"
        "用户明确要求不再记住，能带 subject 就带。\n"
        "evidence 必须是用户消息里的原话（可截断），没有原话就不要输出这条。\n"
        "工作背景/个人背景宁缺毋滥；当前关注/近期动态可以记正在做的事。\n\n"
        "已有记忆（不要重复提出）：\n"
        f"{chr(10).join(known) if known else '（暂无）'}\n\n"
        f"最近对话：\n{conversation[:6000]}"
    )


def parse_auto_operations(raw: str) -> tuple[list, int]:
    """模型输出 -> 合法 ADD 操作列表。无法解析/不可信的一律丢弃。"""
    if not raw or not str(raw).strip():
        return [], 0
    text = str(raw).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return [], 1
        try:
            data = json.loads(text[start:end + 1])
        except Exception:
            return [], 1
    ops = data.get("operations") if isinstance(data, dict) else None
    if not isinstance(ops, list):
        return [], 1
    out, dropped = [], 0
    seen_content = set()
    for op in ops:
        if len(out) >= MAX_AUTO_OPS:
            dropped += 1
            continue
        op_type = str((op or {}).get("op") or "ADD").upper() if isinstance(op, dict) else ""
        if op_type not in ("ADD", "UPDATE", "SUPERSEDE", "DELETE"):
            dropped += 1
            continue
        from server.stores import memory as _ms
        section = str(op.get("section") or "").strip()
        section = _ms._TITLE_TO_KEY.get(section, section)
        if section not in _ms.SECTION_KEYS:
            dropped += 1
            continue
        content = str(op.get("content") or "").strip()
        evidence = str(op.get("evidence") or "").strip()
        subject = str(op.get("subject") or "").strip()
        if op_type == "DELETE" and not content and not subject:
            dropped += 1
            continue
        if op_type != "DELETE" and not content:
            dropped += 1
            continue
        if not evidence or _SECRET_RE.search(content + " " + evidence):
            dropped += 1
            continue
        # ADD 的 content 去重；非 ADD 允许改同一 subject 的值
        norm = re.sub(r"[\s，。、；：！？,.;:!?\-—*•]+", "", content.lower())
        if op_type == "ADD" and norm in seen_content:
            dropped += 1
            continue
        seen_content.add(norm)
        try:
            confidence = float(op.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        try:
            importance = float(op.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        out.append({
            "op": op_type,
            "section": section,
            "content": content[:500],
            "evidence": evidence[:500],
            "confidence": max(0.0, min(1.0, confidence)),
            "importance": max(0.0, min(1.0, importance)),
            "subject": subject[:120],
            "target": op.get("target_id"),
        })
    return out, dropped


def _dedupe_key(text: str) -> str:
    from server.stores import memory as ms
    return ms._dedupe_key(text)


def _candidate_exists(user_id: int, section: str, content: str, conn) -> bool:
    from server.stores import memory as ms
    current = ms.get_memory(user_id, conn=conn)
    for e in ((current.get("items") or {}).get(section) or []):
        if _dedupe_key(e.get("content") or "") == _dedupe_key(content):
            return True
    for e in current.get("candidates") or []:
        if e.get("section_key") == section and _dedupe_key(e.get("content") or "") == _dedupe_key(content):
            return True
    return False


def _pending_for_target(user_id: int, target_id: int, conn) -> bool:
    from server.stores import memory as ms
    mem = ms.get_memory(user_id, conn=conn)
    return any(int(e.get("target_entry_id") or 0) == int(target_id)
               for e in (mem.get("candidates") or []))


def apply_operations(user_id: int, session_id: str, ops: list, *, message_index: int,
                     message_hash: str, conn=None) -> dict:
    """P2：ADD/UPDATE/SUPERSEDE/DELETE，含冲突与人工优先。

    自动可安全覆盖的只有「自动产生、subject 相同、置信度足够」的条目；
    用户手写条目一律进入冲突待确认，绝不静默替换。
    """
    from server.stores import memory as ms
    # 入口就把连接落定：下游有些内部函数（_items_of 之类）直接拿 conn.execute，
    # 传 None 会在 active 分支炸掉整次提取（见 memory.py::_items_of 的注释）。
    conn = conn or ms._conn()
    applied, pending, skipped, conflicts = 0, 0, 0, 0
    for op in ops:
        section = op.get("section") or ""
        content = (op.get("content") or "").strip()
        op_type = (op.get("op") or "ADD").upper()
        subject = (op.get("subject") or "").strip()
        confidence = float(op.get("confidence") or 0.5)
        if section not in ms.SECTION_KEYS:
            skipped += 1
            continue

        target = ms.find_active_entry(user_id, section, subject,
                                      content if op_type == "DELETE" else "", conn=conn)

        if op_type == "DELETE":
            if not target or _pending_for_target(user_id, target["id"], conn):
                skipped += 1
                continue
            try:
                ms.add_auto_entry(
                    user_id, section, content or target.get("content") or "",
                    status="pending", confidence=confidence,
                    importance=float(op.get("importance") or 0.5),
                    subject_key=subject or target.get("subject_key") or "",
                    source_session_id=session_id, source_message_index=message_index,
                    source_message_hash=message_hash, evidence=op.get("evidence") or "",
                    candidate_op="delete", target_entry_id=target["id"], conn=conn,
                )
                pending += 1
            except Exception as e:
                logger.warning(f"自动记忆删除候选失败 user={user_id}: {e}")
                skipped += 1
            continue

        if op_type in ("UPDATE", "SUPERSEDE"):
            if not target:
                skipped += 1
                continue
            if _dedupe_key(target.get("content") or "") == _dedupe_key(content):
                skipped += 1
                continue
            manual = (target.get("source") or "manual") != "auto"
            if manual or confidence < 0.8 or _pending_for_target(user_id, target["id"], conn):
                try:
                    ms.add_auto_entry(
                        user_id, section, content, status="conflict",
                        confidence=confidence, importance=float(op.get("importance") or 0.5),
                        subject_key=subject or target.get("subject_key") or "",
                        source_session_id=session_id, source_message_index=message_index,
                        source_message_hash=message_hash, evidence=op.get("evidence") or "",
                        candidate_op="supersede", target_entry_id=target["id"], conn=conn,
                    )
                    pending += 1
                    conflicts += 1
                except Exception as e:
                    logger.warning(f"自动记忆冲突候选失败 user={user_id}: {e}")
                    skipped += 1
                continue
            try:
                new_id = ms.supersede_entry(
                    user_id, target["id"], content, section_key=section,
                    confidence=confidence, importance=float(op.get("importance") or 0.5),
                    subject_key=subject or target.get("subject_key") or "",
                    source_session_id=session_id, source_message_index=message_index,
                    source_message_hash=message_hash, evidence=op.get("evidence") or "",
                    candidate_op="supersede", conn=conn,
                )
                if new_id:
                    applied += 1
                else:
                    skipped += 1
            except Exception as e:
                logger.warning(f"自动记忆覆盖失败 user={user_id}: {e}")
                skipped += 1
            continue

        # ADD
        if _candidate_exists(user_id, section, content, conn):
            skipped += 1
            continue
        if target:
            # same subject 不同值：不假装是新事实，进入冲突待确认
            if not _pending_for_target(user_id, target["id"], conn):
                try:
                    ms.add_auto_entry(
                        user_id, section, content, status="conflict",
                        confidence=confidence, importance=float(op.get("importance") or 0.5),
                        subject_key=subject or target.get("subject_key") or "",
                        source_session_id=session_id, source_message_index=message_index,
                        source_message_hash=message_hash, evidence=op.get("evidence") or "",
                        candidate_op="supersede", target_entry_id=target["id"], conn=conn,
                    )
                    pending += 1
                    conflicts += 1
                except Exception as e:
                    logger.warning(f"自动记忆冲突候选失败 user={user_id}: {e}")
                    skipped += 1
            else:
                skipped += 1
            continue

        auto_status = (
            "active"
            if section in ("focus", "recent") and confidence >= MIN_AUTO_CONFIDENCE
            else "pending"
        )
        if auto_status == "active":
            active = ms._items_of(user_id, conn, ("active",))
            spec = ms._SECTION_BY_KEY.get(section) or {}
            n = len(active.get(section) or [])
            total = sum(len(str(e.get("content") or "")) for es in active.values() for e in es)
            if (spec.get("max_items") and n >= spec["max_items"]) or total + len(content) > ms.MAX_TOTAL_CHARS:
                auto_status = "pending"
        try:
            ms.add_auto_entry(
                user_id, section, content,
                status=auto_status, confidence=confidence,
                importance=float(op.get("importance") or 0.5),
                subject_key=subject,
                source_session_id=session_id, source_message_index=message_index,
                source_message_hash=message_hash, evidence=op.get("evidence") or "",
                conn=conn,
            )
            if auto_status == "active":
                applied += 1
            else:
                pending += 1
        except Exception as e:
            logger.warning(f"自动记忆写入失败 user={user_id} section={section}: {e}")
            skipped += 1
    return {"applied": applied, "pending": pending, "skipped": skipped,
            "conflicts": conflicts}


def run_extraction(user_id: int, session_id: str, *, llm=None, messages=None,
                   conn=None, force: bool = False) -> dict:
    """执行一次提取。返回统计；失败不抛给聊天主流程。"""
    from server.stores import memory as ms
    if not ms.is_auto_enabled(user_id, conn=conn):
        return {"skipped": "auto_disabled", "applied": 0, "pending": 0}
    if messages is None:
        messages = _load_messages(session_id)
    messages = [m for m in (messages or []) if isinstance(m, dict)]
    if not messages:
        return {"skipped": "no_messages", "applied": 0, "pending": 0}

    state = ms.get_extract_state(user_id, session_id, conn=conn)
    start = int(state.get("last_message_index") or 0)
    if start > len(messages):
        start = 0
    if not force and start >= len(messages):
        return {"skipped": "no_new_messages", "applied": 0, "pending": 0}
    if not force and state.get("last_run_at"):
        try:
            last = datetime.strptime(state["last_run_at"], "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - last).total_seconds() < THROTTLE_SECONDS:
                return {"skipped": "throttled", "applied": 0, "pending": 0}
        except Exception:
            pass

    new = messages[start:][-MAX_NEW_MESSAGES:]
    conv = ms.render_conversation(new, max_messages=MAX_NEW_MESSAGES, max_chars=6000)
    user_texts = [_message_text(m) for m in new if m.get("role") == "user"]
    if not any(len(str(t or "").strip()) >= 4 for t in user_texts):
        ms.update_extract_state(user_id, session_id, len(messages),
                                hashlib.sha256(conv.encode("utf-8")).hexdigest()[:16],
                                "skipped", detail="这批消息里没有可提炼的内容", conn=conn)
        return {"skipped": "no_user_content", "applied": 0, "pending": 0}

    if llm is None:
        try:
            from server.routes.chat import _resolve_llm_client
            llm, cfg = _resolve_llm_client(user_id, session_id)
        except Exception as e:
            logger.warning(f"自动记忆解析模型失败 user={user_id}: {e}")
            return {"skipped": "no_model", "applied": 0, "pending": 0}
        if llm is None:
            return {"skipped": "no_model", "applied": 0, "pending": 0}
        try:
            from server.stores.usage import make_sink
            import uuid as _uuid
            llm.usage_sink = make_sink(
                user_id=user_id, session_id=session_id, run_id=_uuid.uuid4().hex[:12],
                provider_name=(cfg or {}).get("provider_name", ""),
                entry_owner=(cfg or {}).get("entry_owner", ""),
            )
        except Exception:
            pass

    current = ms.get_memory(user_id, conn=conn)
    prompt = build_auto_extract_prompt(conv, current)
    try:
        resp = llm.chat([{"role": "user", "content": prompt}],
                        tools=None, source="memory_auto")
        raw = (resp or {}).get("content") or ""
    except Exception as e:
        logger.warning(f"自动记忆模型调用失败 user={user_id} session={session_id}: {e}")
        ms.update_extract_state(user_id, session_id, start,
                                state.get("last_message_hash") or "", "failed",
                                detail=f"模型调用失败：{str(e)[:80]}", conn=conn)
        return {"skipped": "model_error", "applied": 0, "pending": 0}

    ops, dropped = parse_auto_operations(raw)
    conv_hash = hashlib.sha256(conv.encode("utf-8")).hexdigest()[:16]
    result = apply_operations(
        user_id, session_id, ops,
        message_index=len(messages),
        message_hash=conv_hash,
        conn=conn,
    )
    result.update({"ops": len(ops), "dropped": dropped, "raw": raw[:2000]})
    _detail = (f"提炼出 {len(ops)} 条，新增 {result.get('applied', 0)}、"
               f"待确认 {result.get('pending', 0)}") if ops else "这次没有值得记住的新内容"
    ms.update_extract_state(user_id, session_id, len(messages),
                            conv_hash, "ok", detail=_detail, conn=conn)
    return result


def _timer_run(user_id: int, session_id: str):
    try:
        run_extraction(user_id, session_id)
    except Exception as e:
        # 必须带堆栈：这里只在后台线程里失败，日志里只剩一句「'NoneType' ... has no
        # attribute 'execute'」时根本看不出是哪一步（2026-12-03 排查时踩过）。
        logger.warning(f"自动记忆后台任务失败 user={user_id} session={session_id}: {e}",
                       exc_info=True)


def schedule_extraction(user_id: int, session_id: str, delay: float = None):
    """回答完成后异步调度；会话有连续请求时合并，不阻塞 SSE。"""
    from server.stores import memory as ms
    try:
        if not ms.is_auto_enabled(user_id):
            return
    except Exception:
        return
    key = (int(user_id), str(session_id))
    with _timer_lock:
        old = _timers.pop(key, None)
        if old:
            try: old.cancel()
            except Exception: pass
        t = threading.Timer(max(0.1, float(DEBOUNCE_SECONDS if delay is None else delay)),
                            lambda: _timer_run(*key))
        t.daemon = True
        _timers[key] = t
        t.start()
