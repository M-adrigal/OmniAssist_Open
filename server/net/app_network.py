"""生成应用的联网白名单。

只做「域名白名单 → CSP connect-src」这一层，不直接放开整个互联网。
应用仍然跑在同源 iframe 里，但只有名单内的域名能收到它的请求。
"""
import json
import os
import re
import threading
from urllib.parse import urlparse

from agent.logger import get_logger

logger = get_logger("appnet")

# server/net/app_network.py → 向上三层才是项目根（net → server → 项目）。
# 少剥一层会指到 <项目>/server/data/app_network.json：那个文件不存在，
# 于是 get_allowlist() 永远返回 []，生成应用一条外网都连不上（CSP connect-src
# 只剩 'self'，/api/apps/net/fetch 也一律「不在白名单」），而管理员在界面里
# 保存的白名单又写到另一个路径 —— 两边各看各的，谁都以为自己是对的。
# 2026-12-03 实测：data/app_network.json 有 4 个域名，get_allowlist() 返回 []。
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(_PROJECT_ROOT, "data", "app_network.json")
_LOCK = threading.RLock()
_cache = None
_scope_cache = None
_app_cache = None
_DOMAIN_RE = re.compile(r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{2,5})?$")


def normalize_domain(value: str) -> str:
    """把用户输入归一成 CSP source 里的域名（不含 https://）。

    接受 api.example.com / *.example.com / https://api.example.com；
    拒绝路径、查询、通配整个互联网、localhost、私有地址。
    """
    s = (value or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        u = urlparse(s)
        if u.scheme != "https" or u.path not in ("", "/") or u.query or u.fragment:
            raise ValueError("只接受 https://域名 形式，不能带路径或参数")
        s = u.netloc
    if s in ("*", "0.0.0.0", "localhost", "127.0.0.1"):
        raise ValueError("不允许通配或本机地址")
    if "/" in s or "?" in s or "#" in s or "@" in s:
        raise ValueError("只填域名，不要带路径、参数或用户信息")
    if not _DOMAIN_RE.match(s):
        raise ValueError("域名格式不合法")
    host = s.split(":", 1)[0]
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("不允许本机/内网域名")
    # 纯 IP 先拒绝：白名单应写域名，IP 容易被用于绕过 DNS 策略。
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
        raise ValueError("请使用域名，不要直接填 IP")
    return s


def _load_file() -> list:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("domains") if isinstance(data, dict) else data
    except (OSError, ValueError):
        raw = None
    if raw is None:
        raw = os.environ.get("APP_NET_ALLOWLIST", "").replace(",", " ").split()
    out = []
    for item in raw or []:
        try:
            d = normalize_domain(str(item))
        except ValueError:
            continue
        if d and d not in out:
            out.append(d)
    return out


def _load_scopes() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("secret_scopes", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        raw = {}
    out = {}
    if not isinstance(raw, dict):
        return out
    for domain, names in raw.items():
        try:
            d = normalize_domain(str(domain))
        except ValueError:
            continue
        if not d or not isinstance(names, list):
            continue
        clean = []
        for n in names:
            n = str(n).strip()
            if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", n) and n not in clean:
                clean.append(n)
        out[d] = clean[:50]
    return out


def get_secret_scopes() -> dict:
    global _scope_cache
    with _LOCK:
        if _scope_cache is None:
            _scope_cache = _load_scopes()
        return {k: list(v) for k, v in _scope_cache.items()}


def set_secret_scopes(scopes: dict) -> dict:
    global _scope_cache
    clean = {}
    if not isinstance(scopes, dict):
        raise ValueError("secret_scopes 必须是对象")
    for domain, names in scopes.items():
        d = normalize_domain(str(domain))
        if not d:
            continue
        if not isinstance(names, list):
            raise ValueError(f"{d} 的密钥列表必须是数组")
        vals = []
        for n in names:
            n = str(n).strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", n):
                raise ValueError(f"密钥名不合法: {n}")
            if n not in vals:
                vals.append(n)
        clean[d] = vals[:50]
    with _LOCK:
        _write_config(get_allowlist(), clean, get_apps())
        _scope_cache = clean
    return {k: list(v) for k, v in clean.items()}


def _load_apps() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("apps", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        raw = {}
    out = {}
    if not isinstance(raw, dict):
        return out
    for app, domains in raw.items():
        a = str(app or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", a) or not isinstance(domains, list):
            continue
        clean = []
        for item in domains:
            try:
                d = normalize_domain(str(item))
            except ValueError:
                continue
            if d and d not in clean:
                clean.append(d)
        out[a] = clean[:50]
    return out


def get_apps() -> dict:
    global _app_cache
    with _LOCK:
        if _app_cache is None:
            _app_cache = _load_apps()
        return {k: list(v) for k, v in _app_cache.items()}


def set_apps(apps: dict) -> dict:
    global _app_cache
    if not isinstance(apps, dict):
        raise ValueError("apps 必须是对象")
    clean = {}
    for app, domains in apps.items():
        a = str(app or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", a):
            raise ValueError(f"app 名不合法: {a}")
        if not isinstance(domains, list):
            raise ValueError(f"{a} 的域名列表必须是数组")
        vals = []
        for item in domains:
            d = normalize_domain(str(item))
            if d and d not in vals:
                vals.append(d)
        clean[a] = vals[:50]
    with _LOCK:
        _write_config(get_allowlist(), get_secret_scopes(), clean)
        _app_cache = clean
    return {k: list(v) for k, v in clean.items()}


def app_allows(app: str, host: str):
    """返回 None 表示该 app 未单独配置；True/False 表示是否允许。"""
    app = str(app or "").strip()
    if not app:
        return None
    apps = get_apps()
    if app not in apps:
        return None
    host = (host or "").lower().rstrip(".")
    for d in apps[app]:
        d = d.lower()
        if d.startswith("*."):
            base = d[2:]
            if host == base or host.endswith("." + base):
                return True
        elif host == d:
            return True
    return False


def get_allowlist() -> list:
    global _cache
    with _LOCK:
        if _cache is None:
            _cache = _load_file()
        return list(_cache)


def _write_config(domains: list, scopes: dict, apps: dict = None) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"domains": list(domains), "secret_scopes": scopes,
                   "apps": apps or {}}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def set_allowlist(domains: list) -> list:
    global _cache
    clean = []
    for item in domains or []:
        d = normalize_domain(str(item))
        if d and d not in clean:
            clean.append(d)
        if len(clean) > 100:
            raise ValueError("白名单最多 100 个域名")
    scopes = get_secret_scopes()
    # 只保留仍在白名单里的域名的 scope
    scopes = {k: v for k, v in scopes.items() if k in clean}
    apps = get_apps()
    _write_config(clean, scopes, apps)
    with _LOCK:
        _cache = clean
        global _scope_cache, _app_cache
        _scope_cache = scopes
        _app_cache = apps
    logger.info(f"应用联网白名单更新: {len(clean)} 个域名")
    return clean


def csp_sources() -> list:
    """返回 CSP source 列表，例如 https://api.example.com / https://*.example.com。"""
    return ["https://" + d for d in get_allowlist()]
