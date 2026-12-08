"""用户技能的安装核心：zip 安全解压 → 结构校验 → 风险扫描 → 写入数据库。

为什么单独一个模块：
`/api/skills/upload`（用户上传 zip / SKILL.md）和 `/api/skills/hub/install`
（从 SkillHub 下载 zip 安装）走的是**同一条**信任边界。两边各写一份校验，
迟早出现「上传拦住了、广场没拦住」的缺口。这里把校验与入库收口成
`install_zip_bytes()`，路由只负责取字节和返回三态。

存储决策与上传一致：只写 `user_skills` 表（DB-only，source 标来源），
不落 `agent/skills/user/` 磁盘目录 —— 执行、启停、上下文注入全部复用现有链路。

三态返回（与前端一致）：
  - installed：已安装（P2 放行，或 P1 且 acknowledge=true）
  - needs_confirm：命中 P1，前端展示清单后带 acknowledge=true 重试
  - P0：抛 InstallError(code="blocked")，附 findings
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

from agent import skill_frontmatter
from agent.logger import get_logger

logger = get_logger("skill_install")

# ===== 限额（与上传口径一致：zip ≤10MB；解压后 ≤30MB；≤200 个文件）=====
MAX_ZIP_SIZE = 10 * 1024 * 1024
MAX_MD_SIZE = 1 * 1024 * 1024
MAX_FILES = 200
MAX_UNCOMPRESSED = 30 * 1024 * 1024   # 解压后总大小上限（防压缩炸弹）
MAX_SINGLE_FILE = 5 * 1024 * 1024     # zip 内单文件上限

# 放行的文件扩展名（小写）：文本/代码/文档/常见资源。
ALLOWED_EXTENSIONS = {
    ".md", ".txt", ".py", ".json", ".yaml", ".yml", ".csv", ".tsv",
    ".html", ".htm", ".css", ".js", ".ts", ".xml", ".ini", ".cfg",
    ".toml", ".sql", ".r", ".rb", ".go", ".rs", ".java", ".c", ".cpp",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".pdf", ".docx", ".xlsx", ".pptx",
}

# 明确拒绝的二进制/可执行/脚本壳（宁可误伤也不放过）。
BLOCKED_EXTENSIONS = {
    ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".class", ".jar",
    ".sh", ".bash", ".zsh", ".command", ".app", ".msi", ".deb", ".rpm",
    ".pyc", ".pyo", ".whl",
}

# Anthropic 规范的 name：小写字母/数字/连字符，≤64 字符。
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_NAME_LEN = 64
MAX_DESC_LEN = 1024

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)


class InstallError(Exception):
    """安装校验失败。code 用于前端区分展示（结构错误 / 风险拦截 / 冲突）。"""

    def __init__(self, message: str, code: str = "invalid", findings: list = None):
        super().__init__(message)
        self.code = code
        self.findings = findings or []


# ===== 临时目录管理 =====

def _make_tmp_dir() -> str:
    return tempfile.mkdtemp(prefix="skill_install_")


def _cleanup_tmp(path: str):
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


# ===== zip 安全校验与解压 =====

# macOS「右键压缩」会在 zip 里塞 __MACOSX/._xxx 资源叉和 .DS_Store；它们不是
# 技能内容，也没有扩展名。不跳过的话，正常的 skill 文件夹压缩包会被判成
# 「未知文件类型 __MACOSX/._xxx」而无法安装。
_IGNORED_ZIP_BASENAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
_IGNORED_ZIP_DIRS = {"__macosx", ".fseventsd", ".spotlight-v100", ".trashes", ".temporaryitems"}


def _is_ignored_zip_member(rel: str) -> bool:
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
    if any(p.lower() in _IGNORED_ZIP_DIRS for p in parts):
        return True
    base = parts[-1] if parts else ""
    if base in _IGNORED_ZIP_BASENAMES:
        return True
    # AppleDouble 资源叉：._文件名（可能带/不带扩展名）
    if base.startswith("._"):
        return True
    return False


def _check_member_name(name: str) -> str:
    """校验 zip 条目名，返回规范化后的相对路径；不合法直接抛。"""
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise InstallError(f"压缩包含绝对路径条目: {name}", code="zip_unsafe")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise InstallError(f"压缩包含路径穿越条目: {name}", code="zip_unsafe")
    return "/".join(parts)


def _safe_extract_zip(raw: bytes, dest: str) -> None:
    """把 zip 安全解压到 dest。任何可疑形态直接抛 InstallError。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise InstallError("文件不是有效的 zip 压缩包", code="bad_zip")

    with zf:
        members = zf.infolist()
        file_count = 0
        total_uncompressed = 0

        for info in members:
            rel = _check_member_name(info.filename)
            if _is_ignored_zip_member(rel):
                continue

            # 符号链接：external_attr 高 16 位是 Unix st_mode
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                raise InstallError(
                    f"压缩包含符号链接条目: {info.filename}（技能包不允许链接）",
                    code="zip_unsafe",
                )

            if info.is_dir():
                continue

            file_count += 1
            if file_count > MAX_FILES:
                raise InstallError(f"压缩包文件数超过 {MAX_FILES} 个", code="zip_too_big")

            ext = os.path.splitext(rel)[1].lower()
            if ext in BLOCKED_EXTENSIONS:
                raise InstallError(
                    f"压缩包含不允许的文件类型 {ext}: {rel}", code="zip_blocked_ext",
                )
            if ext not in ALLOWED_EXTENSIONS:
                raise InstallError(
                    f"压缩包含未知文件类型 {ext}: {rel}（技能包只接受文本/代码/文档/图片）",
                    code="zip_blocked_ext",
                )

            if info.file_size > MAX_SINGLE_FILE:
                raise InstallError(
                    f"单文件超过 {MAX_SINGLE_FILE // (1024 * 1024)}MB: {rel}",
                    code="zip_too_big",
                )
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED:
                raise InstallError("解压后总大小超过 30MB（疑似压缩炸弹）", code="zip_too_big")

            target = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


_LAYOUT_IGNORED_DIRS = {
    "__macosx", ".git", ".svn", ".hg", "node_modules", "venv", ".venv",
    "dist", "build", "__pycache__", "tool_sandbox",
}


def _find_skill_root(extracted: str) -> str:
    """在解压目录里定位技能根（含 SKILL.md 的目录）。

    兼容实际见过的几种打包/目录形态：
      a) SKILL.md 在 zip 根；
      b) 「右键压缩技能文件夹」——根下只有一个同名目录；
      c) `skills/<name>/SKILL.md`、`.claude/skills/<name>/SKILL.md`；
      d) 插件包 `plugins/<x>/skills/<name>/SKILL.md`。
    取**层级最浅**的那一个；同一层出现多个技能目录视为歧义，列出来让用户逐个装。
    """
    if os.path.isfile(os.path.join(extracted, "SKILL.md")):
        return extracted

    found = []
    for dirpath, dirnames, filenames in os.walk(extracted):
        rel = os.path.relpath(dirpath, extracted)
        depth = 0 if rel == "." else rel.replace(os.sep, "/").count("/") + 1
        if depth >= 4:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames
                       if d.lower() not in _LAYOUT_IGNORED_DIRS]
        if "SKILL.md" in filenames:
            found.append((depth, dirpath))

    if not found:
        raise InstallError("压缩包内找不到 SKILL.md（技能文件夹的必需入口文件）",
                           code="no_skill_md")

    found.sort(key=lambda x: x[0])
    best_depth = found[0][0]
    best = [p for d, p in found if d == best_depth]
    if len(best) > 1:
        names = [os.path.relpath(p, extracted).replace(os.sep, "/") for p in best]
        raise InstallError(
            "压缩包含多个技能文件夹（" + "、".join(names[:5]) + "），请逐个安装",
            code="ambiguous",
        )
    return best[0]


# ===== frontmatter 解析与校验 =====

def _parse_frontmatter(content: str) -> dict:
    m = _FRONTMATTER_RE.match(content or "")
    if not m:
        raise InstallError(
            "SKILL.md 缺少 YAML frontmatter（文件应以 --- 开头，name/description 后以 --- 结束）",
            code="bad_frontmatter",
        )
    fm = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip().strip('"').strip("'")
        fm[k.strip()] = v
    return fm


def derive_skill_name(raw: str) -> str:
    """把 slug / 目录名规范成合法的技能名（小写字母、数字、连字符）。"""
    s = re.sub(r"[^a-z0-9]+", "-", str(raw or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s[:MAX_NAME_LEN]


def _ensure_frontmatter(md: str, name_fallback: str = "",
                        description_fallback: str = "") -> str:
    """给「缺 name / 没写 frontmatter」的技能补上必需字段（只补缺的）。

    广场/第三方技能的格式并不统一：实测大量技能只写 `slug` / `displayName` /
    `summary`（2026-12-08「Grill Me」就是这样，没有 `name`），还有的用 `title` +
    `desc`、把信息塞在 `metadata:` 里，或干脆没有 frontmatter。读取统一交给
    `agent/skill_frontmatter.parse`（YAML 优先、逐行兜底）；这里只负责把缺失的
    规范化字段**补写进落库的 SKILL.md**，保证 DB 里的名字与文件里的 frontmatter
    一致（导出 / 再导入 / 注册都不打架）。
    """
    md = (md or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    info = skill_frontmatter.parse(md)
    raw = info.get("raw") or {}

    name = (info.get("name") or "").strip()
    if not name:
        for cand in (raw.get("slug"), raw.get("displayname"), raw.get("title"),
                     name_fallback):
            if isinstance(cand, str) and cand.strip():
                derived = derive_skill_name(cand)
                if derived:
                    name = derived
                    break
    name = derive_skill_name(name) or derive_skill_name(name_fallback)

    desc = (info.get("description") or "").strip() or (description_fallback or "").strip()

    if not info.get("has_frontmatter"):
        if not name:
            return md          # 交给校验报「缺少 name」
        head = f"---\nname: {name}\n"
        if desc:
            head += f"description: {desc}\n"
        head += "---\n\n"
        return head + md

    add = []
    if "name" not in raw and name:
        add.append(f"name: {name}")
    if "description" not in raw and desc:
        add.append(f"description: {desc}")
    if not add:
        return md

    m = _FRONTMATTER_RE.match(md)
    if not m:
        return md
    end = m.end()
    return "---\n" + "\n".join(add) + "\n" + md[3:end] + md[end:]


def _parse_frontmatter(content: str) -> dict:
    """读取 SKILL.md 的 frontmatter（多格式兼容），返回规范化字段。"""
    info = skill_frontmatter.parse(content or "")
    if not info.get("has_frontmatter"):
        raise InstallError(
            "SKILL.md 缺少 YAML frontmatter（文件应以 --- 开头，name/description 后以 --- 结束）",
            code="bad_frontmatter",
        )
    return info


def _validate_frontmatter(fm: dict, *, truncate_description: bool = False):
    """校验规范化后的 frontmatter。

    truncate_description：广场技能的 description 经常是一整段几千字的卖点，
    严格拒绝会让大量正常技能装不上；这种来源按上限截断而不是报错。
    用户上传保持严格（提示用户自己改短）。
    """
    name = (fm.get("name") or "").strip()
    desc = (fm.get("description") or "").strip()
    if not name:
        raise InstallError("frontmatter 缺少必填字段 name", code="bad_frontmatter")
    if not NAME_RE.match(name):
        raise InstallError(
            f"技能名称 '{name}' 不合法：只能使用小写字母、数字与连字符（如 my-skill）",
            code="bad_name",
        )
    if len(name) > MAX_NAME_LEN:
        raise InstallError(f"技能名称超过 {MAX_NAME_LEN} 字符", code="bad_name")
    if not desc:
        raise InstallError("frontmatter 缺少必填字段 description", code="bad_frontmatter")
    if len(desc) > MAX_DESC_LEN:
        if truncate_description:
            desc = desc[:MAX_DESC_LEN - 1].rstrip() + "…"
        else:
            raise InstallError(f"description 超过 {MAX_DESC_LEN} 字符", code="bad_frontmatter")
    return name, desc


# ===== 脚本摘要（供 DB skill_scripts 与执行链路复用）=====

def _collect_scripts(skill_root: str) -> list:
    """解析 scripts/ 下的 .py，产出与 skills.py::_serialize_skill_scripts 同构的摘要。"""
    from agent.skill_registry import ScriptDef
    scripts = []
    scripts_dir = os.path.join(skill_root, "scripts")
    if not os.path.isdir(scripts_dir):
        return scripts
    for dirpath, _dirs, files in os.walk(scripts_dir):
        for fn in sorted(files):
            if not fn.endswith(".py") or fn.startswith("_"):
                continue
            try:
                sd = ScriptDef.from_file(os.path.join(dirpath, fn), is_system=False)
            except ValueError as e:
                logger.warning(f"安装技能脚本解析失败，已跳过: {fn}: {e}")
                continue
            scripts.append({
                "name": sd.name,
                "description": sd.description,
                "parameters": sd.parameters if isinstance(sd.parameters, dict) else {},
                "execution_code": sd.source,
            })
    return scripts


# ===== 缓存 / 系统技能名 =====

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


def _is_disable_marker(row: dict) -> bool:
    if row.get("enabled", 1):
        return False
    content = (row.get("skill_content") or "").strip()
    scripts = (row.get("skill_scripts") or "[]").strip()
    return not content and scripts in ("", "[]")


# ===== 安装入口 =====

def install_skill_tree(user_id: int, skill_root: str, skill_md: str,
                       *, acknowledge: bool = False, source: str = "uploaded",
                       truncate_description: bool = False,
                       derive_name_from: str = "",
                       description_fallback: str = "") -> dict:
    """把一个已解压好的技能目录装进 user_skills。

    上层（上传 / 广场安装）只负责把字节变成 `skill_root`，校验与入库都在这里，
    保证两条入口的信任边界完全一致。
    """
    from agent.skill_risk import BLOCK, CONFIRM, scan_skill_dir

    if derive_name_from or description_fallback:
        skill_md = _ensure_frontmatter(skill_md, derive_name_from, description_fallback)
    fm = _parse_frontmatter(skill_md)
    name, description = _validate_frontmatter(
        fm, truncate_description=truncate_description)

    # ① 同名检查：系统技能与本人已有技能都不可覆盖（避免静默替换）
    if name in _system_skill_names():
        raise InstallError(f"'{name}' 与系统技能同名，请换个名称", code="conflict")
    from server.database import get_user_skills
    for r in get_user_skills(user_id):
        if r["skill_name"] == name and not _is_disable_marker(r):
            raise InstallError(
                f"你已有名为 '{name}' 的技能，请先卸载后再安装同名技能",
                code="conflict",
            )

    # ② 风险扫描
    scan = scan_skill_dir(skill_root)
    result = scan.to_dict()

    if result["level"] == BLOCK:
        logger.warning(
            f"技能安装被拦截 (user={user_id}, name={name}): "
            f"{[f['rule'] for f in result['findings']]}"
        )
        raise InstallError(
            "该技能包含高风险操作，已阻止安装",
            code="blocked", findings=result["findings"],
        )

    if result["level"] == CONFIRM and not acknowledge:
        return {
            "status": "needs_confirm",
            "name": name,
            "description": description,
            "scan": result,
        }

    # ③ 写入（只写 DB，与手工创建的技能同构）
    scripts = _collect_scripts(skill_root)
    from server.database import save_user_skill
    from agent import skill_manifest as _sm
    _mf, _merr = _sm.load_manifest(skill_root, name, skill_md, scripts)
    confirmed_at = time.strftime("%Y-%m-%d %H:%M:%S") if result["level"] == CONFIRM else None
    save_user_skill(
        user_id, name, skill_md, json.dumps(scripts, ensure_ascii=False),
        enabled=1, source=source,
        risk_level="medium" if result["level"] == CONFIRM else "low",
        confirmed_at=confirmed_at,
        skill_version=_mf.get("version", 1),
        code_hash=_mf.get("code_hash", ""),
        manifest_json=json.dumps(_mf, ensure_ascii=False),
    )
    _clear_skill_cache(user_id)

    logger.info(
        f"技能安装成功 (user={user_id}, name={name}, source={source}, "
        f"scripts={len(scripts)}, risk={result['level']}, acknowledged={acknowledge})"
    )
    return {
        "status": "installed",
        "name": name,
        "description": description,
        "scripts_count": len(scripts),
        "risk_level": "medium" if result["level"] == CONFIRM else "low",
        "source": source,
        "scan": result,
    }


def install_zip_bytes(user_id: int, raw: bytes, *,
                      acknowledge: bool = False, source: str = "uploaded",
                      truncate_description: bool = False,
                      derive_name_from: str = "",
                      description_fallback: str = "") -> dict:
    """从 zip 字节安装技能。超限/结构错误/风险拦截都抛 InstallError。"""
    if len(raw) > MAX_ZIP_SIZE:
        raise InstallError(
            f"压缩包超过 {MAX_ZIP_SIZE // (1024 * 1024)}MB 上限", code="zip_too_big")
    tmp = _make_tmp_dir()
    try:
        _safe_extract_zip(raw, tmp)
        skill_root = _find_skill_root(tmp)
        with open(os.path.join(skill_root, "SKILL.md"), "r",
                  encoding="utf-8", errors="replace") as f:
            skill_md = f.read()
        return install_skill_tree(user_id, skill_root, skill_md,
                                  acknowledge=acknowledge, source=source,
                                  truncate_description=truncate_description,
                                  derive_name_from=derive_name_from,
                                  description_fallback=description_fallback)
    finally:
        _cleanup_tmp(tmp)


def install_md_text(user_id: int, content: str, *,
                    acknowledge: bool = False, source: str = "uploaded") -> dict:
    """从单个 SKILL.md 文本安装（纯指令类技能，无脚本）。"""
    if len(content.encode("utf-8")) > MAX_MD_SIZE:
        raise InstallError(
            f"SKILL.md 超过 {MAX_MD_SIZE // (1024 * 1024)}MB 上限", code="too_big")
    tmp = _make_tmp_dir()
    try:
        os.makedirs(tmp, exist_ok=True)
        with open(os.path.join(tmp, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(content)
        return install_skill_tree(user_id, tmp, content,
                                  acknowledge=acknowledge, source=source)
    finally:
        _cleanup_tmp(tmp)
