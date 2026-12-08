"""Agent 浏览器：真实 Chrome + CDP（打开 / 读取 / 点击 / 截图）。

只接 http/https 公网地址，拒绝 localhost、私网、链路本地与元数据地址；
每个会话一个独立标签页。浏览器进程只在本机主进程里起，不暴露调试端口。
"""
import atexit
import base64
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid

from agent.logger import get_logger

logger = get_logger("browser")

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LOCK = threading.RLock()
_BROWSERS = {}  # user_key -> {proc, port, profile, started_at}
_PAGES = {}
_MAX_TEXT = 30000
_IDLE_SECONDS = int(os.environ.get("BROWSER_IDLE_SECONDS", "1800") or 1800)


def _chrome_path():
    for p in (os.environ.get("SCREENSHOT_CHROME", ""),
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              "/Applications/Chromium.app/Contents/MacOS/Chromium",
              "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
        if p and os.path.isfile(p):
            return p
    raise RuntimeError("未找到 Chrome/Chromium")


def _safe_user_key(user_key: str) -> str:
    raw = str(user_key or "anon")
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in raw)[:80] or "anon"


def _proxy_for_chrome(proxy: str) -> str:
    """Chrome 的 --proxy-server 不接受内联 user:pass@ 认证串。

    默认出口代理不强制认证；把 userinfo 去掉，避免 Chrome 直接报
    ERR_NO_SUPPORTED_PROXIES。强制认证时应改用扩展/本地无认证端口，
    这里保留原串交给部署侧处理。
    """
    if not proxy:
        return ""
    if os.environ.get("EGRESS_REQUIRE_AUTH", "0") == "1":
        return proxy
    try:
        p = urllib.parse.urlsplit(proxy)
        if not (p.username or p.password) or not p.hostname:
            return proxy
        host = p.hostname
        if ":" in host:
            host = f"[{host}]"
        if p.port:
            host = f"{host}:{p.port}"
        return urllib.parse.urlunsplit((p.scheme, host, p.path, p.query, p.fragment))
    except Exception:
        return proxy


def _start_chrome(user_key: str = "anon"):
    """按用户启动独立 Chrome，返回调试端口。

    每个用户一份 profile：Cookie / localStorage / 登录态不会跨用户串。
    同一用户的不同会话仍共用该用户的浏览器登录态，符合「一个人」的边界。
    """
    key = _safe_user_key(user_key)
    with _LOCK:
        item = _BROWSERS.get(key)
        if item and item["proc"].poll() is None and item["port"]:
            item["last_used"] = time.time()
            return item["port"]
        profile = tempfile.mkdtemp(prefix=f"omni-browser-{key}-")
        try:
            from server.net.egress_proxy import get_proxy_url
            proxy = _proxy_for_chrome(get_proxy_url("browser", key))
        except Exception:
            proxy = ""
        cmd = [_chrome_path(), "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
               "--disable-gpu", "--hide-scrollbars", "--remote-debugging-port=0",
               f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
               "--disable-background-networking", "--disable-extensions",
               # macOS：不读登录钥匙串。临时 profile + 自动化启动时 Chrome 会请求
               # "Chrome Safe Storage"，钥匙串不可用就弹系统对话框，挡住整个页面。
               "--use-mock-keychain", "--password-store=basic",
               "--window-size=1440,900"]
        if proxy:
            cmd += [f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>"]
        cmd.append("about:blank")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        port_file = os.path.join(profile, "DevToolsActivePort")
        deadline = time.time() + 15
        port = None
        while time.time() < deadline:
            if os.path.isfile(port_file):
                try:
                    port = int(open(port_file, encoding="utf-8").read().splitlines()[0])
                    break
                except Exception:
                    pass
            if proc.poll() is not None:
                raise RuntimeError("Chrome 启动失败")
            time.sleep(0.2)
        if not port:
            raise RuntimeError("Chrome 调试端口未就绪")
        _BROWSERS[key] = {"proc": proc, "port": port, "profile": profile,
                          "started_at": time.time(), "last_used": time.time()}
        logger.info(f"[BROWSER] 用户 {key} 独立 Chrome 已启动 port={port}")
        return port


def _touch(user_key):
    key = _safe_user_key(user_key)
    with _LOCK:
        item = _BROWSERS.get(key)
        if item:
            item["last_used"] = time.time()


def _http_json(path, method="GET", user_key="anon"):
    port = _start_chrome(user_key)
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


class CDP:
    def __init__(self, ws_url):
        from websockets.sync.client import connect
        self.ws = connect(ws_url, open_timeout=10)
        self._id = 0
        self._lock = threading.Lock()

    def send(self, method, params=None, timeout=20):
        from websockets.exceptions import ConnectionClosed
        with self._lock:
            self._id += 1
            mid = self._id
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            end = time.time() + timeout
            while time.time() < end:
                try:
                    raw = self.ws.recv(timeout=max(0.1, end - time.time()))
                except ConnectionClosed:
                    raise RuntimeError("浏览器调试连接已断开")
                msg = json.loads(raw)
                if msg.get("id") != mid:
                    continue
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message") or "CDP 调用失败")
                return msg.get("result") or {}
        raise RuntimeError("浏览器调试调用超时")

    def close(self):
        try: self.ws.close()
        except Exception: pass


def normalize_url(url: str) -> str:
    """裸域名补 https://，例如 www.baidu.com -> https://www.baidu.com。"""
    u = (url or "").strip()
    if not u:
        raise ValueError("请输入网址")
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u
    return u


def _validate_url(url: str) -> str:
    u = normalize_url(url)
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("只支持 http/https 公网地址")
    if p.username or p.password:
        raise ValueError("地址不能带用户名密码")
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError("不允许访问本机/内网地址")
    if host == "metadata.google.internal":
        raise ValueError("不允许访问元数据地址")
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("域名无法解析")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ValueError("目标解析到内网/保留地址，已拒绝")
    return u


class BrowserPage:
    def __init__(self, key, user_key="anon"):
        self.key = key
        self.user_key = _safe_user_key(user_key)
        target = _http_json("/json/new?about:blank", method="PUT", user_key=self.user_key)
        self.target_id = target.get("id")
        self.ws_url = target["webSocketDebuggerUrl"]
        self.cdp = CDP(self.ws_url)
        self.cdp.send("Page.enable")
        self.cdp.send("Runtime.enable")
        self.cdp.send("Emulation.setDeviceMetricsOverride",
                      {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

    def navigate(self, url):
        url = _validate_url(url)
        self.cdp.send("Page.navigate", {"url": url})
        end = time.time() + 20
        while time.time() < end:
            try:
                state = self.cdp.send("Runtime.evaluate", {
                    "expression": "document.readyState", "returnByValue": True})
                if (state.get("result") or {}).get("value") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.2)
        time.sleep(0.3)
        return self.info()

    def touch(self):
        _touch(self.user_key)

    def info(self):
        r = self.cdp.send("Runtime.evaluate", {
            "expression": "JSON.stringify({url:location.href,title:document.title})",
            "returnByValue": True})
        try:
            return json.loads((r.get("result") or {}).get("value") or "{}")
        except Exception:
            return {}

    def text(self, selector=""):
        js = ("(() => { const el = " +
              (f"document.querySelector({json.dumps(selector)})" if selector else "document.body") +
              "; return el ? (el.innerText || el.textContent || '') : ''; })()")
        r = self.cdp.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        return str(((r.get("result") or {}).get("value")) or "")[:_MAX_TEXT]

    def click(self, selector):
        if not selector:
            raise ValueError("selector 不能为空")
        js = ("(() => { const el=document.querySelector(" + json.dumps(selector) +
              "); if(!el) return 'not-found'; el.click(); return 'clicked'; })()")
        r = self.cdp.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        return str(((r.get("result") or {}).get("value")) or "")

    def screenshot(self, path):
        r = self.cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        data = r.get("data") or ""
        if not data:
            raise RuntimeError("浏览器截图为空")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        return path

    def close(self):
        try:
            if self.target_id:
                _http_json(f"/json/close/{self.target_id}", method="PUT", user_key=self.user_key)
        except Exception:
            pass
        self.cdp.close()


def _workspace(public_id, session_id):
    from agent.session_files import workspace_dir
    ws = workspace_dir(_PROJECT_ROOT, str(public_id), str(session_id))
    if not os.path.isdir(ws):
        os.makedirs(os.path.join(ws, "image_output"), exist_ok=True)
        os.makedirs(os.path.join(ws, "apps"), exist_ok=True)
        os.makedirs(os.path.join(ws, "files"), exist_ok=True)
    return ws


def _page(user_id, public_id, session_id):
    key = (int(user_id or 0), str(session_id or ""))
    user_key = str(public_id or f"u{int(user_id or 0)}")
    with _LOCK:
        page = _PAGES.get(key)
        if page is None:
            page = BrowserPage(key, user_key=user_key)
            _PAGES[key] = page
        return page


def browser_open_tool(url: str, _user_id=None, _public_id=None, _session_id=None):
    try:
        page = _page(_user_id, _public_id, _session_id)
        info = page.navigate(url)
        return {"url": info.get("url", ""), "title": info.get("title", ""), "text": page.text()[:5000]}
    except Exception as e:
        logger.warning(f"[BROWSER] open 失败: {e}")
        return {"error": f"打开网页失败: {e}"}


def browser_read_tool(selector="", _user_id=None, _public_id=None, _session_id=None):
    try:
        page = _page(_user_id, _public_id, _session_id)
        return {"url": page.info().get("url", ""), "text": page.text(selector)}
    except Exception as e:
        return {"error": f"读取网页失败: {e}"}


def browser_click_tool(selector: str, _user_id=None, _public_id=None, _session_id=None):
    try:
        page = _page(_user_id, _public_id, _session_id)
        r = page.click(selector)
        time.sleep(0.3)
        return {"result": r, "url": page.info().get("url", "")}
    except Exception as e:
        return {"error": f"点击失败: {e}"}


def browser_screenshot_tool(_user_id=None, _public_id=None, _session_id=None):
    try:
        page = _page(_user_id, _public_id, _session_id)
        ws = _workspace(_public_id, _session_id)
        out = os.path.join(ws, "image_output", f"browser-{uuid.uuid4().hex[:8]}.png")
        page.screenshot(out)
        return {"name": os.path.basename(out),
                "path": os.path.relpath(out, _PROJECT_ROOT),
                "size": os.path.getsize(out), "ext": "png"}
    except Exception as e:
        return {"error": f"网页截图失败: {e}"}


def _stop_chrome(user_key):
    """最后一个 page 关闭后停掉该用户的 Chrome，避免进程/profile 泄漏。"""
    key = _safe_user_key(user_key)
    with _LOCK:
        if any(getattr(p, "user_key", None) == key for p in _PAGES.values()):
            return
        item = _BROWSERS.pop(key, None)
    if not item:
        return
    proc = item["proc"]
    try:
        import signal
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try: proc.terminate()
        except Exception: pass
    try:
        proc.wait(timeout=3)
    except Exception:
        try:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try: proc.kill()
            except Exception: pass
    shutil.rmtree(item.get("profile") or "", ignore_errors=True)


def browser_close_tool(_user_id=None, _public_id=None, _session_id=None):
    key = (int(_user_id or 0), str(_session_id or ""))
    with _LOCK:
        page = _PAGES.pop(key, None)
    if not page:
        return {"closed": False}
    page.close()
    _stop_chrome(page.user_key)
    return {"closed": True}


def cleanup_idle(max_idle=None):
    """关闭空闲用户的 Chrome，避免 headless 进程/profile 无限堆积。"""
    max_idle = _IDLE_SECONDS if max_idle is None else max_idle
    if max_idle <= 0:
        return 0
    now = time.time()
    with _LOCK:
        expired = [k for k, item in _BROWSERS.items()
                   if now - float(item.get("last_used") or item.get("started_at") or now) > max_idle]
    for user_key in expired:
        with _LOCK:
            pages = [p for p in _PAGES.values() if getattr(p, "user_key", None) == user_key]
            for p in pages:
                _PAGES.pop(p.key, None)
        for p in pages:
            try: p.close()
            except Exception: pass
        _stop_chrome(user_key)
        logger.info(f"[BROWSER] 空闲回收用户 {user_key} 的 Chrome")
    return len(expired)


def _cleanup():
    for page in list(_PAGES.values()):
        try: page.close()
        except Exception: pass
    _PAGES.clear()
    for key in list(_BROWSERS.keys()):
        _stop_chrome(key)


atexit.register(_cleanup)
