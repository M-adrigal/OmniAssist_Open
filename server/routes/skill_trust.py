"""Skill 版本信任与能力清单 API。

信任对象是 `(user_id, skill_name, version, code_hash)`；代码或能力一变自动失效。
"""
import os
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from server.routes.auth import get_current_user
from server.stores import skill_trust as trust_store

router = APIRouter(prefix="/api/skills", tags=["skill_trust"])


class TrustRequest(BaseModel):
    version: int = None
    code_hash: str = None


class ManifestUpdate(BaseModel):
    capabilities: dict = None
    limits: dict = None
    runtime: str = None


def _current_skill(user_id: int, name: str):
    """取当前已加载的用户技能；不存在返回 None（不信任系统技能）。"""
    try:
        from server.main import get_skill_registry
        reg = get_skill_registry()
        skill = (reg.get_user_skills(user_id) or {}).get(name) if reg else None
        if skill is not None:
            return skill
    except Exception:
        pass
    try:
        from server.database import get_user_skills
        from agent.skill_registry import Skill
        rows = [r for r in get_user_skills(user_id, skill_name=name)
                if (r.get("skill_content") or "").strip()]
        return Skill.from_db_row(rows[0]) if rows else None
    except Exception:
        return None


@router.get("/trust")
def list_trust(request: Request):
    user = get_current_user(request)
    items = trust_store.list_for_user(user["db_id"])
    return {"ok": True, "items": items}


@router.get("/{name}/manifest")
def get_manifest(name: str, request: Request):
    user = get_current_user(request)
    skill = _current_skill(user["db_id"], name)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能不存在")
    from agent import skill_manifest as sm
    return {"ok": True, "name": skill.name, "version": skill.version,
            "code_hash": skill.code_hash, "manifest": skill.manifest,
            "manifest_summary": sm.summary(skill.manifest or {}),
            "trusted": trust_store.is_trusted(
                user["db_id"], skill.name, skill.version, skill.code_hash)}


@router.put("/{name}/manifest")
def update_manifest(name: str, body: ManifestUpdate, request: Request):
    """用户主动修改能力声明；版本 +1，旧信任自动失效。"""
    user = get_current_user(request)
    skill = _current_skill(user["db_id"], name)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能不存在")
    from agent import skill_manifest as sm
    raw = dict(skill.manifest or {})
    if body.capabilities is not None:
        raw["capabilities"] = body.capabilities
    if body.limits is not None:
        raw["limits"] = body.limits
    if body.runtime is not None:
        raw["runtime"] = body.runtime
    mf = sm.normalize_manifest(raw, skill_name=skill.name)
    mf["version"] = max(1, int(skill.version or 1)) + 1
    if getattr(skill, "path", ""):
        # 磁盘技能：写 sidecar；SKILL.md 不动。
        mf = sm.save_manifest(skill.path, mf,
                              open(os.path.join(skill.path, "SKILL.md"), encoding="utf-8").read(),
                              skill.scripts)
    else:
        from server.database import _get_connection, get_user_skills
        import json as _json
        _rows = [r for r in get_user_skills(user["db_id"], skill_name=name)
                 if (r.get("skill_content") or "").strip()]
        _row = _rows[0] if _rows else {}
        _content = _row.get("skill_content") or ""
        try:
            _scripts = _json.loads(_row.get("skill_scripts") or "[]")
        except Exception:
            _scripts = []
        mf = sm.attach_hash(mf, _content, _scripts)
        conn = _get_connection()
        conn.execute(
            "UPDATE user_skills SET skill_version=?, code_hash=?, manifest_json=? "
            "WHERE user_id=? AND skill_name=?",
            (mf.get("version", 1), mf.get("code_hash", ""),
             _json.dumps(mf, ensure_ascii=False), user["db_id"], name),
        )
        conn.commit()
    try:
        from server.main import get_skill_registry
        reg = get_skill_registry()
        if reg:
            reg.clear_user_skills(user["db_id"])
            if getattr(skill, "path", ""):
                reg.load_user_skills_from_fs(user["db_id"])
    except Exception:
        pass
    return {"ok": True, "version": mf.get("version", 1),
            "code_hash": mf.get("code_hash", ""), "manifest": mf}


@router.post("/{name}/trust")
def trust_skill(name: str, body: TrustRequest, request: Request):
    user = get_current_user(request)
    skill = _current_skill(user["db_id"], name)
    if skill is None:
        raise HTTPException(status_code=404, detail="技能不存在")
    if body.version is not None and int(body.version) != int(skill.version):
        raise HTTPException(status_code=409, detail="技能版本已变化，请刷新后重新审查")
    if body.code_hash and body.code_hash != skill.code_hash:
        raise HTTPException(status_code=409, detail="技能代码已变化，请刷新后重新审查")
    ok = trust_store.trust_version(
        user["db_id"], skill.name, skill.version, skill.code_hash, skill.manifest)
    if not ok:
        raise HTTPException(status_code=500, detail="保存信任失败")
    return {"ok": True, "version": skill.version, "code_hash": skill.code_hash,
            "manifest": skill.manifest}


@router.delete("/{name}/trust")
def revoke_trust(name: str, request: Request):
    user = get_current_user(request)
    trust_store.revoke(user["db_id"], name)
    return {"ok": True}
