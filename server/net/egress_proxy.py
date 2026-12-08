"""本机出口代理（HTTP/HTTPS CONNECT）。

给 Browser 和 Terminal 用：绑定 127.0.0.1，按应用联网白名单限制域名，
拒绝本机/私网/链路本地/元数据地址。不做 HTTPS MITM，也不解密内容。
"""
import atexit
import base64
import ipaddress
import os
import secrets
import select
import socket
import socketserver
import threading
import time
import urllib.parse
from collections import deque

from agent.logger import get_logger

logger = get_logger("egress")

_PROXIES = {}
_PROXY_LOCK = threading.RLock()
_MAX_HEADER = 64 * 1024
_TIMEOUT = 30
_TOKENS = {}          # token -> user_key
_TOKEN_DOMAINS = {}   # token -> 该 token 专属的域名白名单（Skill 级）
_USER_TOKENS = {}     # (mode, user_key, domains_key) -> token
_AUDIT = deque(maxlen=500)
_QUOTA = {}           # user_key -> deque[timestamps]
_QUOTA_LOCK = threading.Lock()
_REQUIRE_AUTH = os.environ.get("EGRESS_REQUIRE_AUTH", "0") == "1"
_USER_QUOTA = int(os.environ.get("EGRESS_USER_QUOTA", "300") or 300)
_QUOTA_WINDOW = int(os.environ.get("EGRESS_USER_QUOTA_WINDOW", "60") or 60)


def _token_for(mode: str, user_key: str, domains=None) -> str:
    _domains = tuple(sorted({str(d).strip().lower() for d in (domains or []) if str(d).strip()}))
    key = (mode, str(user_key), _domains)
    with _PROXY_LOCK:
        token = _USER_TOKENS.get(key)
        if not token:
            token = secrets.token_urlsafe(12)
            _USER_TOKENS[key] = token
            _TOKENS[token] = str(user_key)
            if _domains:
                _TOKEN_DOMAINS[token] = list(_domains)
        return token


def _auth_token(headers: dict) -> str:
    raw = headers.get("proxy-authorization") or headers.get("Proxy-Authorization") or ""
    if raw.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(raw.split(None, 1)[1]).decode("utf-8", "replace")
            return decoded.split(":", 1)[0]
        except Exception:
            return ""
    return ""


def _auth_user(headers: dict) -> str:
    return _TOKENS.get(_auth_token(headers), "")


def _quota_ok(user_key: str) -> bool:
    if not user_key or _USER_QUOTA <= 0:
        return True
    now = time.time()
    with _QUOTA_LOCK:
        q = _QUOTA.setdefault(user_key, deque())
        while q and now - q[0] > _QUOTA_WINDOW:
            q.popleft()
        if len(q) >= _USER_QUOTA:
            return False
        q.append(now)
        return True


def _audit(user_key: str, target: str, allowed: bool, reason: str = "") -> None:
    _AUDIT.append({"ts": time.time(), "user": user_key or "anonymous",
                   "target": target or "-", "allowed": bool(allowed), "reason": reason or ""})


def get_audit(limit: int = 100) -> list:
    with _PROXY_LOCK:
        return list(_AUDIT)[-max(1, min(int(limit or 100), 500)):]


def get_quota_usage() -> dict:
    now = time.time()
    out = {}
    with _QUOTA_LOCK:
        for user, q in list(_QUOTA.items()):
            while q and now - q[0] > _QUOTA_WINDOW:
                q.popleft()
            out[user] = len(q)
    return {"limit": _USER_QUOTA, "window": _QUOTA_WINDOW, "usage": out}


def _host_allowed(host: str, allow_all_public: bool = False, token: str = "") -> bool:
    host = (host or "").lower().rstrip(".")
    if allow_all_public or os.environ.get("EGRESS_PROXY_ALLOW_ALL_PUBLIC", "0") == "1":
        return True
    if token and _TOKEN_DOMAINS.get(token):
        for d in _TOKEN_DOMAINS[token]:
            if d.startswith("*."):
                base = d[2:]
                if host == base or host.endswith("." + base):
                    return True
            elif host == d:
                return True
        return False
    try:
        from server.net.app_network import get_allowlist
        for d in get_allowlist():
            d = d.lower()
            if d.startswith("*."):
                base = d[2:]
                if host == base or host.endswith("." + base):
                    return True
            elif host == d:
                return True
    except Exception:
        pass
    return False


def _check_target(host: str, port: int = 443, allow_all_public: bool = False, token: str = "") -> None:
    if not host:
        raise ValueError("缺少目标域名")
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("禁止本机/内网")
    if not _host_allowed(host, allow_all_public, token):
        raise ValueError("域名不在应用联网白名单")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("域名无法解析")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError("目标解析到内网/保留地址")


def _relay(a, b):
    sockets = [a, b]
    try:
        while True:
            r, _, _ = select.select(sockets, [], [], _TIMEOUT)
            if not r:
                break
            for s in r:
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                other = b if s is a else a
                try:
                    other.sendall(data)
                except OSError:
                    return
    finally:
        for s in sockets:
            try: s.close()
            except OSError: pass


def _read_headers(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ValueError("空请求")
        buf += chunk
        if len(buf) > _MAX_HEADER:
            raise ValueError("请求头过大")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    first = lines[0].split()
    if len(first) < 3:
        raise ValueError("请求行不合法")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip()] = v.strip()
    return first[0], first[1], first[2], headers, rest


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(_TIMEOUT)
        target = ""
        try:
            method, target, version, headers, rest = _read_headers(self.request)
            token = _auth_token(headers)
            user_key = _TOKENS.get(token, "")
            if _REQUIRE_AUTH and not user_key:
                raise ValueError("缺少代理认证")
            if not _quota_ok(user_key):
                raise ValueError("出口配额已用完")
            if method.upper() == "CONNECT":
                host, _, port_s = target.partition(":")
                port = int(port_s or "443")
                target = f"{host}:{port}"
                _check_target(host, port, getattr(self.server, "allow_all_public", False), token)
                upstream = socket.create_connection((host, port), timeout=_TIMEOUT)
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _audit(user_key, target, True)
                _relay(self.request, upstream)
                return

            p = urllib.parse.urlparse(target)
            if p.scheme != "http" or not p.hostname:
                raise ValueError("只支持 http 代理请求或 CONNECT")
            port = p.port or 80
            target = f"{p.hostname}:{port}"
            _check_target(p.hostname, port, getattr(self.server, "allow_all_public", False), token)
            upstream = socket.create_connection((p.hostname, port), timeout=_TIMEOUT)
            path = p.path or "/"
            if p.query:
                path += "?" + p.query
            fwd = [f"{method} {path} {version}"]
            for k, v in headers.items():
                if k.lower() in ("proxy-connection", "proxy-authorization", "connection"):
                    continue
                fwd.append(f"{k}: {v}")
            upstream.sendall(("\r\n".join(fwd) + "\r\n\r\n").encode("latin-1") + rest)
            _audit(user_key, target, True)
            _relay(self.request, upstream)
        except Exception as e:
            try:
                self.request.sendall(("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n").encode())
            except OSError:
                pass
            _audit(locals().get("user_key", ""), target, False, str(e))
            logger.info(f"[EGRESS] 拒绝 {self.client_address} target={target or '-'}: {e}")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def get_proxy_url(mode: str = "strict", user_key: str = "", domains=None) -> str:
    """启动（懒加载）并返回 http://127.0.0.1:port。

    mode=strict：只放行「应用联网」白名单（终端 / 应用截图）。
    mode=browser：放行所有公网域名（人工浏览器；仍拒绝私网/本机）。
    """
    global _PROXIES
    mode = "browser" if mode == "browser" else "strict"
    with _PROXY_LOCK:
        if mode in _PROXIES:
            port = _PROXIES[mode][1]
            if user_key:
                return f"http://{_token_for(mode, user_key, domains)}:x@127.0.0.1:{port}"
            return f"http://127.0.0.1:{port}"
        bind = os.environ.get("EGRESS_PROXY_BIND", "127.0.0.1").strip() or "127.0.0.1"
        srv = _Server((bind, 0), _Handler)
        srv.allow_all_public = (mode == "browser")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, name=f"egress-proxy-{mode}", daemon=True)
        t.start()
        _PROXIES[mode] = (srv, port, t)
        logger.info(f"出口代理({mode})已启动 127.0.0.1:{port}")
        if user_key:
            return f"http://{_token_for(mode, user_key, domains)}:x@127.0.0.1:{port}"
        return f"http://127.0.0.1:{port}"


def stop_proxy():
    global _PROXIES
    with _PROXY_LOCK:
        for key, item in list(_PROXIES.items()):
            try: item[0].shutdown()
            except Exception: pass
            try: item[0].server_close()
            except Exception: pass
            _PROXIES.pop(key, None)


atexit.register(stop_proxy)
