"""工作区 API：一个工作区可被多个会话共享。

工作区负责文件目录与生命周期；消息、权限、终端/浏览器仍按 session 隔离。
删除语义刻意保守：有会话的工作区默认不允许删除，必须显式 force。
"""
import json
import os
import shutil
import subprocess
import sys

from fastapi import APIRouter, HTTPException, Query, Request
from server.models import WorkspaceCreate, WorkspaceRename
from server.routes.auth import get_current_user
from server.database import (
    create_workspace as db_create_workspace,
    get_workspace as db_get_workspace,
    list_workspaces as db_list_workspaces,
    rename_workspace as db_rename_workspace,
    delete_workspace as db_delete_workspace,
    count_workspace_sessions as db_count_workspace_sessions,
    list_sessions as db_list_sessions,
)

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


def _project_root():
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _workspace_dir(public_id: str, workspace_id: str):
    from agent.session_files import workspace_dir
    return workspace_dir(_project_root(), str(public_id), str(workspace_id))


def _write_meta(public_id: str, workspace_id: str, name: str = None):
    """尽量同步 workspace.json；写失败不影响数据库结果。"""
    try:
        root = _workspace_dir(public_id, workspace_id)
        path = os.path.join(root, "workspace.json")
        data = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data["id"] = str(workspace_id)
        data["workspace_id"] = str(workspace_id)
        if name:
            data["name"] = str(name)[:200]
        if not data.get("created_at"):
            from datetime import datetime
            data["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        os.makedirs(root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


@router.get("", response_model=list[dict])
def list_workspaces(request: Request, kind: str = Query("")):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return db_list_workspaces(user["db_id"], kind=kind or None)


@router.post("", response_model=dict)
def create_workspace(body: WorkspaceCreate = None, request: Request = None):
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    name = ((body.name if body else "") or "未命名工作区").strip()
    if len(name) > 200:
        raise HTTPException(status_code=400, detail="工作区名称过长，最大 200 字符")
    try:
        w = db_create_workspace(user["db_id"], name)
        from agent.session_files import ensure_workspace
        ensure_workspace(_project_root(), str(user["public_id"]), w["id"], name)
        _write_meta(str(user["public_id"]), w["id"], name)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建工作区失败: {e}")
    return w


@router.patch("/{workspace_id}", response_model=dict)
def rename_workspace(workspace_id: str, body: WorkspaceRename, request: Request = None):
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="名称不能为空")
    if len(name) > 200:
        raise HTTPException(status_code=400, detail="名称过长，最大 200 字符")
    w = db_rename_workspace(workspace_id, user["db_id"], name)
    if not w:
        raise HTTPException(status_code=404, detail="工作区不存在")
    _write_meta(str(user["public_id"]), workspace_id, name)
    return w


@router.post("/{workspace_id}/reveal", response_model=dict)
def reveal_workspace(workspace_id: str, request: Request = None):
    """在系统文件管理器中打开工作区目录（本机 macOS/Linux/Windows）。"""
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    w = db_get_workspace(workspace_id, user["db_id"])
    if not w:
        raise HTTPException(status_code=404, detail="工作区不存在")
    project_root = _project_root()
    public_id = str(user["public_id"])
    path = _workspace_dir(public_id, workspace_id)
    user_root = os.path.realpath(os.path.join(project_root, "document_output", public_id))
    try:
        if not os.path.isdir(path):
            from agent.session_files import ensure_workspace
            ensure_workspace(project_root, public_id, workspace_id, w.get("name") or "")
        real = os.path.realpath(path)
        if real != user_root and not real.startswith(user_root + os.sep):
            raise HTTPException(status_code=403, detail="工作区路径越界")
        if sys.platform == "darwin":
            subprocess.Popen(["open", real])
        elif os.name == "nt":
            os.startfile(real)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", real])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"打开工作区失败: {e}")
    return {"success": True, "path": path}


@router.delete("/{workspace_id}", response_model=dict)
def delete_workspace(workspace_id: str, request: Request = None, force: bool = Query(False)):
    """删除工作区。

    - 默认只允许删除没有会话的工作区；
    - force=true 连带删除该工作区下的会话消息（文件随后一起清理）；
    - 文件清理边界固定在本用户 document_output 下，拒绝符号链接逃逸。
    """
    user = get_current_user(request) if request else None
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    w = db_get_workspace(workspace_id, user["db_id"])
    if not w:
        raise HTTPException(status_code=404, detail="工作区不存在")
    n = db_count_workspace_sessions(workspace_id, user["db_id"])
    if n and not force:
        raise HTTPException(status_code=409, detail=f"工作区下还有 {n} 个会话，请先移走或选择连带删除")

    sessions = [s for s in db_list_sessions(user["db_id"])
                if (s.get("workspace_id") or s["id"]) == workspace_id]
    # 工作区被连带删除时，先关掉各会话的浏览器/终端，避免进程泄漏。
    for s in sessions:
        try:
            from server.browser_manager import browser_close_tool
            browser_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                               _session_id=s["id"])
        except Exception:
            pass
        try:
            from server.terminal_manager import terminal_close_tool
            terminal_close_tool(_user_id=user["db_id"], _public_id=user["public_id"],
                                _session_id=s["id"])
        except Exception:
            pass
    try:
        db_delete_workspace(workspace_id, user["db_id"], force=force)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    project_root = _project_root()
    public_id = str(user["public_id"])
    user_root = os.path.realpath(os.path.join(project_root, "document_output", public_id))
    canonical = _workspace_dir(public_id, workspace_id)
    try:
        # 先摘掉共享 session 的别名链接，再删 canonical。
        for s in sessions:
            posix = os.path.join(project_root, "document_output", public_id,
                                 "workspaces", s["id"])
            if os.path.islink(posix):
                os.unlink(posix)
        # 清理所有指向该 canonical 的别名（包括已没有 DB 行的历史链接）
        workspaces_root = os.path.join(project_root, "document_output", public_id, "workspaces")
        if os.path.isdir(workspaces_root):
            target_real = os.path.realpath(canonical)
            for name in os.listdir(workspaces_root):
                if name == workspace_id:
                    continue
                p = os.path.join(workspaces_root, name)
                if os.path.islink(p):
                    try:
                        if os.path.realpath(p) == target_real:
                            os.unlink(p)
                    except OSError:
                        pass
        if os.path.islink(canonical):
            os.unlink(canonical)
        else:
            real = os.path.realpath(canonical)
            if real != user_root and real.startswith(user_root + os.sep) and os.path.isdir(real):
                shutil.rmtree(real)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"工作区文件清理失败: {e}")
    return {"success": True, "deleted_sessions": n if force else 0,
            "workspace_id": workspace_id}
