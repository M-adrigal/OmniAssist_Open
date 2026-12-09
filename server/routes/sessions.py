import os
import shutil
import uuid
import time
from fastapi import APIRouter, HTTPException, Request, Query, Response
from server.models import SessionCreate, SessionRename
from server.routes.auth import get_current_user
from server.agent_presets import get_preset, resolve_preset
from server.database import (
    create_session as db_create_session,
    get_session as db_get_session,
    list_sessions as db_list_sessions,
    rename_session as db_rename_session,
    delete_session as db_delete_session,
    search_sessions as db_search_sessions,
    set_session_pinned as db_set_session_pinned,
    set_session_archived as db_set_session_archived,
    set_session_order as db_set_session_order,
    set_session_agent_preset,
    count_workspace_sessions as db_count_workspace_sessions,
    delete_workspace as db_delete_workspace,
)
from server.stores.trust import trust_store

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

# 安全限制
MAX_TITLE_LENGTH = 200  # 会话标题最大字符数


def _load_owned_session(session_id: str, user: dict) -> dict:
    """取会话并校验归属。

    会话 ID 是 UUID，但「猜不到」不等于「有权限」——
    任何登录用户拿到别人的 ID 都不该能读写。统一返回 404（而非 403），
    避免把「这个 ID 存在」这个事实泄漏出去。
    """
    s = db_get_session(session_id)
    if not s or s.get("user_id") != user["db_id"]:
        raise HTTPException(status_code=404, detail="会话不存在")
    return s


@router.get("", response_model=list[dict])
def list_sessions(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return db_list_sessions(user["db_id"])


@router.get("/search", response_model=list[dict])
def search_sessions(request: Request, q: str = Query(..., min_length=1)):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return db_search_sessions(user["db_id"], q.strip())


@router.post("", response_model=dict)
def create_session(body: SessionCreate = None, request: Request = None):
    user = get_current_user(request) if request else None
    user_id = user["db_id"] if user else 1
    sid = str(uuid.uuid4())
    title = (body.title if body and body.title else None) or "新对话"
    # 标题长度限制
    if len(title) > MAX_TITLE_LENGTH:
        raise HTTPException(status_code=400, detail=f"标题过长，最大允许 {MAX_TITLE_LENGTH} 字符")
    try:
        s = db_create_session(sid, user_id, title,
                              workspace_id=(body.workspace_id if body else None))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 工作区与 session 解耦：首会话用同名真实目录；共享工作区用符号链接别名。
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from agent.session_files import link_session_workspace
        link_session_workspace(project_root, str(user["public_id"]), sid,
                               s.get("workspace_id") or sid, title)
    except Exception:
        pass
    return {"id": s["id"], "title": s["title"], "created_at": s["created_at"],
            "workspace_id": s.get("workspace_id") or sid}


@router.get("/{session_id}/context-usage", response_model=dict)
def get_context_usage(session_id: str, request: Request):
    """会话上下文用量（底部状态栏数据源）。

    优先返回最近一次真实请求的构成快照；服务刚重启或会话还没发过消息时，
    用库里原文估算并标 real=false，界面据此显示「估算」而不是冒充精确值。
    """
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = _load_owned_session(session_id, user)

    from server.context_usage import get_context_usage as _get
    from server.database import resolve_model_config
    from agent.agent import SimpleAgent

    cfg = resolve_model_config(user["db_id"], session_id=session_id)
    limit = SimpleAgent._parse_context_limit(cfg.get("context_limit", ""))
    data = _get(session_id, s.get("messages", []), limit, cfg.get("model_name", ""))

    used = data["system_tokens"] + data["tools_tokens"] + data["messages_tokens"]
    # 没有上下文上限时不编造百分比；前端显示「未设置上下文上限」
    percent = round(used / limit * 100, 1) if limit > 0 else None
    threshold = int(limit * 0.7) if limit else 0
    return {
        "session_id": session_id,
        "model": data.get("model", ""),
        "display_name": cfg.get("display_name", ""),
        "context_limit": limit,
        "system_tokens": data["system_tokens"],
        "tools_tokens": data["tools_tokens"],
        "messages_tokens": data["messages_tokens"],
        "used_tokens": used,
        "percent": percent,
        "compress_threshold": threshold,
        "near_limit": bool(limit and used >= threshold),
        "real": bool(data.get("real")),
        "archived_count": len(s.get("archived_messages") or []) // 2,
    }


@router.get("/{session_id}/archived", response_model=dict)
def get_archived_messages(session_id: str, request: Request):
    """读取压缩前的完整原文（只读，不会改变当前会话）。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = _load_owned_session(session_id, user)
    archived = s.get("archived_messages") or []
    return {
        "session_id": session_id,
        "has_archived": bool(archived),
        "message_count": len(archived) // 2,
        "messages": archived,
    }


@router.post("/{session_id}/restore", response_model=dict)
def restore_archived_messages(session_id: str, request: Request):
    """把归档原文恢复成当前会话消息。归档列保留，可反复恢复。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)
    from server.database import restore_session_messages
    from server.context_usage import clear_context_usage
    if not restore_session_messages(session_id, user["db_id"]):
        raise HTTPException(status_code=404, detail="该会话没有归档原文")
    clear_context_usage(session_id)
    return {"ok": True, "session_id": session_id}


@router.get("/{session_id}", response_model=dict)
def get_session(session_id: str, response: Response, request: Request = None):
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = _load_owned_session(session_id, user)
    messages = s.get("messages", [])
    import logging
    log = logging.getLogger("chat")
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            log.info(f"[LOAD] session={session_id} msg[{i}] role={m['role']} has_thought={bool(m.get('thought'))} has_tools={bool(m.get('tools'))} thought_len={len(m.get('thought',''))} content_len={len(m.get('content',''))}")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return {
        "id": s["id"],
        "title": s.get("title", "new conversation"),
        "created_at": s.get("created_at", 0),
        "model_entry_id": s.get("model_entry_id"),
        "messages": messages,
    }


@router.put("/{session_id}/model", response_model=dict)
def switch_session_model(session_id: str, body: dict, request: Request):
    """切换本会话使用的模型。

    只写「会话 → 模型条目」的指向，不改用户默认模型：
    用户在这个会话里试一下 A，不该影响他所有新对话。
    entry_id 传 null 表示回落到用户默认 / 平台默认。
    """
    from server.stores import model as ms
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)

    entry_id = body.get("entry_id")
    if entry_id is not None:
        try:
            entry_id = int(entry_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="entry_id 不合法")
        entry = ms.get_entry(entry_id, owner_user_id=user["db_id"])
        if not entry:
            raise HTTPException(status_code=404, detail="模型不存在或无权使用")
        if not entry.get("enabled"):
            raise HTTPException(status_code=400, detail="该模型已停用")

    if not ms.set_session_entry(session_id, entry_id):
        raise HTTPException(status_code=404, detail="会话不存在")

    from server.database import resolve_model_config
    cfg = resolve_model_config(user["db_id"], session_id=session_id)
    return {
        "success": True,
        "model_entry_id": entry_id,
        "resolved": {
            "entry_id": cfg.get("entry_id"),
            "display_name": cfg.get("display_name") or cfg.get("model_id") or "",
            "model_id": cfg.get("model_id", ""),
            "provider_name": cfg.get("provider_name", ""),
            "owner": cfg.get("entry_owner", ""),
        },
    }


@router.put("/{session_id}/pin", response_model=dict)
def pin_session(session_id: str, body: dict, request: Request):
    """置顶/取消置顶。只改列表顺序，不动 updated_at。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)
    pinned = (body or {}).get("pinned")
    if not isinstance(pinned, bool):
        raise HTTPException(status_code=400, detail="pinned 必须是布尔值")
    if not db_set_session_pinned(session_id, user["db_id"], pinned):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"id": session_id, "pinned": pinned}


@router.put("/{session_id}/preset", response_model=dict)
def set_session_preset(session_id: str, body: dict, request: Request):
    """设置当前会话的 Agent 预设；传空字符串表示跟随用户默认。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)
    pid = str((body or {}).get("preset") or "").strip()
    if pid and not get_preset(pid):
        raise HTTPException(status_code=400, detail="未知预设")
    set_session_agent_preset(session_id, pid)
    effective = resolve_preset(user["db_id"], session_id)
    return {"id": session_id, "preset": pid, "effective": effective["id"]}


@router.put("/order", response_model=dict)
def order_sessions(body: dict, request: Request):
    """手动排序：按传入的会话 id 顺序写 sort_order。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    ids = (body or {}).get("ids")
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="ids 必须是数组")
    if len(ids) > 1000:
        raise HTTPException(status_code=400, detail="一次最多 1000 个会话")
    if not db_set_session_order(user["db_id"], ids):
        raise HTTPException(status_code=500, detail="排序保存失败")
    return {"success": True, "count": len(ids)}


@router.put("/{session_id}/archive", response_model=dict)
def archive_session(session_id: str, body: dict, request: Request):
    """归档/取消归档；只影响侧栏筛选，不删消息。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)
    archived = (body or {}).get("archived")
    if not isinstance(archived, bool):
        raise HTTPException(status_code=400, detail="archived 必须是布尔值")
    if not db_set_session_archived(session_id, user["db_id"], archived):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"id": session_id, "archived": archived}


@router.put("/{session_id}", response_model=dict)
def rename_session(session_id: str, body: SessionRename, request: Request = None):
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _load_owned_session(session_id, user)
    if len(body.title) > MAX_TITLE_LENGTH:
        raise HTTPException(status_code=400, detail=f"标题过长，最大允许 {MAX_TITLE_LENGTH} 字符")
    s = db_rename_session(session_id, body.title)
    if not s:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"id": s["id"], "title": s["title"]}


@router.delete("/{session_id}", response_model=dict)
def delete_session(session_id: str, request: Request = None):
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = _load_owned_session(session_id, user)
    wid = s.get("workspace_id") or session_id
    wkind = s.get("workspace_kind") or "single"
    if not db_delete_session(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")

    # 解耦后删除 session **不删工作区**：共享工作区可能还有别的会话。
    # 只清本会话的 v1 抽屉、历史上传和共享别名链接；独立工作区目录保留到
    # 工作区显式删除或清理任务处理。
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from agent.session_files import session_dir, workspace_dir
        drawer = session_dir(project_root, str(user["public_id"]), session_id)
        alias = workspace_dir(project_root, str(user["public_id"]), session_id)
        legacy_uploads = os.path.join(
            project_root, "document_output", str(user["public_id"]), "uploads", session_id)
        user_root = os.path.realpath(os.path.join(project_root, "document_output", str(user["public_id"])))
        for target in (drawer, legacy_uploads):
            if os.path.islink(target):
                os.unlink(target)
                continue
            real_dir = os.path.realpath(target)
            if real_dir.startswith(user_root + os.sep) and os.path.isdir(real_dir):
                shutil.rmtree(real_dir)
        # 共享别名只摘链接；项目工作区目录保留。
        if os.path.islink(alias):
            os.unlink(alias)
        # 单会话的隐藏工作区没有 UI 入口，最后一个会话删除时一并清理，
        # 否则 workspaces 表与目录会永久残留。项目工作区不在这里删。
        if wkind == "single" and db_count_workspace_sessions(wid, user["db_id"]) == 0:
            db_delete_workspace(wid, user["db_id"], force=False)
            canonical = workspace_dir(project_root, str(user["public_id"]), wid)
            if os.path.islink(canonical):
                os.unlink(canonical)
            else:
                real_dir = os.path.realpath(canonical)
                if real_dir.startswith(user_root + os.sep) and os.path.isdir(real_dir):
                    shutil.rmtree(real_dir)
    except Exception as e:
        # 清理失败不阻断会话删除（会话已删成功），但要留痕便于排查
        import logging
        logging.getLogger(__name__).warning(f"[SESSION] 删除会话文件抽屉失败 session={session_id}: {e}")

    # 关掉该会话的浏览器 page / 终端 PTY，避免 Chrome 和容器进程随删除会话泄漏。
    try:
        from server.browser_manager import browser_close_tool
        browser_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                           _session_id=session_id)
    except Exception:
        pass
    try:
        from server.terminal_manager import terminal_close_tool
        terminal_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                            _session_id=session_id, _tab="")
    except Exception:
        pass

    # 清理会话的信任模式状态
    try:
        trust_store.clear(session_id)
    except Exception:
        pass
    # 清理任务注册表中对应的运行中任务
    try:
        from server.routes.chat import remove_running_task
        remove_running_task(session_id)
    except Exception:
        pass
    return {"success": True, "message": "会话已删除"}


@router.get("/task-status/all")
def get_task_status(request: Request):
    """获取当前用户所有运行中/最近完成的任务状态"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        from server.routes.chat import get_all_task_statuses
        # task.user_id 存的是整数 db_id，必须传 user["db_id"] 而非 public_id
        return get_all_task_statuses(user["db_id"])
    except Exception:
        return {}