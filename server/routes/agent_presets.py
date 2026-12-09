"""Agent 预设：列表 / 设默认 / 会话覆盖。"""
from fastapi import APIRouter, HTTPException, Request

from server.agent_presets import get_preset, list_presets, normalize, resolve_preset
from server.database import (
    get_session_agent_preset, get_user_agent_preset, set_user_agent_preset,
)
from server.routes.auth import get_current_user

router = APIRouter(prefix="/api/agent-presets", tags=["agent-presets"])


@router.get("", response_model=dict)
def get_agent_presets(request: Request, session_id: str = ""):
    """预设定义 + 当前默认 + 当前会话覆盖。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    presets = list_presets()
    current = resolve_preset(user["db_id"], session_id or None)
    return {
        "presets": presets,
        "default": get_user_agent_preset(user["db_id"]),
        "current": current["id"],
        "session_preset": get_session_agent_preset(session_id) if session_id else "",
    }


@router.put("/default", response_model=dict)
def set_agent_preset_default(body: dict, request: Request):
    """设为新任务默认。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    pid = str((body or {}).get("preset") or "").strip()
    if not get_preset(pid):
        raise HTTPException(status_code=400, detail="未知预设")
    set_user_agent_preset(user["db_id"], normalize(pid))
    return {"success": True, "preset": normalize(pid)}
