"""人手动打开的会话终端（右侧扩展区用）。Agent 侧仍走 terminal_* 工具。"""
import asyncio

from fastapi import APIRouter, HTTPException, Request, WebSocket

from server.routes.auth import get_current_user, decode_token
from server.database import get_session as db_get_session, get_user_by_public_id
from server.terminal_manager import (
    terminal_run_tool, terminal_write_tool, terminal_read_tool, terminal_close_tool,
    get_terminal,
)

router = APIRouter(prefix="/api/terminal", tags=["terminal"])


def _session(request: Request, session_id: str):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = db_get_session(session_id)
    if not s or s.get("user_id") != user["db_id"]:
        raise HTTPException(status_code=404, detail="会话不存在")
    return user


@router.post("/run")
def run_terminal(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    command = str((body or {}).get("command") or "")
    if not command.strip():
        raise HTTPException(status_code=400, detail="command 不能为空")
    r = terminal_run_tool(command, (body or {}).get("timeout") or 30,
                          _user_id=user["db_id"], _public_id=user["public_id"],
                          _session_id=sid, _tab=str((body or {}).get("tab") or "main"))
    if r.get("error"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@router.post("/input")
def input_terminal(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    r = terminal_write_tool(str((body or {}).get("data") or ""),
                            _user_id=user["db_id"], _public_id=user["public_id"],
                            _session_id=sid, _tab=str((body or {}).get("tab") or "main"))
    if r.get("error"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@router.get("/read")
def read_terminal(session_id: str, request: Request, timeout: float = 1, tab: str = "main"):
    user = _session(request, session_id)
    r = terminal_read_tool(timeout, _user_id=user["db_id"],
                           _public_id=user["public_id"], _session_id=session_id, _tab=tab)
    if r.get("error"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@router.post("/close")
def close_terminal(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    return terminal_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                               _session_id=sid, _tab=str((body or {}).get("tab") or "main"))


@router.websocket("/live")
async def terminal_live(websocket: WebSocket, session_id: str = "", tab: str = "main"):
    """xterm 实时终端：PTY 原始输出下行，键盘输入/尺寸上行。"""
    token = websocket.cookies.get("auth_token") or websocket.headers.get(
        "Authorization", "").replace("Bearer ", "")
    payload = decode_token(token) if token else None
    user = get_user_by_public_id(payload.get("uid")) if payload and payload.get("uid") else None
    s = db_get_session(session_id)
    if not user or not s or s.get("user_id") != user.get("id"):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        term = await asyncio.to_thread(get_terminal, user["id"], user["public_id"], session_id, tab)
        await websocket.send_json({"type": "ready"})
        term.write_raw("\n")
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
            await websocket.close(code=1011)
        except Exception:
            pass
        return

    async def pump():
        while True:
            data = await asyncio.to_thread(term.read_raw, 0.2)
            if data:
                await websocket.send_text(data)

    async def receive():
        while True:
            msg = await websocket.receive_json()
            typ = msg.get("type")
            if typ == "input":
                await asyncio.to_thread(term.write_raw, str(msg.get("data") or ""))
            elif typ == "resize":
                await asyncio.to_thread(term.resize, msg.get("cols") or 80, msg.get("rows") or 24)

    tasks = [asyncio.create_task(pump()), asyncio.create_task(receive())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except Exception:
        pass
    finally:
        for t in tasks:
            t.cancel()
