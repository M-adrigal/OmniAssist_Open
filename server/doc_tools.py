"""文档读取 / 技能文件直连工具。

## 为什么需要这组工具（2026-12-08）

- 上传的 docx/xlsx/pdf 正文只在「上传当轮」注入；历史轮次标记为「内容未注入」，
  而模型**没有工具能按需读取它**。结果：用户问「按我传的那份文件写」，模型看不见
  正文又不敢承认，就凭记忆编（实测编出了五个业务赛道和一个注册资本门槛）。
- 改技能脚本时模型只能 `terminal_run` 一条条 `ls` / `pwd` / `sed` / `grep` 探查
  目录，每一次都是一轮完整模型调用（3–9 秒），一个 25 次调用的任务里 15 次
  花在摸环境上。

这组工具把「读上传文档」和「技能目录读写」做成直连调用，一次拿到结果。
"""
import os
import re

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_MAX_READ_CHARS = 6000
_MAX_SKILL_FILE_BYTES = 200 * 1024
_MAX_SKILL_READ_CHARS = 12000
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_SKILL_FILE_EXTS = {".py", ".md", ".txt", ".json", ".yaml", ".yml", ".sh", ".csv"}


def _workspace(public_id, session_id):
    from agent.session_files import workspace_dir
    return workspace_dir(_PROJECT_ROOT, str(public_id), str(session_id))


def _safe_join(base, rel):
    """把相对路径拼到 base 下，越界返回 None。"""
    rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not rel or "/../" in f"/{rel}/" or rel.startswith("../"):
        return None
    full = os.path.realpath(os.path.join(base, rel))
    base_real = os.path.realpath(base)
    if full != base_real and not full.startswith(base_real + os.sep):
        return None
    return full


def read_uploaded_document_tool(path="", offset=0, max_chars=_MAX_READ_CHARS,
                                _public_id=None, _session_id=None):
    """读取会话工作区里的文档正文（docx / xlsx / pdf / pptx / txt / csv）。

    分页：返回 `next_offset`，传回 `offset` 继续读。
    """
    if not _public_id or not _session_id:
        return {"error": "缺少用户或会话身份"}
    ws = _workspace(_public_id, _session_id)
    full = _safe_join(ws, path)
    if not full:
        return {"error": f"路径不合法：{path}（只能读本会话工作区内的文件，如 uploads/xxx.docx）"}
    if not os.path.isfile(full):
        return {"error": f"文件不存在：{path}。用 list_workspace_files 查看工作区里实际有哪些文件。"}

    ext = os.path.splitext(full)[1].lower()
    if ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}:
        return {"error": "这是图片，不能按文本读取；需要 OCR/看图请让用户重新发送该图片。"}

    try:
        from agent.file_parser import parse_file
        parsed = parse_file(full)
    except Exception as e:
        return {"error": f"解析失败：{e}"}

    text = str(parsed.get("full_content") or parsed.get("content") or "")
    total = len(text)
    if not text.strip():
        return {"error": f"没有解析出正文：{path}（可能是扫描件/加密文档）",
                "file_type": parsed.get("file_type"), "total_chars": 0}

    try:
        offset = max(0, int(offset or 0))
    except Exception:
        offset = 0
    try:
        max_chars = max(500, min(int(max_chars or _MAX_READ_CHARS), 20000))
    except Exception:
        max_chars = _MAX_READ_CHARS

    chunk = text[offset:offset + max_chars]
    nxt = offset + len(chunk)
    return {
        "path": path,
        "file_type": parsed.get("file_type"),
        "total_chars": total,
        "offset": offset,
        "next_offset": nxt if nxt < total else None,
        "content": chunk,
        "truncated": nxt < total,
        "note": ("内容没读完，把 next_offset 作为 offset 继续读。" if nxt < total
                 else "已读完。"),
    }


# ===== 技能目录 =====

def _user_skill_root(user_id):
    return os.path.join(_PROJECT_ROOT, "agent", "skills", "user", str(int(user_id)))


def list_skill_files_tool(name="", _user_id=None):
    """列出用户自己的技能目录：技能名、文件与大小（一次看清，不用 ls 探查）。"""
    if not _user_id:
        return {"error": "缺少用户身份"}
    root = _user_skill_root(_user_id)
    if not os.path.isdir(root):
        return {"skills": [], "root": "agent/skills/user/", "note": "还没有自定义技能"}

    out = []
    for folder in sorted(os.listdir(root)):
        if folder.startswith(".") or (name and folder != name):
            continue
        d = os.path.join(root, folder)
        if not os.path.isdir(d):
            continue
        files = []
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [x for x in dirnames if not x.startswith(".")]
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                fp = os.path.join(dirpath, fn)
                files.append({
                    "path": os.path.relpath(fp, d).replace(os.sep, "/"),
                    "size": os.path.getsize(fp),
                })
        out.append({"name": folder, "files": files[:60]})
    return {"skills": out, "root": "agent/skills/user/",
            "note": "写脚本用 write_skill_file(name, path='scripts/xxx.py', content=...)，不要用终端 cp。"}


def read_skill_file_tool(name="", path="", _user_id=None):
    """读取用户技能目录里的单个文件（如 SKILL.md、scripts/xxx.py）。"""
    if not _user_id:
        return {"error": "缺少用户身份"}
    if not _SKILL_NAME_RE.match(str(name or "")):
        return {"error": "技能名不合法（只能小写字母、数字、连字符）"}
    d = os.path.join(_user_skill_root(_user_id), name)
    if not os.path.isdir(d):
        return {"error": f"技能不存在：{name}。先用 list_skill_files 查看现有技能。"}
    full = _safe_join(d, path)
    if not full:
        return {"error": f"路径不合法：{path}（只能读 {name}/ 目录内的文件）"}
    if not os.path.isfile(full):
        return {"error": f"文件不存在：{name}/{path}"}
    ext = os.path.splitext(full)[1].lower()
    if ext not in _SKILL_FILE_EXTS:
        return {"error": f"不支持的文本类型：{ext}"}
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as e:
        return {"error": f"读取失败：{e}"}
    total = len(text)
    return {
        "skill": name,
        "path": path,
        "total_chars": total,
        "content": text[:_MAX_SKILL_READ_CHARS],
        "truncated": total > _MAX_SKILL_READ_CHARS,
    }


def write_skill_file_tool(name="", path="", content="", _user_id=None, _public_id=None):
    """在用户技能目录里创建/覆盖一个文件（SKILL.md 或 scripts/*.py）。

    写完后立刻刷新技能注册表与 user_skills 索引；模型不需要终端、也不需要审批。
    """
    if not _user_id:
        return {"error": "缺少用户身份"}
    if not _SKILL_NAME_RE.match(str(name or "")):
        return {"error": "技能名不合法（只能小写字母、数字、连字符，如 my-skill）"}
    rel = str(path or "").replace("\\", "/").strip().lstrip("/")
    if not rel:
        return {"error": "path 不能为空"}
    if ".." in rel.split("/"):
        return {"error": f"路径不合法：{rel}（不能包含 ..）"}
    if not (rel == "SKILL.md" or rel.startswith("scripts/")):
        return {"error": "只能写 SKILL.md 或 scripts/ 下的文件"}
    ext = os.path.splitext(rel)[1].lower()
    if ext not in _SKILL_FILE_EXTS:
        return {"error": f"不支持的文件类型：{ext or '(无扩展名)'}"}
    text = str(content or "")
    if len(text.encode("utf-8")) > _MAX_SKILL_FILE_BYTES:
        return {"error": f"内容超过 {_MAX_SKILL_FILE_BYTES // 1024}KB，请拆成多个文件"}

    d = os.path.join(_user_skill_root(_user_id), name)
    os.makedirs(os.path.join(d, "scripts") if rel.startswith("scripts/") else d, exist_ok=True)
    full = _safe_join(d, rel)
    if not full:
        return {"error": f"路径不合法：{rel}"}
    try:
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, full)
    except Exception as e:
        return {"error": f"写入失败：{e}"}

    # 刷新：注册表（本进程内立即生效）+ DB 索引（技能面板/对账）
    reloaded = False
    try:
        from server.main import get_skill_registry
        reg = get_skill_registry()
        if reg is not None:
            reg.load_user_skills_from_fs(int(_user_id))
            reloaded = True
    except Exception:
        pass
    try:
        from agent.skill_sync import sync_user_from_fs
        sync_user_from_fs(int(_user_id))
    except Exception:
        pass

    return {
        "ok": True,
        "skill": name,
        "path": rel,
        "bytes": len(text.encode("utf-8")),
        "reloaded": reloaded,
        "note": "已写入技能目录。脚本工具会在下一次请求刷新；完成后告诉用户技能名与用法即可。",
    }
