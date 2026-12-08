"""用户自助上传 Skill 安装路由。

支持两种输入：
  1. zip 压缩包（≤10MB，解压后 ≤30MB，≤200 个文件）—— Anthropic 规范的技能文件夹打包；
  2. 单个 SKILL.md（≤1MB）—— 纯指令类技能（无脚本）。

安装链路（与前端三态一一对应）：
  上传 → 结构校验（zip 安全 / frontmatter 规范） → 风险扫描（agent/skill_risk）
   → P0 拦截 / P1 待确认（acknowledge=true 才装）/ P2 直接装 → 写入 user_skills 表。

**存储决策**：上传的技能只写 `user_skills` 表（skill_content=SKILL.md 原文，
skill_scripts=从 zip 内 .py 解析出的脚本摘要），不落 agent/skills/user/ 磁盘目录。
理由：与「设置里手工创建的技能」完全同构 —— 执行、预览、启停、上下文注入
全部复用现有链路，不存在「磁盘一份、表一份」的两处不一致。

**软删除**：卸载不删行，把整行序列化到 agent/skills/user/{user_id}/.trash/
下的 JSON 备份（保留 30 天，可恢复），与 skill_editor 的目录级软删同目录同时效。
"""

import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile

from server.routes.auth import get_current_user
from agent.logger import get_logger

logger = get_logger("skill_upload")

router = APIRouter(prefix="/api/skills", tags=["skill_upload"])

# ===== 安装核心在 server/skill_install.py =====
# 上传与「技能广场安装」共用同一条信任边界：zip 安全解压 / 结构校验 /
# 风险扫描 / 写库。这里只保留路由与软删除，校验逻辑不要在本文件里再写一份。
from server.skill_install import (  # noqa: F401  （UploadError 供路由与外部导入）
    ALLOWED_EXTENSIONS, BLOCKED_EXTENSIONS, MAX_DESC_LEN, MAX_FILES, MAX_MD_SIZE,
    MAX_NAME_LEN, MAX_SINGLE_FILE, MAX_UNCOMPRESSED, MAX_ZIP_SIZE, NAME_RE,
    InstallError, _check_member_name, _cleanup_tmp, _clear_skill_cache,
    _collect_scripts, _find_skill_root, _is_disable_marker, _is_ignored_zip_member,
    _make_tmp_dir, _parse_frontmatter, _safe_extract_zip, _system_skill_names,
    _validate_frontmatter, install_md_text, install_zip_bytes,
)

# 兼容旧名字：本模块历史上抛的是 UploadError，测试与外部代码按这个名字捕获。
UploadError = InstallError

TRASH_RETENTION_DAYS = 30       # 卸载备份保留天数（与 skill_editor 一致）


# ===== 软删除（卸载/恢复/回收站）=====

def _trash_dir(user_id: int) -> str:
    from agent.skill_editor import _get_user_dir
    return os.path.join(_get_user_dir(user_id), ".trash")


def _uninstall_skill_row(user_id: int, name: str) -> dict:
    """把一条用户技能软删：备份整行到 .trash JSON 后删除。"""
    from server.database import get_user_skills, delete_user_skill

    rows = [r for r in get_user_skills(user_id, skill_name=name)
            if not ((r.get("enabled") == 0) and not (r.get("skill_content") or "").strip())]
    if not rows:
        raise HTTPException(status_code=404, detail="技能不存在")

    row = rows[0]
    trash = _trash_dir(user_id)
    os.makedirs(trash, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_path = os.path.join(trash, f"{name}.{stamp}.json")
    payload = {
        "kind": "db_skill",     # 与目录级备份区分（cleanup 两类都清）
        "skill_name": row["skill_name"],
        "skill_content": row.get("skill_content") or "",
        "skill_scripts": row.get("skill_scripts") or "[]",
        "source": row.get("source") or "editor",
        "risk_level": row.get("risk_level") or "low",
        "skill_version": row.get("skill_version") or 1,
        "code_hash": row.get("code_hash") or "",
        "manifest_json": row.get("manifest_json") or "{}",
        "deleted_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    delete_user_skill(row["id"])

    _clear_skill_cache(user_id)
    return {"ok": True, "backup": os.path.basename(backup_path),
            "message": f"技能 '{name}' 已卸载（备份保留 {TRASH_RETENTION_DAYS} 天，可恢复）"}


def _restore_skill_row(user_id: int, name: str) -> dict:
    """从 .trash 里找该技能最近一份 JSON 备份，写回 user_skills 表。"""
    from server.database import save_user_skill, get_user_skills

    trash = _trash_dir(user_id)
    if not os.path.isdir(trash):
        raise HTTPException(status_code=404, detail="没有可恢复的备份")

    cands = sorted(
        (f for f in os.listdir(trash)
         if f.startswith(name + ".") and f.endswith(".json")),
        reverse=True,
    )
    if not cands:
        raise HTTPException(status_code=404, detail=f"没有找到 '{name}' 的备份")

    with open(os.path.join(trash, cands[0]), "r", encoding="utf-8") as f:
        payload = json.load(f)

    # 已存在同名技能时不覆盖
    if any(r["skill_name"] == name for r in get_user_skills(user_id)):
        raise HTTPException(status_code=409, detail=f"技能 '{name}' 已存在，请先卸载当前版本")

    save_user_skill(
        user_id, payload["skill_name"], payload.get("skill_content") or "",
        payload.get("skill_scripts") or "[]", enabled=1,
        source=payload.get("source"), risk_level=payload.get("risk_level"),
        skill_version=payload.get("skill_version"),
        code_hash=payload.get("code_hash"),
        manifest_json=payload.get("manifest_json"),
    )
    os.remove(os.path.join(trash, cands[0]))
    _clear_skill_cache(user_id)
    return {"ok": True, "message": f"技能 '{name}' 已恢复"}


def _list_trash(user_id: int) -> list:
    """回收站列表：DB 技能 JSON 备份 + 目录级软删（skill_editor 的 .trash 目录）。"""
    items = []
    trash = _trash_dir(user_id)
    if not os.path.isdir(trash):
        return items
    for entry in sorted(os.listdir(trash), reverse=True):
        path = os.path.join(trash, entry)
        if entry.endswith(".json") and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                items.append({
                    "backup": entry, "name": payload.get("skill_name", entry),
                    "kind": "db_skill", "deleted_at": payload.get("deleted_at", ""),
                    "risk_level": payload.get("risk_level", "low"),
                })
            except Exception:
                continue
        elif os.path.isdir(path):
            skill = entry.split(".")[0]
            items.append({
                "backup": entry, "name": skill, "kind": "dir_skill",
                "deleted_at": "", "risk_level": "low",
            })
    return items


def cleanup_skill_trash(user_id: int, retention_days: int = None) -> dict:
    """清理超过保留期的卸载备份（DB JSON 与目录级两类都清）。

    与 agent/skill_editor.cleanup_trashed_skills 同目录同时效；
    那一个按目录扫，这一个按 .json 扫，互不遗漏。
    """
    days = TRASH_RETENTION_DAYS if retention_days is None else max(0, int(retention_days))
    trash = _trash_dir(user_id)
    result = {"removed": [], "count": 0, "kept": 0}
    if not os.path.isdir(trash):
        return result
    cutoff = time.time() - days * 86400
    for entry in os.listdir(trash):
        path = os.path.join(trash, entry)
        # 两类备份名都带 .{YYYYmmdd-HHMMSS} 时间戳（JSON 多一个 .json 后缀）
        stem = entry[:-5] if entry.endswith(".json") else entry
        parts = stem.rsplit(".", 1)
        if len(parts) != 2:
            continue
        try:
            ts = time.mktime(time.strptime(parts[1], "%Y%m%d-%H%M%S"))
        except ValueError:
            continue
        if ts >= cutoff:
            result["kept"] += 1
            continue
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            result["removed"].append(entry)
            result["count"] += 1
        except OSError:
            continue
    return result


# ===== 缓存刷新 =====

def _clear_skill_cache(user_id: int):
    try:
        from __main__ import get_skill_registry as gsr
    except ImportError:
        from server.main import get_skill_registry as gsr
    try:
        gsr().clear_user_skills(user_id)
    except Exception as e:
        logger.warning(f"清除技能缓存失败 (user={user_id}): {e}")


def _system_skill_names() -> set:
    try:
        from __main__ import get_skill_registry as gsr
    except ImportError:
        from server.main import get_skill_registry as gsr
    try:
        return set(gsr().get_system_skill_names())
    except Exception:
        return set()


# ===== 主接口 =====

@router.post("/upload")
async def upload_skill(
    request: Request,
    file: UploadFile = File(...),
    acknowledge: bool = Query(False, description="用户已确认 P1 敏感操作"),
):
    """上传并安装技能（zip 或单个 SKILL.md）。

    返回三态：
      - installed：已安装（P2 放行，或 P1 且 acknowledge=true）
      - needs_confirm：命中 P1，前端展示清单后带 acknowledge=true 重传
      - blocked（HTTP 400）：命中 P0，附 findings 说明哪条规则命中
    """
    user = get_current_user(request)
    user_id = user["db_id"]

    filename = (file.filename or "").lower()
    raw = await file.read()

    try:
        if filename.endswith(".zip"):
            return install_zip_bytes(user_id, raw, acknowledge=acknowledge, source="uploaded")
        if filename.endswith(".md"):
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise UploadError("SKILL.md 不是 UTF-8 编码的文本文件", code="bad_encoding")
            return install_md_text(user_id, content, acknowledge=acknowledge, source="uploaded")
        raise HTTPException(status_code=400, detail="只支持 .zip 压缩包或 .md 技能文件")
    except UploadError as e:
        # 同名冲突沿用 409，其余校验失败 400 —— 与旧行为一致，前端只认 code 字段
        status = 409 if e.code == "conflict" else 400
        raise HTTPException(
            status_code=status,
            detail={"code": e.code, "message": str(e), "findings": e.findings},
        )


@router.delete("/upload/{name}")
def uninstall_skill(name: str, request: Request):
    """卸载技能（软删：备份到 .trash，保留 30 天可恢复）。"""
    user = get_current_user(request)
    return _uninstall_skill_row(user["db_id"], name)


@router.post("/upload/{name}/restore")
def restore_skill(name: str, request: Request):
    """从回收站恢复已卸载的技能。"""
    user = get_current_user(request)
    return _restore_skill_row(user["db_id"], name)


@router.get("/trash")
def list_trash(request: Request):
    """回收站列表（卸载备份）。"""
    user = get_current_user(request)
    return {"items": _list_trash(user["db_id"])}


# ===== 回收站：永久删除 / 技能导出 =====

# 技能名规范（与 Anthropic Agent Skills 一致，比 backup 名更严）
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _resolve_trash_entry(user_id: int, backup: str) -> str:
    """把回收站里的一个 backup 名解析成绝对路径，并确认它就在本人的 .trash 里。

    回收站条目来自磁盘文件名，但接口参数是用户可控的 —— 必须挡 `../`、
    绝对路径、以及 realpath 之后跳出 .trash 的情况，否则等于给了任意删除。
    """
    if (not backup or backup in (".", "..")
            or "/" in backup or "\\" in backup or os.sep in backup):
        raise HTTPException(status_code=400, detail="备份名不合法")
    trash = os.path.realpath(_trash_dir(user_id))
    path = os.path.realpath(os.path.join(trash, backup))
    if not path.startswith(trash + os.sep):
        raise HTTPException(status_code=400, detail="备份名不合法")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="备份不存在（可能已被清理）")
    return path


@router.delete("/trash/{backup}")
def delete_trash_item(backup: str, request: Request):
    """回收站里**永久删除**某一项（不可恢复）。

    与「卸载」的区别：卸载是把技能移进回收站（30 天可恢复），
    这里是把回收站里那份备份彻底删掉（用户主动放弃恢复）。
    """
    user = get_current_user(request)
    path = _resolve_trash_entry(user["db_id"], backup)
    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as e:
        logger.error(f"回收站删除失败 user={user['db_id']} backup={backup}: {e}")
        raise HTTPException(status_code=500, detail=f"删除失败: {e}")

    logger.info(f"回收站永久删除: user={user['db_id']} backup={backup}")
    return {"deleted": backup}


def _skill_disk_dirs(user_id: int, name: str) -> list:
    """技能可能的磁盘目录：系统技能 → agent/skills/{name}；用户文件技能 → user/{db_id}/{name}。"""
    from agent.skill_editor import _get_user_dir
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return [
        os.path.join(root, "agent", "skills", name),
        os.path.join(_get_user_dir(user_id), name),
    ]


def _zip_disk_skill(zf: zipfile.ZipFile, skill_dir: str, full: bool = False) -> int:
    """把磁盘上的技能目录整体打进 zip。

    full=False 是 portable：跳过平台私有 `.omni/` sidecar，导出的仍是纯
    Anthropic Agent Skills 结构；full=True 才带版本/能力清单用于内部迁移。
    """
    n = 0
    for dirpath, dirs, files in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".trash")
                   and (full or d != ".omni")]
        for fn in sorted(files):
            if fn.endswith((".pyc", ".pyo")) or fn.startswith("."):
                continue
            # 技能目录里的本地凭据不进入任何导出包：portable 是分享，
            # full 是迁移备份，两者都不应把用户明文密钥带给别人。
            if (fn.startswith("config.local.json") or fn in ("secrets.json", ".env")
                    or fn.startswith(".env") or fn.endswith((".local.json", ".secret.json"))):
                continue
            full = os.path.join(dirpath, fn)
            zf.write(full, os.path.relpath(full, skill_dir))
            n += 1
    return n


def _zip_db_skill(zf: zipfile.ZipFile, row: dict, full: bool = False) -> int:
    """把只存表的技能还原成「文件夹 + SKILL.md + scripts/*.py」的规范结构。"""
    n = 0
    content = row.get("skill_content") or ""
    if content.strip():
        zf.writestr("SKILL.md", content)
        n += 1
    try:
        scripts = json.loads(row.get("skill_scripts") or "[]")
    except (json.JSONDecodeError, TypeError):
        scripts = []
    for item in scripts:
        if not isinstance(item, dict):
            continue
        sname = (item.get("name") or "tool").strip() or "tool"
        code = item.get("execution_code") or ""
        zf.writestr(f"scripts/{sname}.py", code)
        n += 1
    if full:
        mf = row.get("manifest_json") or ""
        if mf:
            try:
                parsed = json.loads(mf)
                zf.writestr(".omni/skill-manifest.json",
                            json.dumps(parsed, ensure_ascii=False, indent=2) + "\n")
                n += 1
            except Exception:
                pass
    return n


@router.get("/export/{name}")
def export_skill(name: str, request: Request, full: bool = Query(False)):
    """把技能导出成 zip（SKILL.md + scripts/），用于备份或分享给他人再上传。

    同时支持三种来源：
      · 系统技能        —— 读 agent/skills/{name}/
      · 用户「文件」技能 —— 读 agent/skills/user/{db_id}/{name}/
      · 只存表的技能    —— 从 user_skills 行还原成规范目录结构
    """
    user = get_current_user(request)
    uid = user["db_id"]
    if not _SKILL_NAME_RE.match(name or ""):
        raise HTTPException(status_code=400, detail="技能名不合法")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        disk_dir = next((d for d in _skill_disk_dirs(uid, name) if os.path.isdir(d)), None)
        if disk_dir:
            count = _zip_disk_skill(zf, disk_dir, full=bool(full))
        else:
            from server.database import get_user_skills
            rows = [r for r in get_user_skills(uid, skill_name=name)
                    if not ((r.get("enabled") == 0) and not (r.get("skill_content") or "").strip())]
            if not rows:
                raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
            count = _zip_db_skill(zf, rows[0], full=bool(full))

    if count <= 0:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 没有可导出的内容")

    data = buf.getvalue()
    logger.info(f"技能导出: user={uid} name={name} files={count} bytes={len(data)}")
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}.zip"'},
    )
