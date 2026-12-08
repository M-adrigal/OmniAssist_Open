"""应用联网白名单管理（管理员）。"""
from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse

from server.routes.auth import get_current_user, decode_token
from server.database import get_user_by_public_id
from server.net.app_network import (
    get_allowlist, set_allowlist, normalize_domain, get_secret_scopes, set_secret_scopes,
    get_apps, set_apps,
)
from server.net.app_proxy import proxy_fetch, stream_fetch, ws_target
from server.net.egress_proxy import get_audit, get_quota_usage

router = APIRouter(prefix="/api/apps/net", tags=["app-network"])


def _admin(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    if user.get("user_type") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可配置应用联网")
    return user


@router.get("/allowlist", response_model=dict)
def list_allowlist(request: Request):
    _admin(request)
    return {"domains": get_allowlist()}


@router.post("/fetch", response_model=dict)
def app_net_fetch(body: dict, request: Request):
    """应用外部 API 代理：域名白名单 + {secret:名字} 个人密钥 + SSRF 防护。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        return proxy_fetch(user["db_id"], body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/allowlist", response_model=dict)
def update_allowlist(body: dict, request: Request):
    _admin(request)
    domains = (body or {}).get("domains")
    if not isinstance(domains, list):
        raise HTTPException(status_code=400, detail="domains 必须是数组")
    try:
        return {"domains": set_allowlist(domains)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/scopes", response_model=dict)
def list_secret_scopes(request: Request):
    _admin(request)
    return {"scopes": get_secret_scopes()}


@router.put("/scopes", response_model=dict)
def update_secret_scopes(body: dict, request: Request):
    _admin(request)
    scopes = (body or {}).get("scopes")
    if not isinstance(scopes, dict):
        raise HTTPException(status_code=400, detail="scopes 必须是对象")
    try:
        return {"scopes": set_secret_scopes(scopes)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/egress", response_model=dict)
def egress_stats(request: Request):
    _admin(request)
    return {"audit": get_audit(100), "quota": get_quota_usage()}


@router.post("/stream")
def app_net_stream(body: dict, request: Request):
    """应用外部 API 流式代理：原样返回上游字节流（不缓冲、不 base64）。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        status, ctype, upstream = stream_fetch(user["db_id"], body or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    def gen():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try: upstream.close()
            except Exception: pass
    return StreamingResponse(gen(), media_type=ctype or "application/octet-stream",
                             headers={"X-Upstream-Status": str(status),
                                      "Cache-Control": "no-store"})


@router.websocket("/ws")
async def app_net_ws(websocket: WebSocket, url: str = "", app: str = ""):
    """应用外部 WebSocket 代理：同源入口，服务端按白名单/密钥连接上游。"""
    token = websocket.cookies.get("auth_token") or websocket.headers.get(
        "Authorization", "").replace("Bearer ", "")
    payload = decode_token(token) if token else None
    user = get_user_by_public_id(payload.get("uid")) if payload and payload.get("uid") else None
    if not user:
        await websocket.close(code=1008)
        return
    try:
        target = ws_target(user["db_id"], url, app)
    except ValueError as e:
        await websocket.close(code=1008, reason=str(e)[:120])
        return
    await websocket.accept()
    import asyncio
    from websockets.asyncio.client import connect
    try:
        async with connect(target, open_timeout=10, close_timeout=5) as upstream:
            async def c2s():
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        return
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
            async def s2c():
                async for msg in upstream:
                    if isinstance(msg, bytes):
                        await websocket.send_bytes(msg)
                    else:
                        await websocket.send_text(msg)
            tasks = [asyncio.create_task(c2s()), asyncio.create_task(s2c())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except Exception:
        try: await websocket.close(code=1011)
        except Exception: pass


@router.get("/apps", response_model=dict)
def list_app_scopes(request: Request):
    _admin(request)
    return {"apps": get_apps()}


@router.put("/apps", response_model=dict)
def update_app_scopes(body: dict, request: Request):
    _admin(request)
    apps = (body or {}).get("apps")
    if not isinstance(apps, dict):
        raise HTTPException(status_code=400, detail="apps 必须是对象")
    try:
        return {"apps": set_apps(apps)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
