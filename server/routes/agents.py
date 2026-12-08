"""智能体列表 + 个人智能体管理 API。

读取时返回「通用池 + 个人池」的合并视图，与个人技能同一套口径：
- 通用池：agent/profiles/*.yaml，平台内置、只读（internal 的不列出）。
- 个人池：user_agents 表，按整数 db_id 隔离，本人可增删改。

只暴露前端卡片需要的最小字段（名称、描述）；system_prompt / assigned_skills
等内部细节不进列表，避免把用户写的提示词暴露到界面和未来可能的分享链接里。
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from server.routes.auth import get_current_user
from server.database import (
    get_user_agents, save_user_agent, delete_user_agent, toggle_user_agent,
)

router = APIRouter(prefix="/api/agents", tags=["agents"])

# 名称校验：OpenAI 工具名只允许字母数字下划线短横线；同时挡掉与通用池的
# 委派工具撞名（个人版本活在私有命名空间，撞名会让模型看到两个同名工具）。
import re
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$")


def _agent_pool():
    # 延迟导入：server.main 在模块初始化时装配 AgentPool，
    # 直接在顶层 import 会撞上循环依赖。
    try:
        from __main__ import get_agent_pool as get
    except ImportError:
        from server.main import get_agent_pool as get
    return get()


def _public_names() -> set:
    """通用池里对模型可见的名字（internal 排除）。"""
    try:
        profiles = getattr(_agent_pool(), "_profiles", {}) or {}
        return {n for n, p in profiles.items() if p and not p.get("internal")}
    except Exception:
        return set()


def _check_name(name: str, user_id: int, exclude_self: bool = False):
    n = (name or "").strip()
    if not _NAME_RE.match(n):
        raise HTTPException(400, "名称只能用英文字母、数字、下划线和短横线，且以字母开头（2–40 字符）")
    if n in _public_names():
        raise HTTPException(409, f"名称 {n} 与平台内置智能体冲突，请换一个")
    if not exclude_self:
        try:
            if any(a["agent_name"] == n for a in get_user_agents(user_id)):
                raise HTTPException(409, f"你已经有名为 {n} 的智能体了")
        except HTTPException:
            raise
        except Exception:
            pass
    return n


@router.get("")
async def list_agents(_user=Depends(get_current_user)):
    """返回可委派的子智能体列表（通用池 + 本人的个人池）。"""
    common = []
    try:
        profiles = getattr(_agent_pool(), "_profiles", {}) or {}
        for name in sorted(profiles):
            profile = profiles[name] or {}
            if profile.get("internal"):
                continue
            desc = (profile.get("description") or "").strip()
            if desc:
                common.append({
                    "name": name, "description": desc,
                    "source": "system", "enabled": True,
                })
    except Exception:
        pass

    personal = []
    try:
        for a in get_user_agents(_user["db_id"]):
            personal.append({
                "name": a["agent_name"],
                "description": (a.get("description") or "").strip(),
                "source": "user",
                "enabled": bool(a.get("enabled", 1)),
                "assigned_skills": a.get("assigned_skills", []),
            })
    except Exception:
        pass
    return {"agents": common + personal}


@router.post("")
async def create_agent(body: dict, request: Request, _user=Depends(get_current_user)):
    """新建个人智能体。只写自己的记录，绝不接收 user_id 参数（防越权）。"""
    name = _check_name(body.get("name"), _user["db_id"])
    prompt = (body.get("system_prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "system_prompt 不能为空")
    skills = body.get("assigned_skills") or []
    if not isinstance(skills, list) or any(not isinstance(s, str) for s in skills):
        raise HTTPException(400, "assigned_skills 必须是字符串数组")
    row = save_user_agent(
        _user["db_id"], name, (body.get("description") or "").strip(),
        prompt, skills[:20],
    )
    return {"ok": True, "agent": {k: row[k] for k in ("agent_name", "description", "enabled")}}


@router.put("/{name}")
async def update_agent(name: str, body: dict, request: Request,
                       _user=Depends(get_current_user)):
    """更新个人智能体。只改自己的记录。"""
    _check_name(name, _user["db_id"], exclude_self=True)
    existing = [a for a in get_user_agents(_user["db_id"]) if a["agent_name"] == name]
    if not existing:
        raise HTTPException(404, "智能体不存在")
    prompt = (body.get("system_prompt") or "").strip() or existing[0]["system_prompt"]
    skills = body.get("assigned_skills")
    if skills is None:
        skills = existing[0].get("assigned_skills", [])
    if not isinstance(skills, list) or any(not isinstance(s, str) for s in skills):
        raise HTTPException(400, "assigned_skills 必须是字符串数组")
    row = save_user_agent(
        _user["db_id"], name,
        (body.get("description") if body.get("description") is not None
         else existing[0].get("description", "")),
        prompt, skills[:20], existing[0].get("enabled", 1),
    )
    return {"ok": True, "agent": {k: row[k] for k in ("agent_name", "description", "enabled")}}


@router.put("/{name}/toggle")
async def toggle_agent(name: str, body: dict, request: Request,
                       _user=Depends(get_current_user)):
    """切换个人智能体启用状态。"""
    ok = toggle_user_agent(_user["db_id"], name, bool(body.get("enabled")))
    if not ok:
        raise HTTPException(404, "智能体不存在")
    return {"ok": True}


@router.delete("/{name}")
async def remove_agent(name: str, request: Request, _user=Depends(get_current_user)):
    """删除个人智能体（只能删自己的）。"""
    if not delete_user_agent(_user["db_id"], name):
        raise HTTPException(404, "智能体不存在")
    return {"ok": True}
