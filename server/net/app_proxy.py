"""生成应用的外部 API 代理（带白名单、SSRF 防护与个人密钥引用）。

应用不直接拿明文密钥：请求头/URL/body 里写 `{secret:名字}`，服务端按当前
用户解析后转发。响应只回业务数据，不回显请求头或密钥。
"""
import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from agent.logger import get_logger
from agent.user_secrets import has_user_secret, resolve_user_secrets_in_template
from server.net.app_network import get_allowlist, get_secret_scopes, app_allows

logger = get_logger("appproxy")

_MAX_RESPONSE = 2 * 1024 * 1024
_MAX_BODY = 1024 * 1024
_TIMEOUT = 20
_MAX_REDIRECTS = 3
_RATE = {}
_RATE_LOCK = threading.Lock()
_RATE_LIMIT = 30
_RATE_WINDOW = 60
_SECRET_RE = __import__("re").compile(r"\{secret:([^}]+)\}")
_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/javascript",
               "application/x-www-form-urlencoded", "application/xhtml+xml")
_HOP_HEADERS = {"host", "cookie", "content-length", "connection", "transfer-encoding",
                "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                "upgrade"}


def _host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    for d in get_allowlist():
        d = d.lower()
        if d.startswith("*."):
            base = d[2:]
            if host == base or host.endswith("." + base):
                return True
        elif host == d:
            return True
    return False


def _scope_for_host(host: str):
    """返回该域名允许的密钥名列表；未配置 scope 返回 None（保持旧行为）。"""
    host = (host or "").lower().rstrip(".")
    scopes = get_secret_scopes()
    for d, names in scopes.items():
        if d.startswith("*."):
            base = d[2:]
            if host == base or host.endswith("." + base):
                return list(names)
        elif host == d:
            return list(names)
    return None


def _check_url(url: str) -> str:
    u = (url or "").strip()
    p = urllib.parse.urlparse(u)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("只允许 https 地址")
    if p.username or p.password:
        raise ValueError("URL 不能带用户名密码")
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("不允许访问本机/内网")
    if not _host_allowed(host):
        raise ValueError(f"域名 {host} 不在应用联网白名单")
    try:
        infos = socket.getaddrinfo(host, p.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("域名无法解析")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError("目标解析到内网/保留地址，已拒绝")
    return u


def _rate_ok(user_id: int) -> bool:
    now = time.time()
    with _RATE_LOCK:
        arr = [t for t in _RATE.get(user_id, []) if now - t < _RATE_WINDOW]
        if len(arr) >= _RATE_LIMIT:
            _RATE[user_id] = arr
            return False
        arr.append(now)
        _RATE[user_id] = arr
        return True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _one(url: str, method: str, headers: dict, body: bytes):
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=body if method not in ("GET", "HEAD") else None,
                                 headers=headers, method=method)
    try:
        with opener.open(req, timeout=_TIMEOUT) as r:
            raw = r.read(_MAX_RESPONSE + 1)
            return r.status, r.headers.get("Content-Type", ""), raw[: _MAX_RESPONSE], raw[_MAX_RESPONSE:]
    except urllib.error.HTTPError as e:
        raw = e.read(_MAX_RESPONSE + 1)
        return e.code, e.headers.get("Content-Type", ""), raw[: _MAX_RESPONSE], raw[_MAX_RESPONSE:]


def _secret_names(*parts) -> list:
    names = []
    for p in parts:
        if isinstance(p, str):
            names.extend(_SECRET_RE.findall(p))
        elif isinstance(p, dict):
            for v in p.values():
                names.extend(_secret_names(v))
    return sorted(set(names))


def _resolve(value, user_id):
    if isinstance(value, str):
        return resolve_user_secrets_in_template(value, user_id)
    if isinstance(value, dict):
        return {k: _resolve(v, user_id) for k, v in value.items()}
    return value


def ws_target(user_id: int, url: str, app: str = "") -> str:
    """校验并解析应用 WebSocket 上游地址（含 {secret:name}）。"""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("缺少 url")
    target = _resolve(raw, user_id)
    p = urllib.parse.urlparse(target)
    app_ok = app_allows(app, p.hostname or "")
    if app_ok is False:
        raise ValueError("域名不在该 app 的联网白名单")
    if p.scheme not in ("ws", "wss") or not p.hostname:
        raise ValueError("WebSocket 只支持 ws/wss 公网地址")
    names = _secret_names(raw, {}, None)
    scope = _scope_for_host(p.hostname)
    if scope is not None:
        denied = [n for n in names if n not in scope]
        if denied:
            raise ValueError("密钥不在该域名作用域：" + "、".join(denied))
    missing = [n for n in names if not has_user_secret(user_id, n)]
    if missing:
        raise ValueError("缺少个人密钥：" + "、".join(missing))
    http_url = target.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
    _check_url(http_url)
    return target


def stream_fetch(user_id: int, payload: dict):
    """打开上游流式响应，返回 (status, content_type, response)。

    安全规则与 proxy_fetch 相同；调用方负责 iterate/close。
    """
    method = str(payload.get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
        raise ValueError("不支持的 HTTP 方法")
    if not _rate_ok(user_id):
        raise ValueError("请求过于频繁，请稍后再试")
    url = str(payload.get("url") or "").strip()
    if not url:
        raise ValueError("缺少 url")
    headers = payload.get("headers") or {}
    body = payload.get("body", payload.get("data"))
    if not isinstance(headers, dict):
        raise ValueError("headers 必须是对象")
    names = _secret_names(url, headers, body)
    target_host = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    if app_allows(str(payload.get("app") or ""), target_host) is False:
        raise ValueError("域名不在该 app 的联网白名单")
    scope = _scope_for_host(target_host)
    if scope is not None:
        denied = [n for n in names if n not in scope]
        if denied:
            raise ValueError("密钥不在该域名作用域：" + "、".join(denied))
    missing = [n for n in names if not has_user_secret(user_id, n)]
    if missing:
        raise ValueError("缺少个人密钥：" + "、".join(missing))
    clean_headers = {}
    for k, v in headers.items():
        key = str(k)
        if key.lower() in _HOP_HEADERS:
            continue
        if "\r" in key or "\n" in key or "\r" in str(v) or "\n" in str(v):
            raise ValueError("请求头包含非法换行")
        clean_headers[key] = str(_resolve(str(v), user_id))
    body_bytes = None
    if body is not None and method not in ("GET", "HEAD"):
        if isinstance(body, (dict, list)):
            body_bytes = json.dumps(_resolve(body, user_id), ensure_ascii=False).encode("utf-8")
            clean_headers.setdefault("Content-Type", "application/json")
        else:
            body_bytes = str(_resolve(str(body), user_id)).encode("utf-8")
    current = _check_url(_resolve(url, user_id))
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(current, data=body_bytes,
                                 headers=clean_headers, method=method)
    r = opener.open(req, timeout=_TIMEOUT)
    return r.status, r.headers.get("Content-Type", "application/octet-stream"), r


def proxy_fetch(user_id: int, payload: dict) -> dict:
    """执行一次带密钥的转发。返回 {status, content_type, body, truncated}。"""
    if not _rate_ok(user_id):
        raise ValueError("请求过于频繁，请稍后再试")
    url = str((payload or {}).get("url") or "").strip()
    method = str((payload or {}).get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise ValueError("不支持的 HTTP 方法")
    headers = payload.get("headers") or {}
    if not isinstance(headers, dict):
        raise ValueError("headers 必须是对象")
    body = payload.get("body", payload.get("data"))
    parsed_target = urllib.parse.urlparse(url)
    target_host = (parsed_target.hostname or "").lower().rstrip(".")
    if app_allows(str(payload.get("app") or ""), target_host) is False:
        raise ValueError("域名不在该 app 的联网白名单")
    # 先把密钥名找出来；缺任何一个都不发起请求，避免把空 key 打给上游。
    names = _secret_names(url, headers, body)
    scope = _scope_for_host(target_host)
    if scope is not None:
        denied = [n for n in names if n not in scope]
        if denied:
            raise ValueError("密钥不在该域名作用域：" + "、".join(denied))
    missing = [n for n in names if not has_user_secret(user_id, n)]
    if missing:
        raise ValueError("缺少个人密钥：" + "、".join(missing))
    clean_headers = {}
    for k, v in headers.items():
        key = str(k)
        if key.lower() in _HOP_HEADERS:
            continue
        if "\r" in key or "\n" in key or "\r" in str(v) or "\n" in str(v):
            raise ValueError("请求头包含非法换行")
        clean_headers[key] = str(_resolve(str(v), user_id))
    clean_headers.setdefault("Accept", "application/json, text/plain, */*")
    body_bytes = None
    if body is not None and method not in ("GET", "HEAD"):
        if isinstance(body, (dict, list)):
            body_bytes = json.dumps(_resolve(body, user_id), ensure_ascii=False).encode("utf-8")
            clean_headers.setdefault("Content-Type", "application/json")
        else:
            body_bytes = str(_resolve(str(body), user_id)).encode("utf-8")
        if len(body_bytes) > _MAX_BODY:
            raise ValueError("请求体过大")
    current = _check_url(_resolve(url, user_id))
    for _ in range(_MAX_REDIRECTS + 1):
        status, ctype, raw, overflow = _one(current, method, clean_headers, body_bytes)
        if status in (301, 302, 303, 307, 308):
            # urllib 没把 Location 带出来会落到 HTTPError；这里不需要跟随：
            # 为避免把白名单请求重定向到内网，直接拒绝重定向，让应用自己处理。
            raise ValueError("外部接口返回重定向，已拒绝自动跟随")
        is_text = any(ctype.lower().startswith(t) for t in _TEXT_TYPES) or "+json" in ctype.lower() or "+xml" in ctype.lower()
        if is_text:
            text = raw.decode("utf-8", "replace")
            encoding = "text"
        else:
            import base64
            text = base64.b64encode(raw).decode("ascii")
            encoding = "base64"
        logger.info(f"[APPPROXY] user={user_id} {method} {current} -> {status}")
        return {"status": status, "content_type": ctype, "body": text,
                "truncated": bool(overflow), "encoding": encoding}
    raise ValueError("重定向次数过多")
