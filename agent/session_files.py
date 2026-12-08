"""会话 / 工作区文件布局唯一真相源。

## 目录结构（v2：会话即工作区）

    document_output/{public_id}/
        workspaces/{session_id}/
            workspace.json     工作区元信息（session_id / name / created_at）
            apps/{app}/        HTML/CSS/JS 应用；同一应用的资源放同一目录
            files/             文档、表格、数据等普通产出
            word_output/ ...   兼容各 save_* 脚本的既有子目录
            uploads/           用户上传的附件
        sessions/{session_id}/artifacts/   ← v1 老布局，读取/同名覆盖兼容（不新增）

## 为什么改

v1 把产出塞在 sessions/{sid}/artifacts 下，名字叫“会话抽屉”，用户看不见
“工作区”这层；HTML 应用和它的 css/js 也被拆在 text_output 不同子目录里。
v2 把每个会话对应的工作区直接放在用户目录下（workspaces/{sid}），应用统一进
apps/{app}/，页面用相对路径引用同目录资源即可。

产出文件不迁移：扫描时同时看 workspaces/{sid} 和 sessions/{sid}/artifacts，
历史会话的产出仍然可见、可预览；save_text 遇到旧目录的同名文件会原地覆盖，
避免“改一下”变成新建一份。

**上传文件要迁移**：两代旧布局（sessions/{sid}/uploads、uploads/{sid}）都在工作区
外面，沙箱/终端/list_workspace_files 看不见。首次上传或对话时把它们搬进
workspaces/{sid}/uploads，模型才能用相对路径 uploads/xxx.png 访问。

## 安全

session_id 必须过白名单校验：它会被拼进沙箱子进程的路径，
不校验就等于给了 `../../` 越权写入的口子。
"""

import json
import os
import re
import shutil
from datetime import datetime

# 与 upload.py 的 _SESSION_ID_RE 同口径：真实会话 id 是 uuid4，不含分隔符。
_SID_RE = re.compile(r"^[A-Za-z0-9\-]{1,64}$")


def valid_session_id(session_id) -> bool:
    return bool(session_id) and bool(_SID_RE.fullmatch(str(session_id)))


def session_dir(project_root: str, owner: str, session_id: str) -> str:
    """v1 会话抽屉根：document_output/{owner}/sessions/{sid}（只读兼容）。"""
    return os.path.join(project_root, "document_output", str(owner), "sessions", str(session_id))


def artifacts_dir(project_root: str, owner: str, session_id: str) -> str:
    """v1 产出目录：会话抽屉/artifacts（只读兼容）。"""
    return os.path.join(session_dir(project_root, owner, session_id), "artifacts")


def legacy_uploads_dirs(project_root: str, owner: str, session_id: str) -> list:
    """历史上传目录（只读兼容 + 迁移来源）。

    两代旧布局：
      - sessions/{sid}/uploads/    （v1 会话抽屉）
      - uploads/{sid}/             （更早的扁平结构）
    """
    return [
        os.path.join(session_dir(project_root, owner, session_id), "uploads"),
        os.path.join(project_root, "document_output", str(owner), "uploads", str(session_id)),
    ]


def uploads_dir(project_root: str, owner: str, session_id: str) -> str:
    """上传目录（v2）：会话工作区内，和 apps/files 同级。

    放进工作区是**有意为之**：沙箱、终端、list_workspace_files 都只看工作区，
    上传文件放在外面时模型既列不到、也读不到，只能猜绝对路径或用宿主终端
    绕（还会每次都触发审批）。
    """
    return os.path.join(workspace_dir(project_root, owner, session_id), "uploads")


def artifacts_rel(owner: str, session_id: str) -> str:
    """v1 产出路径（相对项目根），仅用于兼容旧调用。"""
    return os.path.join("document_output", str(owner), "sessions", str(session_id), "artifacts")


def uploads_rel(owner: str, session_id: str) -> str:
    """工作区相对的上传目录：document_output/{owner}/workspaces/{sid}/uploads。"""
    return os.path.join(workspace_rel(owner, session_id), "uploads")


def migrate_legacy_uploads(project_root: str, owner: str, session_id: str) -> str:
    """把历史会话的上传文件搬进工作区 uploads/，返回目标目录。

    为什么迁移而不是只读兼容：新上传必须落工作区（否则模型仍然找不到），
    而同一个会话里新旧两处并存会让「本轮上传了哪张图」判断分裂。搬移是幂等的：
    目标已存在同名文件就跳过，源目录空了才删。
    """
    if not valid_session_id(session_id):
        return ""
    target = uploads_dir(project_root, owner, session_id)
    for src in legacy_uploads_dirs(project_root, owner, session_id):
        if not os.path.isdir(src) or os.path.realpath(src) == os.path.realpath(target):
            continue
        try:
            os.makedirs(target, exist_ok=True)
        except OSError:
            continue
        for name in os.listdir(src):
            sp = os.path.join(src, name)
            if not os.path.isfile(sp) or name.startswith("."):
                continue
            dp = os.path.join(target, name)
            if os.path.exists(dp):
                continue
            try:
                shutil.move(sp, dp)
            except Exception:
                try:
                    shutil.copy2(sp, dp)
                    os.unlink(sp)
                except Exception:
                    continue
        try:
            os.rmdir(src)
        except OSError:
            pass
    return target


def ensure_uploads_dir(project_root: str, owner: str, session_id: str) -> str:
    """确保工作区上传目录存在，并顺带迁移历史文件。"""
    if not valid_session_id(session_id):
        return ""
    ensure_workspace(project_root, owner, session_id)
    target = uploads_dir(project_root, owner, session_id)
    try:
        os.makedirs(target, exist_ok=True)
    except OSError:
        return target
    migrate_legacy_uploads(project_root, owner, session_id)
    return target


def existing_uploads_dir(project_root: str, owner: str, session_id: str) -> str:
    """只读场景：优先工作区，其次两代旧目录；都不存在时返回工作区路径。"""
    target = uploads_dir(project_root, owner, session_id)
    if os.path.isdir(target):
        return target
    for legacy in legacy_uploads_dirs(project_root, owner, session_id):
        if os.path.isdir(legacy):
            return legacy
    return target


# ===== v2 工作区 =====

def workspace_rel(owner: str, session_id: str) -> str:
    """工作区路径（相对项目根）：document_output/{owner}/workspaces/{sid}。"""
    return os.path.join("document_output", str(owner), "workspaces", str(session_id))


def workspace_dir(project_root: str, owner: str, session_id: str) -> str:
    return os.path.join(project_root, workspace_rel(owner, session_id))


def ensure_workspace(project_root: str, owner: str, session_id: str, name: str = "") -> str:
    """确保会话对应的工作区存在；返回绝对路径（无效 sid 返回空串）。"""
    if not valid_session_id(session_id):
        return ""
    root = workspace_dir(project_root, owner, session_id)
    os.makedirs(os.path.join(root, "apps"), exist_ok=True)
    os.makedirs(os.path.join(root, "files"), exist_ok=True)
    meta = os.path.join(root, "workspace.json")
    if not os.path.isfile(meta):
        try:
            with open(meta, "w", encoding="utf-8") as f:
                json.dump({
                    "id": str(session_id),
                    # 兼容旧读取方；新代码以 workspace_id 为准
                    "workspace_id": str(session_id),
                    "session_id": str(session_id),
                    "name": name or "未命名工作区",
                    "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    return root


def link_session_workspace(project_root: str, owner: str, session_id: str,
                           workspace_id: str = "", name: str = "") -> str:
    """让 session 的工作区路径指向独立 workspace。

    首会话/存量会话的 workspace_id == session_id，直接是真目录；共享工作区的
    新 session 用 ``workspaces/{session_id} -> workspaces/{workspace_id}`` 的
    符号链接。这样沙箱、终端、文件 API 暂时都不用改路径参数，删除 session 时
    只摘链接，不会动共享目录。

    返回 session 工作区路径（可能是链接）。
    """
    sid = str(session_id or "")
    wid = str(workspace_id or sid)
    if not valid_session_id(sid) or not valid_session_id(wid):
        return ""
    target = ensure_workspace(project_root, owner, wid, name)
    alias = workspace_dir(project_root, owner, sid)
    if sid == wid:
        return target
    # 别名已经存在且指向同一目标：幂等
    if os.path.islink(alias):
        try:
            if os.path.realpath(alias) == os.path.realpath(target):
                return alias
        except OSError:
            pass
    if os.path.exists(alias) and not os.path.islink(alias):
        # 旧代码可能已经建了同名真实目录；不能覆盖用户文件。
        return alias
    try:
        os.makedirs(os.path.dirname(alias), exist_ok=True)
        if os.path.lexists(alias):
            os.unlink(alias)
        os.symlink(target, alias, target_is_directory=True)
    except OSError:
        # 不支持符号链接的环境退化为独立目录（至少不丢功能，但不再共享）
        return ensure_workspace(project_root, owner, sid, name)
    return alias


def workspace_exists(project_root: str, owner: str, session_id: str) -> bool:
    return bool(valid_session_id(session_id)) and os.path.isdir(
        workspace_dir(project_root, owner, session_id))


def _session_scan_roots(root: str, session_id: str):
    """会话产出的两个来源：v2 工作区优先，v1 artifacts 兼容。"""
    return [
        os.path.join(root, "workspaces", str(session_id)),
        os.path.join(root, "sessions", str(session_id), "artifacts"),
    ]


def _walk_files(scan_root: str):
    if not os.path.isdir(scan_root):
        return
    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.startswith(".") or fn == "workspace.json":
                continue
            yield os.path.join(dirpath, fn)


def scoped_state(root: str, session_id: str = None) -> dict:
    """收集产出文件「路径 -> (mtime_ns, size)」。

    session_id 给了就扫该会话的工作区 + v1 artifacts；键是**相对用户根目录**
    （含 workspaces/{sid}/ 或 sessions/{sid}/artifacts/ 前缀），调用方据此拼
    document_output/{uid}/... 的完整路径。
    """
    result = {}
    if session_id and valid_session_id(session_id):
        for scan_root in _session_scan_roots(root, session_id):
            for full in _walk_files(scan_root):
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                result[os.path.relpath(full, root)] = (st.st_mtime_ns, st.st_size)
        return result
    if not os.path.isdir(root):
        return result
    for full in _walk_files(root):
        try:
            st = os.stat(full)
        except OSError:
            continue
        result[os.path.relpath(full, root)] = (st.st_mtime_ns, st.st_size)
    return result


def scoped_snapshot(root: str, session_id: str = None) -> set:
    """收集产出文件路径（相对用户根目录）。"""
    return set(scoped_state(root, session_id))
