import os
import re
import json
import html
import zipfile
import mimetypes
import csv as csv_mod
import io
from datetime import datetime
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from server.models import FileItem
from server.routes.auth import get_current_user

router = APIRouter(prefix="/api/files", tags=["files"])


def get_project_root():
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


OUTPUT_ROOT = "document_output"

# 允许「内联」（由浏览器直接渲染而非下载）的 MIME 白名单。
# 只放图片与 PDF：.html/.js/.svg/.xml 都在上传白名单里，一旦以 text/html 在同源下
# 渲染就是存储型 XSS（谁上传谁就能打管理员）。这些类型一律走 attachment 下载。
_INLINE_MIME_ALLOWED = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp",
    "image/x-icon", "image/vnd.microsoft.icon", "application/pdf",
    "audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/ogg",
    "audio/flac", "audio/aac", "audio/x-m4a",
    "video/mp4", "video/webm", "video/quicktime", "video/ogg",
}


def _get_user_display_name(public_id: str) -> str:
    from server.database import get_user_by_public_id
    user = get_user_by_public_id(public_id)
    if user:
        return user["username"]
    return public_id


def _is_artifact_path(full_path: str, project_root: str) -> bool:
    """判断文件是否位于会话的 artifacts 产出目录（模型生成），而非用户上传目录。

    路径形如 document_output/{uid}/sessions/{sid}/artifacts/<...>/<文件>。
    只有这类文件才允许同源交互渲染 HTML —— 上传目录的 HTML 若以 text/html
    同源打开就是存储型 XSS（上传者能用脚本借查看者的登录态调主站接口）。
    """
    # full_path 由调用方做了 realpath；这里项目根也要 realpath，否则路径含符号链接
    # （macOS 的 /var → /private/var）时 relpath 会算出 ../../.. 导致误判
    out_root = os.path.realpath(os.path.join(project_root, OUTPUT_ROOT))
    rel = os.path.relpath(full_path, out_root)
    parts = rel.split(os.sep)
    # v1：sessions/{sid}/artifacts/...；v2：workspaces/{sid}/(apps|files|...)/...
    if len(parts) >= 5 and parts[1] == "sessions" and parts[3] == "artifacts":
        return True
    # v2 工作区里的产出可以同源渲染；但 uploads/ 是用户上传，绝不能当产出
    # （上传 HTML 同源打开就是存储型 XSS，和 v1 uploads 同一条边界）
    # 相对 document_output 的路径带用户段：{uid}/workspaces/{sid}/...
    if len(parts) >= 4 and parts[1] == "workspaces":
        return parts[3] != "uploads"
    return False


def _check_file_access(full_path: str, project_root: str, user: dict) -> bool:
    """校验用户对文件的访问权限：仅允许访问自己 document_output/{uid}/ 下的文件。

    管理员拥有全局监管权限，可读/下装/操作 document_output 下任意用户目录的文件
    （仍受 project_root 与 document_output 边界约束，无法越出项目目录）。
    """
    full_path = os.path.realpath(full_path)
    # 必须带 os.sep：否则 ".../项目_backup/x" 这类同级前缀目录也会被判定为在项目内
    _root_real = os.path.realpath(project_root)
    if full_path != _root_real and not full_path.startswith(_root_real + os.sep):
        return False

    out_root = os.path.realpath(os.path.join(project_root, OUTPUT_ROOT))

    # 边界必须收紧到 document_output 本身，不能只到 project_root。
    # 否则 `path=data/users.db` 经 relpath 会变成 `../data/users.db`（3 段），
    # 恰好通过下面「至少两段」的判断，管理员分支直接放行 ——
    # 等于管理员能用 /api/files/download 下载整个数据库（密码哈希、所有用户的
    # 加密 Key、全部会话内容）与源码、.env。文件接口的边界本该只是产出目录。
    if full_path != out_root and not full_path.startswith(out_root + os.sep):
        return False

    rel = os.path.relpath(full_path, out_root)
    parts = rel.split(os.sep)
    # 必须位于某个用户子目录内（至少 user/sub/... 两段），禁止命中 document_output 根
    if len(parts) < 2:
        return False

    # 管理员：document_output 内任意用户文件均可访问（全局监管）
    if user.get("user_type") == "admin":
        return True

    try:
        file_user_id = parts[0]
    except Exception:
        return False
    return file_user_id == user["public_id"]


# 文件库类别标签：立即子目录名 -> 中文标签
LIBRARY_CATEGORY_LABELS = {
    "uploads": "上传文件",
    "word_output": "Word 文档",
    "excel_output": "Excel 表格",
    "pdf_output": "PDF 文档",
    "ppt_output": "PPT 演示",
    "csv_output": "CSV 文件",
    "image_output": "图片文件",
    "text_output": "文本文件",
    "apps": "应用",
    "files": "文件",
    "generated": "生成文件",
}

_LIBRARY_TEXT_EXTS = {
    '.txt', '.md', '.csv', '.json', '.xml', '.html', '.css', '.js', '.py',
    '.log', '.yaml', '.yml', '.ini', '.cfg', '.toml', '.sh', '.sql',
}


# 工作区里这些目录/文件属于「临时文件」：第三方依赖、构建产物、模型草稿。
# 平时不出现在文件库主列表里，但**必须能被看到和删除** —— 否则用户永远清不掉
# 这些垃圾（2026-12-08 反馈：有些垃圾文件删不掉，就是因为列表把它们过滤了）。
_JUNK_DIR_NAMES = {"vendor", "node_modules", "__pycache__", ".git", ".svn", ".hg",
                   ".scratch", "_skill_build", "tmp", ".cache", "dist", "build",
                   "tool_sandbox", ".venv", "venv"}
_JUNK_FILE_NAMES = {"workspace.json", "deps.json", ".gitignore", ".bash_history"}


def _is_junk_rel(parts, fn):
    if fn in _JUNK_FILE_NAMES or fn.startswith("."):
        return True
    return any(p.lower() in _JUNK_DIR_NAMES for p in parts[:-1])


def _recursive_list_library(user_id, project_root, include_junk=False):
    """递归扫描 document_output/{user_id}/ 下的文件。

    include_junk=True 时把「临时文件」（vendor / .scratch / deps.json / 隐藏文件等）
    也列出来并标 `junk: true`，供文件库的「临时文件」分组查看与清理。
    默认 False：主列表保持干净，行为与之前一致。
    """
    root = os.path.join(project_root, OUTPUT_ROOT, str(user_id))
    result = []
    if not os.path.isdir(root):
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if include_junk or not d.startswith(".")]
        for fn in filenames:
            if fn.startswith(".") and not include_junk:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            parts = rel.split(os.sep)
            if fn == "workspace.json" or fn == "deps.json":
                if not include_junk:
                    continue
            if "vendor" in parts and not include_junk:
                continue
            junk = _is_junk_rel(parts, fn)
            session_id = None
            workspace_id = None
            # v2 工作区：workspaces/{workspace_id}/(apps|files|...)/
            if len(parts) >= 3 and parts[0] == "workspaces":
                workspace_id = parts[1]
                session_id = parts[1]
                parts = parts[2:]
            # v1 会话抽屉：sessions/{sid}/artifacts/xxx_output/..
            # 上传目录：sessions/{sid}/uploads/..（不是 artifacts，不能一起切三层）
            elif len(parts) >= 3 and parts[0] == "sessions":
                session_id = parts[1]
                workspace_id = session_id
                if len(parts) >= 4 and parts[2] == "artifacts":
                    parts = parts[3:]
                else:
                    parts = parts[2:]
            top_dir = parts[0] if len(parts) > 1 else "其他"
            # 来源：uploads/ 下为用户上传，其余（word_output 等）为平台生成
            source = "upload" if top_dir == "uploads" else "generated"
            # 文件库只放平台产出；用户上传仍在会话气泡/附件接口里，不在这里重复列。
            if source == "upload":
                continue
            category = "临时文件" if junk else LIBRARY_CATEGORY_LABELS.get(top_dir, top_dir)
            ext = os.path.splitext(fn)[1].lower().lstrip(".")
            stat = os.stat(full)
            entry = {
                "name": fn,
                "path": os.path.join(OUTPUT_ROOT, str(user_id), rel),
                "size": stat.st_size,
                "ext": ext,
                "source": source,
                "category": category,
                "owner": str(user_id),
                "owner_name": _get_user_display_name(str(user_id)),
                "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "session_id": session_id,
                "workspace_id": workspace_id,
                "junk": junk,
            }
            if os.path.splitext(fn)[1].lower() in _LIBRARY_TEXT_EXTS:
                try:
                    with open(full, "r", encoding="utf-8") as f:
                        entry["content_preview"] = f.read(300)
                except Exception:
                    entry["content_preview"] = ""
            result.append(entry)
    result.sort(key=lambda x: x["mtime"], reverse=True)
    return result


TYPE_LABELS = {
    "word_output": "Word 文档",
    "excel_output": "Excel 表格",
    "pdf_output": "PDF 文档",
    "ppt_output": "PPT 演示",
    "csv_output": "CSV 文件",
    "image_output": "图片文件",
}


@router.get("", response_model=list[FileItem])
def list_files(request: Request):
    user = get_current_user(request)
    project_root = get_project_root()
    output_root = os.path.join(project_root, OUTPUT_ROOT)
    result = []

    if not os.path.isdir(output_root):
        return result

    for entry in sorted(os.listdir(output_root)):
        entry_path = os.path.join(output_root, entry)
        if not os.path.isdir(entry_path) or entry.startswith("."):
            continue

        dir_user_id = entry

        # 普通用户仅看自己；管理员可查看所有用户的文件目录（全局监管）
        if user.get("user_type") != "admin" and dir_user_id != user["public_id"]:
            continue

        user_label = _get_user_display_name(dir_user_id)

        type_dirs = []
        for sub_entry in sorted(os.listdir(entry_path)):
            sub_path = os.path.join(entry_path, sub_entry)
            if not os.path.isdir(sub_path) or sub_entry.startswith("."):
                continue

            children = []
            for fname in sorted(os.listdir(sub_path)):
                fpath = os.path.join(sub_path, fname)
                if os.path.isfile(fpath) and not fname.startswith("."):
                    children.append(FileItem(
                        name=fname,
                        path=os.path.join(OUTPUT_ROOT, entry, sub_entry, fname),
                        type="file",
                        size=os.path.getsize(fpath),
                    ))

            if not children:
                continue

            display_name = TYPE_LABELS.get(sub_entry, sub_entry)
            type_dirs.append(FileItem(
                name=display_name,
                path=os.path.join(OUTPUT_ROOT, entry, sub_entry),
                type="directory",
                size=0,
                children=children,
            ))

        if not type_dirs:
            continue

        result.append(FileItem(
            name=user_label,
            path=os.path.join(OUTPUT_ROOT, entry),
            type="directory",
            size=0,
            children=type_dirs,
        ))

    return result


@router.get("/library")
def list_library(request: Request, search: str = Query(""), session_id: str = Query(""),
                 workspace_id: str = Query(""), include_junk: bool = Query(False)):
    """列出用户的统一文件库（合并生成文件与上传文件），支持模糊搜索。

    普通用户仅返回自己的文件；管理员返回所有用户的文件（全局监管），
    每个文件额外携带 owner / owner_name 字段用于区分归属。

    模糊匹配规则：查询词按空格拆分为多个关键词，文件名、内容摘要、文档类型、
    扩展名、来源（上传/生成）中全部命中即视为匹配（不区分大小写、支持中英文子串）。
    """
    user = get_current_user(request)
    project_root = get_project_root()

    if user.get("user_type") == "admin":
        # 管理员：扫描 document_output 下全部用户目录
        files = []
        root = os.path.join(project_root, OUTPUT_ROOT)
        if os.path.isdir(root):
            for d in sorted(os.listdir(root)):
                dp = os.path.join(root, d)
                if not os.path.isdir(dp) or d.startswith("."):
                    continue
                files.extend(_recursive_list_library(d, project_root, include_junk))
    else:
        files = _recursive_list_library(user["public_id"], project_root, include_junk)
    if workspace_id:
        files = [f for f in files if f.get("workspace_id") == workspace_id]
    elif session_id:
        files = [f for f in files if f.get("session_id") == session_id]
    if search and search.strip():
        tokens = [t for t in search.strip().lower().split() if t]
        if tokens:
            def _match(f):
                haystack = " ".join([
                    f.get("name", ""),
                    f.get("content_preview", ""),
                    f.get("category", ""),
                    f.get("ext", ""),
                    "上传" if f.get("source") == "upload" else "生成",
                ]).lower()
                return all(tok in haystack for tok in tokens)
            files = [f for f in files if _match(f)]

    _annotate_library_groups(files)
    return {
        "files": files,
        "count": len(files),
    }


def _annotate_library_groups(files: list):
    """给每个文件补 workspace_name / session_title，供文件库按工作区/会话分组显示。

    只按 owner 查一次库再复用；查不到（用户被删）就留空，前端退回显示 id。
    """
    from server.database import get_user_by_public_id, list_sessions
    cache = {}
    for f in files or []:
        owner = f.get("owner") or ""
        maps = cache.get(owner)
        if maps is None:
            maps = {"ws": {}, "sess": {}}
            try:
                u = get_user_by_public_id(owner)
                if u:
                    for sess in list_sessions(u["db_id"]):
                        wid = sess.get("workspace_id") or sess["id"]
                        maps["sess"][sess["id"]] = sess.get("title") or ""
                        if sess.get("workspace_name"):
                            maps["ws"][wid] = sess["workspace_name"]
            except Exception:
                pass
            cache[owner] = maps
        wid = f.get("workspace_id") or ""
        sid = f.get("session_id") or ""
        f["workspace_name"] = maps["ws"].get(wid) or maps["sess"].get(wid) or ""
        f["session_title"] = maps["sess"].get(sid) or ""
    return files


@router.post("/rename")
def rename_file(request: Request, body: dict):
    """在用户文件库内重命名文件（仅限同目录内，带访问校验与字符白名单）。"""
    user = get_current_user(request)
    project_root = get_project_root()

    path = (body.get("path") or "").strip()
    new_name = (body.get("new_name") or "").strip()
    if not path or not new_name:
        raise HTTPException(status_code=400, detail="路径与新文件名均不能为空")

    full = os.path.realpath(os.path.join(project_root, path))
    out_root = os.path.realpath(os.path.join(project_root, OUTPUT_ROOT))
    if not full.startswith(out_root):
        raise HTTPException(status_code=403, detail="禁止访问项目外文件")
    if not _check_file_access(full, project_root, user):
        raise HTTPException(status_code=403, detail="无权操作此文件")
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="文件不存在")

    # 仅允许同目录内重命名，且文件名做白名单净化
    new_name = os.path.basename(new_name)
    if not re.match(r"^[\w.\- ()（）]+$", new_name):
        raise HTTPException(status_code=400, detail="文件名含非法字符")
    if new_name == os.path.basename(full):
        return {"success": True, "new_path": path, "new_name": new_name}

    new_full = os.path.join(os.path.dirname(full), new_name)
    if os.path.exists(new_full):
        raise HTTPException(status_code=400, detail="同名文件已存在")
    os.rename(full, new_full)
    new_path = os.path.relpath(new_full, project_root)
    return {"success": True, "new_path": new_path, "new_name": new_name}


@router.get("/download")
def download_file(path: str = Query(...), inline: bool = Query(False), request: Request = None):
    user = get_current_user(request) if request else None
    project_root = get_project_root()
    full_path = os.path.join(project_root, path)

    full_path = os.path.realpath(full_path)
    _root_real = os.path.realpath(project_root)
    if full_path != _root_real and not full_path.startswith(_root_real + os.sep):
        raise HTTPException(status_code=403, detail="禁止访问项目外的文件")

    # request 存在却解析不出用户 = 令牌无效/用户已删除，必须 401，不能跳过归属校验
    if request is not None and user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if user and not _check_file_access(full_path, project_root, user):
        raise HTTPException(status_code=403, detail="无权访问此文件")

    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type, _ = mimetypes.guess_type(full_path)
    if media_type is None:
        media_type = "application/octet-stream"

    # 内联（浏览器直接渲染）只对图片与 PDF 开放。
    # 其余类型（.html/.js/.svg/.xml 都在上传白名单里）若以 text/html 同源渲染，
    # 等同于存储型 XSS——普通用户上传一个文件，管理员点预览即被接管。
    if inline and media_type in _INLINE_MIME_ALLOWED:
        resp = FileResponse(full_path, media_type=media_type)
        _safe_name = os.path.basename(full_path).replace('"', "").replace("\r", "").replace("\n", "")
        resp.headers["Content-Disposition"] = f'inline; filename="{_safe_name}"'
        return resp

    return FileResponse(
        full_path,
        media_type=media_type,
        filename=os.path.basename(full_path),
    )


_PRUNE_STOP_DIRS = {"document_output", "workspaces", "sessions"}


def _prune_empty_dirs(file_path: str):
    """删文件后把变空的父目录一并收掉（到工作区/会话根为止）。

    只删文件不删目录的话，`.scratch/nd/`、`files/` 这类空壳会一直留着，
    工作区看起来还是「有垃圾」；但工作区根、会话根与 document_output 本身
    永远保留，避免把结构删掉。
    """
    root = os.path.realpath(os.path.join(get_project_root(), OUTPUT_ROOT))
    cur = os.path.dirname(os.path.realpath(file_path))
    while cur.startswith(root + os.sep):
        if os.path.basename(os.path.dirname(cur)) in _PRUNE_STOP_DIRS:
            break
        try:
            if os.listdir(cur):
                break
            os.rmdir(cur)
        except OSError:
            break
        cur = os.path.dirname(cur)


def _resolve_deletable(path: str, user: dict, project_root: str) -> str:
    """把请求里的 path 解析成可删的真实路径；不合法直接抛 HTTPException。"""
    if not path:
        raise HTTPException(status_code=400, detail="路径不能为空")
    full_path = os.path.realpath(os.path.join(project_root, path))
    root_real = os.path.realpath(project_root)
    if full_path != root_real and not full_path.startswith(root_real + os.sep):
        raise HTTPException(status_code=403, detail="禁止删除项目外的文件")
    if user and not _check_file_access(full_path, project_root, user):
        raise HTTPException(status_code=403, detail="无权删除此文件")
    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    return full_path


@router.delete("")
def delete_file(path: str = Query(...), request: Request = None):
    user = get_current_user(request) if request else None
    project_root = get_project_root()
    full_path = os.path.join(project_root, path)

    full_path = os.path.realpath(full_path)
    _root_real = os.path.realpath(project_root)
    if full_path != _root_real and not full_path.startswith(_root_real + os.sep):
        raise HTTPException(status_code=403, detail="禁止删除项目外的文件")

    if request is not None and user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if user and not _check_file_access(full_path, project_root, user):
        raise HTTPException(status_code=403, detail="无权删除此文件")

    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="文件不存在")

    os.remove(full_path)
    _prune_empty_dirs(full_path)
    return {"success": True, "message": f"文件 '{os.path.basename(full_path)}' 已删除"}


@router.post("/delete-batch")
def delete_files_batch(request: Request, body: dict):
    """批量删除文件（文件库多选 / 一次清掉整个「临时文件」分组）。

    逐个校验、逐个删，单条失败不影响其它条；返回成功的路径与失败原因，
    前端据此刷新并提示。上限 500 条，避免一次请求删太久。
    """
    user = get_current_user(request)
    project_root = get_project_root()
    paths = body.get("paths") if isinstance(body, dict) else None
    if not isinstance(paths, list) or not paths:
        raise HTTPException(status_code=400, detail="没有要删除的文件")
    if len(paths) > 500:
        raise HTTPException(status_code=400, detail="一次最多删除 500 个文件")

    deleted, failed = [], []
    for raw in paths:
        try:
            full = _resolve_deletable(str(raw or ""), user, project_root)
            os.remove(full)
            _prune_empty_dirs(full)
            deleted.append(raw)
        except HTTPException as e:
            failed.append({"path": raw, "reason": e.detail})
        except OSError as e:
            failed.append({"path": raw, "reason": f"删除失败：{e.strerror or e}"})
    return {"deleted": deleted, "failed": failed,
            "message": f"已删除 {len(deleted)} 个文件" + (f"，{len(failed)} 个失败" if failed else "")}


# ===== 预览格式解析辅助函数 =====

def _extract_docx_text(full_path: str, max_chars: int = 15000) -> str:
    """从 docx 文件（ZIP 格式）中提取纯文本内容。"""
    try:
        with zipfile.ZipFile(full_path, 'r') as z:
            xml_path = 'word/document.xml'
            if xml_path not in z.namelist():
                return "[无法读取文档内容]"
            content = z.read(xml_path).decode('utf-8', errors='ignore')
        import xml.etree.ElementTree as ET
        root = ET.fromstring(content)
        ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
        paragraphs = root.findall('.//w:p', ns)
        texts = []
        for p in paragraphs:
            runs = p.findall('.//w:t', ns)
            line = ''.join(r.text or '' for r in runs)
            texts.append(line)
        result = '\n'.join(texts)
        if len(result) > max_chars:
            result = result[:max_chars] + '\n\n... (内容已截断，共 {} 字符)'.format(len(result))
        return result
    except Exception as e:
        return "[文档解析失败: {}]".format(str(e)[:100])


def _render_csv_table(full_path: str, max_rows: int = 200) -> dict:
    """将 CSV 文件渲染为 HTML 表格数据返回。"""
    try:
        with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
            reader = csv_mod.reader(f)
            rows = list(reader)
        if not rows:
            return {"type": "csv_table", "html": "<p style='color:#999'>空文件</p>",
                    "filename": os.path.basename(full_path), "rows": 0, "cols": 0}
        headers = rows[0]
        data_rows = rows[1:max_rows+1]
        truncated = len(rows) - 1 > max_rows
        # 单元格原样拼进 HTML 会造成存储型 XSS：CSV 里写一个
        # <img src=x onerror=...> 单元格，管理员点预览即在应用源内执行。
        th_html = ''.join('<th>{}</th>'.format(html.escape(str(h), quote=True)) for h in headers)
        trs = []
        for r in data_rows:
            tds = ''.join('<td>{}</td>'.format(html.escape(str(c), quote=True)) for c in r)
            trs.append('<tr>{}</tr>'.format(tds))
        table_html = (
            "<table class='preview-csv-table' style='width:100%;border-collapse:collapse;font-size:13px;'>"
            "<thead><tr>{}</tr></thead>"
            "<tbody>{}</tbody></table>"
        ).format(th_html, ''.join(trs))
        if truncated:
            table_html += '<p style="color:#999;font-size:12px;margin-top:8px;">仅显示前 {} 行，共 {} 行数据</p>'.format(max_rows, len(rows)-1)
        return {
            "type": "csv_table",
            "html": table_html,
            "filename": os.path.basename(full_path),
            "rows": len(rows) - 1,
            "cols": len(headers),
        }
    except Exception as e:
        return {"type": "text", "content": "[CSV 解析失败: {}]".format(e),
                "filename": os.path.basename(full_path)}


@router.get("/artifact/{rel_path:path}")
def artifact_file(rel_path: str, request: Request = None):
    """同源提供会话产物文件，供模型生成的 HTML 页面内联渲染与相对路径加载资源。

    与 /download 的区别：这里对产物目录下的 HTML/JS/CSS/SVG 也返回内联内容，
    让页面里的脚本能运行、能访问主站接口；但边界收紧到 artifacts 产出目录 ——
    上传的文件永远走 /download，不会被当脚本同源执行。
    """
    user = get_current_user(request) if request else None
    project_root = get_project_root()
    full_path = os.path.realpath(os.path.join(project_root, rel_path))

    _root_real = os.path.realpath(project_root)
    if full_path != _root_real and not full_path.startswith(_root_real + os.sep):
        raise HTTPException(status_code=403, detail="禁止访问项目外的文件")
    if request is not None and user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if user and not _check_file_access(full_path, project_root, user):
        raise HTTPException(status_code=403, detail="无权访问此文件")
    if not _is_artifact_path(full_path, project_root):
        raise HTTPException(status_code=403, detail="仅产物文件可内联渲染")
    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type, _ = mimetypes.guess_type(full_path)
    if media_type is None:
        media_type = "application/octet-stream"
    # 不指定 filename 参数就不会带 Content-Disposition: attachment，浏览器按 MIME 内联渲染
    return FileResponse(full_path, media_type=media_type)


def _extract_pptx_slides(full_path):
    """用 python-pptx 提取每页文字，供预览坞渲染；不生成缩略图。"""
    try:
        from pptx import Presentation
        prs = Presentation(full_path)
        slides = []
        for idx, slide in enumerate(prs.slides, 1):
            title = ""
            parts = []
            for shape in slide.shapes:
                text = ""
                if getattr(shape, "has_text_frame", False):
                    text = "\n".join(p.text for p in shape.text_frame.paragraphs if p.text)
                elif getattr(shape, "has_table", False):
                    rows = []
                    for row in shape.table.rows:
                        rows.append("\t".join(c.text for c in row.cells))
                    text = "\n".join(rows)
                if not text.strip():
                    continue
                if not title and getattr(shape, "is_placeholder", False):
                    title = text.strip().split("\n")[0]
                parts.append(text)
            if not title:
                title = f"第 {idx} 页"
            slides.append({"title": title, "text": "\n".join(parts)[:8000]})
        return {"type": "pptx_slides", "filename": os.path.basename(full_path),
                "slides": slides[:80], "total": len(slides)}
    except Exception as e:
        return {"type": "unsupported", "filename": os.path.basename(full_path),
                "hint": f"PPT 解析失败：{e}"}


def _extract_xlsx_sheets(full_path):
    """用 openpyxl 渲染每个 sheet 的前 40 行 × 20 列，供前端表格预览。"""
    try:
        from openpyxl import load_workbook
        wb = load_workbook(full_path, read_only=True, data_only=True)
        sheets = []
        for ws in wb.worksheets[:8]:
            rows = []
            for row in ws.iter_rows(min_row=1, max_row=40, max_col=20, values_only=True):
                rows.append(["" if v is None else str(v) for v in row])
            sheets.append({"name": ws.title, "rows": rows,
                           "total_rows": ws.max_row or 0, "total_cols": ws.max_column or 0})
        wb.close()
        return {"type": "xlsx_sheets", "filename": os.path.basename(full_path),
                "sheets": sheets}
    except Exception:
        # 老格式/损坏文件退回共享字符串摘要
        try:
            with zipfile.ZipFile(full_path, 'r') as z:
                ss_path = 'xl/sharedStrings.xml'
                if ss_path in z.namelist():
                    xml_content = z.read(ss_path).decode('utf-8', errors='ignore')
                    import xml.etree.ElementTree as ET
                    root = ET.fromstring(xml_content)
                    ns = {'main': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
                    strings = [si.text or '' for si in root.findall('.//main:t', ns)]
                    preview = ' | '.join(strings[:100])
                    return {"type": "xlsx_preview", "content": preview,
                            "filename": os.path.basename(full_path)}
        except Exception:
            pass
        return {"type": "unsupported", "filename": os.path.basename(full_path),
                "hint": "Excel 解析失败，可下载后用 Excel/WPS 打开"}


def _extract_zip_entries(full_path):
    try:
        with zipfile.ZipFile(full_path, 'r') as z:
            entries = []
            for info in z.infolist()[:200]:
                entries.append({"name": info.filename, "size": info.file_size,
                                "dir": info.is_dir()})
            return {"type": "archive", "filename": os.path.basename(full_path),
                    "entries": entries, "total": len(z.infolist())}
    except Exception as e:
        return {"type": "unsupported", "filename": os.path.basename(full_path),
                "hint": f"压缩包解析失败：{e}"}


def _resolve_workspace_alias(full_path: str) -> str:
    """旧产出卡片可能记的是 workspaces/{session_id} 别名；别名被摘掉后回落到
    canonical workspace 目录。先按会话表映射，会话已删则按同一相对路径在
    该用户的 workspaces/* 下找唯一匹配（同名多份时不猜）。"""
    try:
        out_root = os.path.realpath(os.path.join(get_project_root(), OUTPUT_ROOT))
        rel = os.path.relpath(os.path.realpath(full_path), out_root)
        parts = rel.split(os.sep)
        if len(parts) < 4 or parts[1] != "workspaces":
            return ""
        public_id, sid = parts[0], parts[2]
        suffix = parts[3:]
        # 1) 会话还在：直接映射到它挂载的 workspace
        try:
            from server.database import _get_connection
            row = _get_connection().execute(
                "SELECT workspace_id FROM sessions WHERE id=?", (sid,)).fetchone()
        except Exception:
            row = None
        if row and row["workspace_id"] and str(row["workspace_id"]) != sid:
            candidate = os.path.join(out_root, public_id, "workspaces",
                                     str(row["workspace_id"]), *suffix)
            if os.path.isfile(candidate):
                return candidate
        # 2) 会话已删：在该用户的 workspaces/* 下找唯一同名同相对路径
        ws_root = os.path.join(out_root, public_id, "workspaces")
        if not os.path.isdir(ws_root):
            return ""
        hits = []
        for d in os.listdir(ws_root):
            candidate = os.path.join(ws_root, d, *suffix)
            if os.path.isfile(candidate):
                hits.append(candidate)
        return hits[0] if len(hits) == 1 else ""
    except Exception:
        return ""


@router.get("/preview")
def preview_file(path: str = Query(...), request: Request = None):
    user = get_current_user(request) if request else None
    project_root = get_project_root()
    full_path = os.path.join(project_root, path)

    full_path = os.path.realpath(full_path)
    _root_real = os.path.realpath(project_root)
    if full_path != _root_real and not full_path.startswith(_root_real + os.sep):
        raise HTTPException(status_code=403, detail="禁止访问项目外的文件")

    if request is not None and user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if user and not _check_file_access(full_path, project_root, user):
        raise HTTPException(status_code=403, detail="无权操作此文件")

    if not os.path.isfile(full_path):
        # 兼容历史卡片：workspaces/{sid} 别名被摘掉、但文件还在共享工作区
        alt = _resolve_workspace_alias(full_path)
        if alt:
            full_path = alt
    if not os.path.isfile(full_path):
        raise HTTPException(status_code=404, detail="文件不存在或已被清理")

    ext = os.path.splitext(full_path)[1].lower()
    basename = os.path.basename(full_path)

    # ---- 文本类（直接读取，扩展支持更多编程语言） ----
    text_extensions = {'.txt', '.md', '.json', '.xml', '.html', '.css', '.js', '.py',
                       '.log', '.yaml', '.yml', '.ini', '.cfg', '.toml', '.sh', '.sql',
                       '.ts', '.jsx', '.tsx', '.vue', '.java', '.c', '.cpp', '.h', '.go',
                       '.rs', '.rb', '.php', '.swift', '.kt', '.scala', '.r', '.m'}
    image_extensions = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.svg', '.webp', '.ico'}

    # CSV 单独处理：渲染为表格
    if ext == '.csv':
        return _render_csv_table(full_path)

    # 模型产出的 HTML：同源 iframe 交互渲染（脚本可跑、可访问主站接口）。
    # 仅限 artifacts 产出目录；上传目录的 HTML 落入下方 text 分支只显示源码，
    # 绝不以 text/html 同源打开，否则等于给上传者一个打管理员的存储型 XSS。
    if ext in ('.html', '.htm') and _is_artifact_path(full_path, project_root):
        return {"type": "html_interactive", "filename": basename, "path": path}

    if ext in text_extensions:
        try:
            with open(full_path, 'r', encoding='utf-8') as f:
                content = f.read()
            if len(content) > 50000:
                content = content[:50000] + '\n\n... (文件过大，已截断，共 {} 字符)'.format(len(content))
            return {"type": "text", "content": content, "filename": basename}
        except Exception:
            return {"type": "unsupported", "filename": basename, "hint": "无法读取文本内容"}

    # SVG 可以携带脚本，不能让 /download?inline 直接以 image/svg+xml 同源打开；
    # 预览按源码展示，需要图形时下载后自行打开。
    if ext == '.svg':
        try:
            with open(full_path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read(50000)
            return {"type": "text", "content": content, "filename": basename}
        except Exception:
            return {"type": "unsupported", "filename": basename, "hint": "SVG 读取失败"}

    if ext in image_extensions:
        return {"type": "image", "path": path, "filename": basename}

    # docx / xlsx / pptx：前端用本地组件渲染；这里保留服务端文本/表格摘要，
    # 组件加载失败或文件损坏时仍能看到内容，不会只剩一个下载按钮。
    if ext == '.docx':
        text = _extract_docx_text(full_path)
        return {"type": "docx", "path": path, "filename": basename,
                "fallback_text": text}

    if ext == '.xlsx':
        fallback = _extract_xlsx_sheets(full_path)
        return {"type": "xlsx", "path": path, "filename": basename,
                "fallback_sheets": fallback.get("sheets") or [],
                "fallback_hint": fallback.get("hint") or ""}

    if ext == '.pdf':
        return {"type": "pdf", "path": path, "filename": basename}

    if ext == '.pptx':
        fallback = _extract_pptx_slides(full_path)
        return {"type": "pptx", "path": path, "filename": basename,
                "fallback_slides": fallback.get("slides") or [],
                "fallback_hint": fallback.get("hint") or ""}

    if ext in ('.zip',):
        return _extract_zip_entries(full_path)

    audio_ext = {'.mp3', '.wav', '.m4a', '.ogg', '.flac', '.aac'}
    video_ext = {'.mp4', '.webm', '.mov', '.ogv'}
    if ext in audio_ext or ext in video_ext:
        return {"type": "media", "kind": "audio" if ext in audio_ext else "video",
                "path": path, "filename": basename}

    return {"type": "unsupported", "filename": basename,
            "hint": "暂不支持 .{} 格式的在线预览，可下载后用对应软件打开".format(ext)}
