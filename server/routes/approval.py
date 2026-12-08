"""敏感操作审批端点。

POST /api/chat/{session_id}/approve
Body: {"group_id": "...", "decisions": [{"item_id": "...", "decision": "approve"|"reject"}, ...]}

- 校验会话归属（task.user_id == 当前用户），防越权确认他人会话。
- group 不存在/已过期 -> 409。
- 决议写入 approval_store，唤醒等待中的 Agent 循环。
- 每次审批写入 logs/audit.log（可追溯）。
"""
import logging
import os
from datetime import datetime

from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel

from server.stores.approval import approval_store
from server.stores.trust import trust_store, audit_log
from server.routes.auth import get_current_user
from server.database import get_session

router = APIRouter(prefix="/api/chat", tags=["approval"])
log = logging.getLogger("approval")


class DecisionItem(BaseModel):
    item_id: str
    decision: str  # "approve" | "reject" | "skip"


class ApproveBody(BaseModel):
    group_id: str
    decisions: list[DecisionItem]
    scope: bool = False   # 本轮后续同类（非终端/非破坏性）自动通过
    trust_skill: bool = False  # 信任该 Skill 当前版本（后续不再逐次询问）


def _audit(session_id: str, group_id: str, user_id: int, decisions: dict):
    try:
        os.makedirs("logs", exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = (
            f"[{ts}] APPROVAL session={session_id} group={group_id} "
            f"user={user_id} decisions={decisions}\n"
        )
        with open("logs/audit.log", "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


@router.post("/{session_id}/approve")
async def approve(session_id: str, body: ApproveBody, request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # 会话归属校验：只能确认自己会话里的请求
    from server.routes.chat import get_running_task
    task = get_running_task(session_id)
    if not task:
        raise HTTPException(status_code=404, detail="没有正在运行的任务")
    if task.user_id != user["db_id"]:
        raise HTTPException(status_code=403, detail="无权操作该会话")

    decisions = {d.item_id: d.decision for d in body.decisions}
    valid = {"approve", "reject", "skip"}
    for d in body.decisions:
        if d.decision not in valid:
            raise HTTPException(status_code=400, detail=f"非法决议: {d.decision}")

    rec = approval_store.get_record(body.group_id) or {}
    if rec and (str(rec.get("session_id") or "") != str(session_id)
                or int(rec.get("owner_id") or 0) != int(user["db_id"])):
        raise HTTPException(status_code=403, detail="无权操作该确认请求")
    # 先落信任/scope，再 resolve future。否则等待方被唤醒后可能立刻执行同 Skill
    # 的下一个工具，此时信任还没写进 DB，会再次弹一次审批（race）。
    if body.trust_skill:
        from server.stores import skill_trust
        for it in rec.get("items") or []:
            sk = it.get("skill") or {}
            iid = str(it.get("item_id") or "")
            if sk and decisions.get(iid) == "approve":
                skill_trust.trust_version(
                    user["db_id"], sk.get("name", ""), sk.get("version", 1),
                    sk.get("code_hash", ""), sk.get("manifest") or {},
                )

    if body.scope:
        tools = []
        for it in rec.get("items") or []:
            n = str(it.get("tool") or "")
            if (n and n not in ("terminal_run", "terminal_write", "terminal_close")
                    and not n.startswith(("delete_", "install_", "restart_"))):
                tools.append(n)
        approval_store.grant_scope(session_id, user["db_id"], tools)

    try:
        # 增量提交：逐项写入决议，所有项决策齐备后由 store 释放 future。
        for d in body.decisions:
            approval_store.resolve_item(
                body.group_id, d.item_id, d.decision, session_id, user["db_id"]
            )
    except KeyError:
        raise HTTPException(status_code=409, detail="该确认请求已过期或不存在")
    except PermissionError:
        raise HTTPException(status_code=403, detail="无权操作该确认请求")

    _audit(session_id, body.group_id, user["db_id"], decisions)
    log.info(f"审批已提交 session={session_id} group={body.group_id} user={user['db_id']} decisions={decisions}")
    return {"success": True}


class TrustBody(BaseModel):
    enabled: bool = None          # 兼容旧调用：True=full, False=workspace
    mode: str = None              # 显式模式：read / workspace / full


def _check_session_owner(session_id: str, user: dict) -> dict:
    """校验当前用户对该会话的归属；返回会话记录，否则抛 HTTP 异常。"""
    s = get_session(session_id)
    if not s:
        raise HTTPException(status_code=404, detail="会话不存在")
    if s.get("user_id") != user["db_id"] and user.get("user_type") != "admin":
        raise HTTPException(status_code=403, detail="无权操作该会话")
    return s


@router.get("/{session_id}/trust")
def get_trust(session_id: str, request: Request):
    """查询该会话的权限模式（request / full）。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _check_session_owner(session_id, user)
    return trust_store.get(session_id, user["db_id"])


@router.post("/{session_id}/trust")
def set_trust(session_id: str, body: TrustBody, request: Request):
    """切换会话权限模式：request（请求批准） / full（完全访问权限）。"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    _check_session_owner(session_id, user)
    mode = body.mode
    if mode is None:
        mode = "full" if body.enabled else "workspace"
    if mode == "request":
        mode = "workspace"
    if mode not in ("read", "workspace", "full"):
        raise HTTPException(status_code=400, detail="mode 仅支持 read / workspace / full")
    # 完全权限能触及服务器内容，只允许管理员；普通用户最高到工作区修改。
    if mode == "full" and user.get("user_type") != "admin":
        raise HTTPException(status_code=403, detail="只有管理员可以使用完全权限")
    ok = trust_store.set(session_id, user["db_id"], enabled=body.enabled, mode=mode)
    if not ok:
        raise HTTPException(status_code=409, detail="信任状态更新冲突，请刷新后重试")
    state = trust_store.get(session_id, user["db_id"])
    audit_log("TRUST", session=session_id, user=user["db_id"], mode=state["mode"])
    log.info(f"会话权限模式变更 session={session_id} user={user['db_id']} mode={state['mode']}")
    return {"success": True, "enabled": state["enabled"], "mode": state["mode"]}
