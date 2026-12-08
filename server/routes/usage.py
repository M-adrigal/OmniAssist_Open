"""Token 消耗统计接口（按用户隔离；管理员可看全平台）。

口径说明：
- total_tokens 一律取服务商回传的 usage；is_estimated=1 的记录是兜底估算，
  真实占比在接口里用 estimated_calls / calls 给出，前端需明确标注，避免误当账单。
"""

from datetime import date, timedelta

from fastapi import APIRouter, HTTPException, Query, Request

from server.routes.auth import get_current_user
from server.stores import usage as usage_store

router = APIRouter(prefix="/api/usage", tags=["usage"])


def _resolve_scope(request: Request, all_users: bool):
    """确定查询范围：默认只看自己；管理员可显式请求全平台。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    scope_all = bool(all_users) and user.get("user_type") == "admin"
    return user, scope_all


def _parse_range(days: int = None, start: str = None, end: str = None):
    """解析时间范围。start/end 优先级高于 days。"""
    today = date.today()
    if start or end:
        try:
            e = date.fromisoformat(end) if end else today
            s = date.fromisoformat(start) if start else e
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
        if s > e:
            s, e = e, s
        # 防御：单次查询跨度不超过 366 天
        if (e - s).days > 366:
            raise HTTPException(status_code=400, detail="查询跨度不能超过 366 天")
        return s.isoformat(), e.isoformat()

    try:
        n = int(days or 30)
    except (TypeError, ValueError):
        n = 30
    n = max(1, min(366, n))
    return (today - timedelta(days=n - 1)).isoformat(), today.isoformat()


@router.get("/summary")
def usage_summary(request: Request,
                  days: int = Query(30, ge=1, le=366),
                  start: str = None, end: str = None,
                  all_users: int = 0):
    """按天聚合的柱状图数据 + 总计 + 来源拆分 + 中断/异常任务统计。"""
    user, scope_all = _resolve_scope(request, all_users)
    s, e = _parse_range(days, start, end)
    data = usage_store.summary_by_day(user["db_id"], s, e, scope_all=scope_all)
    data["start"], data["end"] = s, e
    data["scope"] = "all" if scope_all else "self"
    # 中断/异常统计固定看近 7 天（与查询范围解耦：它回答的是「服务稳不稳」，
    # 不是「这 30 天用了多少」）。全为 0 时前端不显示，不制造噪音。
    data["pending"] = usage_store.pending_stats(
        user["db_id"], days=7, scope_all=scope_all
    )
    return data


@router.get("/hourly")
def usage_hourly(request: Request,
                 day: str = Query(..., alias="date", max_length=10),
                 all_users: int = 0):
    """某一天按小时聚合，供柱状图点某天后下钻。

    日期解析复用 _parse_range：格式错误 / 跨度超限都走同一套 400，
    不会把脏字符串直接拼进 SQL。
    """
    user, scope_all = _resolve_scope(request, all_users)
    s, e = _parse_range(1, day, day)
    data = usage_store.summary_by_hour(user["db_id"], s, scope_all=scope_all)
    data["scope"] = "all" if scope_all else "self"
    return data


@router.get("/sessions")
def usage_sessions(request: Request,
                   start: str = None, end: str = None,
                   days: int = Query(30, ge=1, le=366),
                   page: int = Query(1, ge=1),
                   size: int = Query(20, ge=1, le=200),
                   q: str = Query(None, max_length=100),
                   all_users: int = 0):
    """按会话聚合的分页明细。q 为会话标题关键字（模糊匹配）。"""
    user, scope_all = _resolve_scope(request, all_users)
    s, e = _parse_range(days, start, end)
    data = usage_store.list_session_usage(
        user["db_id"], s, e, page=page, size=size, scope_all=scope_all, q=q
    )
    data["start"], data["end"] = s, e
    data["q"] = (q or "").strip()
    # 模型 ID → 可读显示名。账单仍以 model ID 为准，这里只做展示映射。
    data["model_labels"] = usage_store.model_label_map()
    return data


@router.get("/session/{session_id}")
def usage_session_detail(session_id: str, request: Request, all_users: int = 0):
    """单个会话的逐次调用明细。"""
    user, scope_all = _resolve_scope(request, all_users)
    rows = usage_store.session_detail(
        user["db_id"], session_id, scope_all=scope_all
    )
    return {"session_id": session_id, "items": rows}


@router.get("/session/{session_id}/summary")
def usage_session_summary(session_id: str, request: Request, all_users: int = 0):
    """单个会话的用量汇总（底部状态栏 chip）。

    与逐次明细同源，但只做一次聚合查询；普通用户按 user_id 隔离，
    拿别人的会话号查只会得到空账，不会泄漏数据。
    """
    user, scope_all = _resolve_scope(request, all_users)
    data = usage_store.summary_by_session(
        user["db_id"], session_id, scope_all=scope_all
    )
    return {"session_id": session_id, "total": data,
            "scope": "all" if scope_all else "self"}


@router.get("/orphan/{source}")
def usage_orphan_detail(source: str, request: Request,
                        owner: int = 0, all_users: int = 0):
    """不属于任何会话的调用明细（形象生成、记忆整理等）。

    单独一条路由，不让前端往 `/session/` 里塞空字符串：那会 404，
    用户看到的是「加载失败：Not Found」——账单点不开等于没有账。

    owner 是行的归属用户（管理员切「全平台」时才有值）。普通用户传别人的
    owner 直接拒：明细里是逐次调用，跨用户看等于绕过归属校验。
    """
    user, scope_all = _resolve_scope(request, all_users)
    me = int(user["db_id"])
    oid = int(owner or 0)
    if oid and oid != me and not scope_all:
        raise HTTPException(status_code=403, detail="只能查看自己的调用明细")
    src = (source or "")[:32]
    rows = usage_store.session_detail(
        oid or me, None, scope_all=False, source=src
    )
    return {"session_id": None, "source": src, "items": rows}
