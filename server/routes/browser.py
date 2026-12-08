"""人手动打开的浏览器面板（右侧扩展区用）。"""
import asyncio
import base64
import os

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

from server.routes.auth import get_current_user, decode_token
from server.database import get_session as db_get_session, get_user_by_public_id
from server.browser_manager import (
    browser_open_tool, browser_read_tool, browser_screenshot_tool, browser_close_tool,
)

router = APIRouter(prefix="/api/browser", tags=["browser"])


def _session(request: Request, session_id: str):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    s = db_get_session(session_id)
    if not s or s.get("user_id") != user["db_id"]:
        raise HTTPException(status_code=404, detail="会话不存在")
    return user


@router.post("/open")
def open_browser(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    url = str((body or {}).get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url 不能为空")
    r = browser_open_tool(url, _user_id=user["db_id"], _public_id=user["public_id"],
                          _session_id=sid)
    if r.get("error"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@router.post("/screenshot")
def screenshot_browser(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    r = browser_screenshot_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                                _session_id=sid)
    if r.get("error"):
        raise HTTPException(status_code=400, detail=r["error"])
    return r


@router.post("/close")
def close_browser(body: dict, request: Request):
    sid = str((body or {}).get("session_id") or "")
    user = _session(request, sid)
    return browser_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                              _session_id=sid)


@router.websocket("/live")
async def browser_live(websocket: WebSocket, session_id: str = ""):
    """实时可交互浏览器：JPEG 画面下行，鼠标/键盘/滚轮上行。"""
    token = websocket.cookies.get("auth_token") or websocket.headers.get(
        "Authorization", "").replace("Bearer ", "")
    payload = decode_token(token) if token else None
    user = get_user_by_public_id(payload.get("uid")) if payload and payload.get("uid") else None
    s = db_get_session(session_id)
    if not user or not s or s.get("user_id") != user.get("id"):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    live = None
    try:
        from server.browser_manager import _page, _workspace
        from server.browser_live import LiveBrowser
        page = await asyncio.to_thread(_page, user["id"], user["public_id"], session_id)
        ws_root = await asyncio.to_thread(_workspace, user["public_id"], session_id)
        import os as _os
        download_dir = _os.path.join(ws_root, "downloads")
        live = await asyncio.to_thread(LiveBrowser, page, download_dir)
        await websocket.send_json({"type": "ready", "width": 1440, "height": 900})
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": f"实时浏览器启动失败: {e}"})
            await websocket.close(code=1011)
        except Exception:
            pass
        return

    send_lock = asyncio.Lock()

    async def pump():
        while True:
            event = await asyncio.to_thread(live.next_event, 0)
            if event:
                async with send_lock:
                    await websocket.send_json(event)
            data = await asyncio.to_thread(live.next_frame, 0.5)
            if data:
                async with send_lock:
                    await websocket.send_bytes(base64.b64decode(data))

    async def receive():
        while True:
            msg = await websocket.receive_json()
            try:
                if msg.get("type") == "upload":
                    from server.browser_manager import _PROJECT_ROOT
                    rel = str(msg.get("path") or "")
                    full = os.path.realpath(os.path.join(_PROJECT_ROOT, rel))
                    root = os.path.realpath(os.path.join(
                        _PROJECT_ROOT, "document_output", user["public_id"]))
                    if not full.startswith(root + os.sep) or not os.path.isfile(full):
                        raise ValueError("只能上传当前用户目录下的文件")
                    msg = {"type": "upload", "path": full}
                await asyncio.to_thread(live.handle, msg)
            except Exception as e:
                async with send_lock:
                    await websocket.send_json({"type": "error", "message": str(e)})

    tasks = [asyncio.create_task(pump()), asyncio.create_task(receive())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        try:
            await asyncio.to_thread(live.close)
        except Exception:
            pass
        for t in tasks:
            t.cancel()
