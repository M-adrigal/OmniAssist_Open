"""子智能体列表 API。

只暴露前端卡片需要的最小字段（名称、描述），不暴露 system_prompt /
assigned_skills 等内部细节。列表来自 AgentPool 已加载的 profile，
和主模型实际能调用的 delegate_* 工具是同一份真相源。
"""
from fastapi import APIRouter, Depends

from server.routes.auth import get_current_user

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _agent_pool():
    # 延迟导入：server.main 在模块初始化时装配 AgentPool，
    # 直接在顶层 import 会撞上循环依赖。
    try:
        from __main__ import get_agent_pool as get
    except ImportError:
        from server.main import get_agent_pool as get
    return get()


@router.get("")
async def list_agents(_user=Depends(get_current_user)):
    """返回可委派的子智能体列表（登录用户可见）。"""
    pool = _agent_pool()
    profiles = getattr(pool, "_profiles", {}) or {}
    agents = []
    for name in sorted(profiles):
        profile = profiles[name] or {}
        desc = (profile.get("description") or "").strip()
        if not desc:
            continue
        agents.append({"name": name, "description": desc})
    return {"agents": agents}
