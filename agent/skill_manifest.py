"""Skill capability manifest.

`SKILL.md` 保持 Agent Skills 规范（name / description + Markdown），平台私有
权限信息放在独立 sidecar：`.omni/skill-manifest.json`。这样：

* 从其它系统导入：没有 sidecar → 按保守默认推导，不拒绝；
* 导出给其它系统：portable 导出不带 sidecar，SKILL.md 仍是原样；
* 内部迁移/备份：full 导出带 sidecar，保留版本、能力、限制。

本模块只依赖标准库，可被 agent/ 与 server/ 同时使用。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime

MANIFEST_FORMAT = "omni-skill-manifest/1"
MANIFEST_REL = os.path.join(".omni", "skill-manifest.json")
DEFAULT_VERSION = 1
DEFAULT_LIMITS = {"timeout_seconds": 60, "memory_mb": 512}
MAX_LIMITS = {"timeout_seconds": 600, "memory_mb": 4096}
MIN_LIMITS = {"timeout_seconds": 1, "memory_mb": 64}

_SECRET_RE = re.compile(r"(?:get_user_secret\(\s*['\"]([A-Za-z0-9_-]{1,80})['\"]|\{secret:([^}]{1,80})\})")
_DOMAIN_RE = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9.\-]{1,253})(?=[/:'\"\s)]|$)")
_HOST_RE = re.compile(r"(?:^|[\s'\"`])([a-z0-9][a-z0-9.\-]{2,253}\.(?:com|cn|net|org|io|dev|ai|co|me|app|cloud|xyz))(?=[\s'\"`/]|$)", re.I)
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,79}$")
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _as_list(value) -> list:
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [x.strip() for x in value.split(",") if x.strip()]
    return []


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def default_capabilities() -> dict:
    return {
        "files": {
            "read": ["workspace", "skill_dir"],
            "write": ["workspace", "skill_dir"],
            "delete": False,
        },
        "network": {"domains": [], "methods": []},
        "subprocess": {"allowed": False},
        "secrets": [],
    }


def default_manifest(skill_name: str = "", skill_md: str = "", scripts=None) -> dict:
    """保守默认：可读写当前工作区，不能联网/删文件/起子进程。"""
    caps = default_capabilities()
    discovered = discover_capabilities(skill_md, scripts)
    # 自动发现只作为“建议”，仍要用户按版本授权；联网域名不自动扩大到 *
    caps["network"]["domains"] = discovered["network_domains"]
    caps["secrets"] = discovered["secrets"]
    if discovered.get("writes_delete"):
        caps["files"]["delete"] = True
    return normalize_manifest({
        "format": MANIFEST_FORMAT,
        "skill": str(skill_name or ""),
        "version": DEFAULT_VERSION,
        "capabilities": caps,
        "limits": dict(DEFAULT_LIMITS),
        "runtime": "python",
        "compatibility": {"agent_skills": "portable"},
    }, skill_name=skill_name)


def _script_items(scripts) -> list:
    items = []
    for s in scripts or []:
        if isinstance(s, dict):
            name = s.get("name") or s.get("script_name") or ""
            source = s.get("source") or s.get("execution_code") or s.get("code") or ""
        else:
            name = getattr(s, "name", "") or ""
            source = getattr(s, "source", "") or ""
        items.append({"name": str(name), "source": str(source)})
    return sorted(items, key=lambda x: x["name"])


def discover_capabilities(skill_md: str, scripts=None) -> dict:
    """从代码/说明里提取候选能力，供用户审查，不代表自动授权。"""
    text = str(skill_md or "")
    for item in _script_items(scripts):
        text += "\n" + item["source"]
    secrets = []
    for m in _SECRET_RE.finditer(text):
        name = (m.group(1) or m.group(2) or "").strip()
        if name and _NAME_RE.match(name) and name not in secrets:
            secrets.append(name)
    # 兼容常见的“候选变量名元组”写法（qweather 的 _HOST_CANDS / _KEY_CANDS）：
    # 只在变量名本身像凭据时提取，避免把普通字符串常量都当成密钥。
    for cm in re.finditer(
            r"(?:_[A-Z0-9_]*(?:SECRET|KEY|HOST|TOKEN|PASS|CRED)[A-Z0-9_]*)\s*=\s*\(([^)]*)\)",
            text, re.I):
        for nm in re.findall(r"['\"]([A-Za-z0-9_-]{1,80})['\"]", cm.group(1)):
            if _NAME_RE.match(nm) and nm not in secrets:
                secrets.append(nm)
    domains = []
    for m in _DOMAIN_RE.finditer(text):
        host = m.group(1).lower().rstrip(".")
        if host and host not in domains:
            domains.append(host)
    for m in _HOST_RE.finditer(text):
        host = m.group(1).lower().rstrip(".")
        if host and not any(host == d or host.endswith("." + d) for d in domains):
            domains.append(host)
    return {
        "secrets": secrets[:32],
        "network_domains": domains[:32],
        "writes_delete": bool(re.search(r"\b(os\.(remove|unlink|rmdir)|shutil\.rmtree|\.unlink\()", text)),
    }


def normalize_manifest(raw: dict, skill_name: str = "") -> dict:
    """校验并归一化；未知字段保留但不参与执行决策。"""
    raw = raw if isinstance(raw, dict) else {}
    caps_raw = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    files_raw = caps_raw.get("files") if isinstance(caps_raw.get("files"), dict) else {}
    net_raw = caps_raw.get("network") if isinstance(caps_raw.get("network"), dict) else {}
    sub_raw = caps_raw.get("subprocess") if isinstance(caps_raw.get("subprocess"), dict) else {}

    def _roots(key, default):
        vals = _as_list(files_raw.get(key, default))
        clean = []
        for v in vals:
            if v in ("workspace", "skill_dir", "tmp") and v not in clean:
                clean.append(v)
        return clean

    domains = []
    for d in _as_list(net_raw.get("domains")):
        d = d.lower().strip().lstrip(".").rstrip(".")
        if (d in ("localhost", "127.0.0.1", "::1")
                or d.endswith((".local", ".internal", ".localhost"))
                or d.startswith(("127.", "10.", "192.168.", "169.254."))):
            continue
        if re.match(r"^\*?[a-z0-9][a-z0-9.\-]{1,253}$", d) and d not in domains:
            domains.append(d)
    methods = [m.upper() for m in _as_list(net_raw.get("methods")) if m.upper() in _METHODS]

    secrets = []
    for s in _as_list(caps_raw.get("secrets")):
        if _NAME_RE.match(s) and s not in secrets:
            secrets.append(s)

    limits_raw = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    timeout = max(MIN_LIMITS["timeout_seconds"], min(MAX_LIMITS["timeout_seconds"],
                  _as_int(limits_raw.get("timeout_seconds"), DEFAULT_LIMITS["timeout_seconds"])))
    memory = max(MIN_LIMITS["memory_mb"], min(MAX_LIMITS["memory_mb"],
                 _as_int(limits_raw.get("memory_mb"), DEFAULT_LIMITS["memory_mb"])))
    version = max(1, _as_int(raw.get("version"), 1))

    return {
        "format": MANIFEST_FORMAT,
        "skill": str(raw.get("skill") or skill_name or ""),
        "version": version,
        "capabilities": {
            "files": {
                "read": _roots("read", ["workspace", "skill_dir"]),
                "write": _roots("write", ["workspace", "skill_dir"]),
                "delete": bool(files_raw.get("delete", False)),
            },
            "network": {"domains": domains, "methods": methods},
            "subprocess": {"allowed": bool(sub_raw.get("allowed", False))},
            "secrets": secrets,
        },
        "limits": {"timeout_seconds": timeout, "memory_mb": memory},
        "runtime": "docker" if str(raw.get("runtime") or "").lower() == "docker" else "python",
        "compatibility": {"agent_skills": "portable"},
    }


def compute_code_hash(skill_md: str, scripts=None, manifest: dict = None) -> str:
    """代码 + 能力 + 限制的稳定哈希；任何影响运行的改动都会让旧信任失效。"""
    payload = {
        "skill_md": str(skill_md or ""),
        "scripts": _script_items(scripts),
    }
    if isinstance(manifest, dict):
        payload["capabilities"] = manifest.get("capabilities")
        payload["limits"] = manifest.get("limits")
        payload["runtime"] = manifest.get("runtime")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def attach_hash(manifest: dict, skill_md: str, scripts=None) -> dict:
    out = normalize_manifest(manifest, skill_name=manifest.get("skill", "") if isinstance(manifest, dict) else "")
    out["code_hash"] = compute_code_hash(skill_md, scripts, out)
    return out


def manifest_path(skill_dir: str) -> str:
    return os.path.join(skill_dir, MANIFEST_REL)


def load_manifest(skill_dir: str, skill_name: str, skill_md: str, scripts=None) -> tuple:
    """返回 (manifest, error)。缺失/损坏时回退保守默认，不阻断导入。"""
    path = manifest_path(skill_dir)
    if not os.path.isfile(path):
        m = attach_hash(default_manifest(skill_name, skill_md, scripts), skill_md, scripts)
        return m, ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("manifest 不是对象")
        m = normalize_manifest(raw, skill_name=skill_name)
        _old_hash = str(raw.get("code_hash") or "")
        # 旧版本 sidecar 没有 code_hash 时补上，不改变版本
        m = attach_hash(m, skill_md, scripts)
        # 手动改 SKILL.md/脚本却忘了 bump 时，加载即识别为新版本并落盘，
        # 避免“代码变了但版本号没变”导致信任判定含糊。
        if _old_hash and _old_hash != m.get("code_hash"):
            m["version"] = max(1, int(m.get("version") or 1)) + 1
            try:
                save_manifest(skill_dir, m, skill_md, scripts)
            except Exception:
                pass
            m = attach_hash(m, skill_md, scripts)
        return m, ""
    except Exception as e:
        m = attach_hash(default_manifest(skill_name, skill_md, scripts), skill_md, scripts)
        return m, f"manifest 无法解析，已使用保守默认: {e}"


def save_manifest(skill_dir: str, manifest: dict, skill_md: str = "", scripts=None) -> dict:
    m = attach_hash(manifest, skill_md, scripts)
    path = manifest_path(skill_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return m


def bump_version(manifest: dict, skill_md: str, scripts=None) -> dict:
    m = normalize_manifest(manifest or {}, skill_name=(manifest or {}).get("skill", ""))
    m["version"] = max(1, int(m.get("version") or 1)) + 1
    return attach_hash(m, skill_md, scripts)


def summary(manifest: dict) -> str:
    """审批卡/设置页的一行人话摘要。"""
    caps = (manifest or {}).get("capabilities") or {}
    files = caps.get("files") or {}
    net = caps.get("network") or {}
    parts = []
    if files.get("write"):
        parts.append("写工作区")
    if files.get("delete"):
        parts.append("可删除文件")
    if net.get("domains"):
        parts.append("联网 " + "、".join(net["domains"][:3]))
    if caps.get("secrets"):
        parts.append("读取声明密钥")
    if (caps.get("subprocess") or {}).get("allowed"):
        parts.append("执行子进程")
    return "；".join(parts) if parts else "只读/计算，无额外能力"
