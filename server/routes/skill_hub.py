"""技能广场（SkillHub）接口：检索 / 分类 / 详情 / 图标 / 安装。

路径统一在 `/api/skills/hub/*` 下，**必须注册在 skills_router 之前**：
skills_router 有参数化路径 `GET /api/skills/{skill_id}`（int），
`/hub/search` 这类字面路径会被它先吃掉并报 422。

安装入口与 `/api/skills/upload` 共用 `server/skill_install.py`：
三态（installed / needs_confirm / P0 拦截）和风险清单完全一致。
"""

from fastapi import APIRouter, HTTPException, Query, Request, Response

from server.routes.auth import get_current_user
from server import skill_hub
from server.skill_install import InstallError
from agent.logger import get_logger

logger = get_logger("skill_hub_route")

router = APIRouter(prefix="/api/skills/hub", tags=["skill_hub"])


def _hub_error(e: Exception) -> HTTPException:
    code = getattr(e, "code", "hub_unavailable")
    status = 400
    if code == "not_found":
        status = 404
    elif code in ("hub_network", "hub_timeout", "hub_http", "hub_unavailable"):
        status = 502
    return HTTPException(status_code=status, detail={"code": code, "message": str(e)})


@router.get("/search")
def hub_search(request: Request, q: str = "", category: str = "",
               sort: str = "score", page: int = 1, page_size: int = 20,
               force: bool = False):
    user = get_current_user(request)
    try:
        return skill_hub.search(q, category, sort, page, page_size,
                                user_id=user["db_id"], force=force)
    except skill_hub.HubError as e:
        raise _hub_error(e)
    except Exception as e:
        logger.warning(f"SkillHub 搜索失败: {e}")
        raise _hub_error(e)


@router.get("/categories")
def hub_categories(request: Request):
    get_current_user(request)
    try:
        return {"items": skill_hub.categories()}
    except skill_hub.HubError as e:
        raise _hub_error(e)


@router.get("/detail")
def hub_detail(request: Request, slug: str = Query(...), namespace: str = "",
               force: bool = False):
    get_current_user(request)
    try:
        return skill_hub.detail(slug, namespace, force=force)
    except skill_hub.HubError as e:
        raise _hub_error(e)


@router.get("/icon")
def hub_icon(request: Request, slug: str = Query(...), namespace: str = ""):
    get_current_user(request)
    try:
        data, ctype = skill_hub.icon(slug, namespace)
    except skill_hub.HubError as e:
        raise _hub_error(e)
    # 图标变化不频繁，缓存一天；失败时前端显示占位字
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"})


@router.post("/install")
def hub_install(request: Request, body: dict):
    """安装广场技能。

    body: {slug, namespace?, version?, acknowledge?}
    返回：installed / needs_confirm；P0 拦截返回 400 + findings。
    """
    user = get_current_user(request)
    slug = str((body or {}).get("slug") or "").strip()
    namespace = str((body or {}).get("namespace") or "").strip()
    version = str((body or {}).get("version") or "").strip()
    acknowledge = bool((body or {}).get("acknowledge"))
    if not slug:
        raise HTTPException(status_code=400, detail={
            "code": "bad_request", "message": "缺少 slug"})
    try:
        return skill_hub.install(user["db_id"], slug, namespace, version,
                                 acknowledge=acknowledge)
    except InstallError as e:
        raise HTTPException(status_code=400, detail={
            "code": e.code, "message": str(e), "findings": e.findings})
    except skill_hub.HubError as e:
        raise _hub_error(e)
    except Exception as e:
        logger.error(f"SkillHub 安装失败 (slug={slug}): {e}", exc_info=True)
        raise HTTPException(status_code=500, detail={
            "code": "install_failed", "message": f"安装失败：{str(e)[:120]}"})
