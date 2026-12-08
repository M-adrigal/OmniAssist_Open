"""无头 Chrome 截图：应用预览图与 HTML/SVG 多元素图片合成。

为什么放在主进程：沙箱禁止 subprocess，而截图必须拉起真实浏览器；这里只执行
本机 Chrome，不接收任意 URL / 命令，输入被限制在用户自己的 workspace 与一段
HTML 文本内。
"""
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image

from agent.logger import get_logger

logger = get_logger("screenshot")

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CAPTURE_LOCK = threading.Lock()
_MAX_HTML = 300_000
_MIN_SIDE, _MAX_SIDE = 240, 2400
_APP_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _chrome_path() -> str:
    candidates = [
        os.environ.get("SCREENSHOT_CHROME", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    raise RuntimeError("未找到 Chrome/Chromium，无法截图（可设置 SCREENSHOT_CHROME）")


def _clamp_side(value, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(_MIN_SIDE, min(_MAX_SIDE, n))


def _workspace(public_id: str, session_id: str) -> str:
    if not public_id or not session_id:
        raise RuntimeError("缺少用户或会话身份，无法写入图片")
    from agent.session_files import workspace_dir
    ws = workspace_dir(_PROJECT_ROOT, str(public_id), str(session_id))
    if not os.path.isdir(ws):
        raise RuntimeError("工作区不存在")
    return ws


def _safe_name(name: str, default: str) -> str:
    base = os.path.basename((name or "").strip()) or default
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not base.lower().endswith(".png"):
        base += ".png"
    return base[:120]


def _capture_file(page_path: str, out_path: str, width: int, height: int,
                  budget_ms: int = 1800, proxy: str = "") -> None:
    """把本地 HTML 页面渲染成 PNG。只允许 file://，不走网络。"""
    chrome = _chrome_path()
    page_uri = Path(page_path).resolve().as_uri()
    out_abs = os.path.abspath(out_path)
    profile = tempfile.mkdtemp(prefix="omni-shot-")
    cmd = [
        chrome,
        "--headless=new",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        "--allow-file-access-from-files",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        # 临时 profile 的截图进程不要访问 macOS 登录钥匙串，避免系统弹窗。
        "--use-mock-keychain",
        "--password-store=basic",
        # 合成的 HTML 不应借截图进程访问内网/外网；本地 file 资源仍可加载。
        "--host-resolver-rules=MAP * ~NOTFOUND",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        "--force-device-scale-factor=1",
        f"--virtual-time-budget={int(budget_ms)}",
        f"--screenshot={out_abs}",
    ]
    if proxy:
        cmd[1:1] = [f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>"]
    cmd.append(page_uri)
    try:
        with _CAPTURE_LOCK:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if proc.returncode != 0 or not os.path.isfile(out_abs):
            detail = (proc.stderr or proc.stdout or "")[-800:]
            raise RuntimeError(f"Chrome 截图失败(exit={proc.returncode}): {detail}")
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def _png_meta(path: str) -> tuple:
    with Image.open(path) as im:
        return im.size


def compose_image_tool(html: str, width=1200, height=800, filename="",
                       _public_id=None, _session_id=None, _user_id=None):
    """把一段 HTML 渲染成 PNG，保存到当前会话 image_output/。

    这是「多元素图片」的推荐路径：文字、卡片、SVG、图表都由 HTML/CSS 精确定位，
    不再依赖文生图模型猜文字和布局。
    """
    if not html or not str(html).strip():
        return {"error": "html 不能为空"}
    html_text = str(html)
    if len(html_text) > _MAX_HTML:
        return {"error": f"html 过大（上限 {_MAX_HTML} 字符）"}
    width = _clamp_side(width, 1200)
    height = _clamp_side(height, 800)
    try:
        ws = _workspace(_public_id, _session_id)
        out_dir = os.path.join(ws, "image_output")
        os.makedirs(out_dir, exist_ok=True)
        name = _safe_name(filename, "composite.png")
        out_path = os.path.join(out_dir, name)
        with tempfile.TemporaryDirectory(prefix="omni-compose-") as tmp:
            page = os.path.join(tmp, "page.html")
            if "<html" not in html_text.lower():
                html_text = ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
                             "<style>html,body{margin:0}</style></head><body>"
                             + html_text + "</body></html>")
            with open(page, "w", encoding="utf-8") as f:
                f.write(html_text)
            _capture_file(page, out_path, width, height, budget_ms=1200)
        w, h = _png_meta(out_path)
        rel = os.path.relpath(out_path, _PROJECT_ROOT)
        return {
            "name": os.path.basename(out_path),
            "path": rel,
            "size": os.path.getsize(out_path),
            "ext": "png",
            "width": w,
            "height": h,
        }
    except Exception as e:
        logger.warning(f"[COMPOSE] 图片合成失败: {e}")
        return {"error": f"图片合成失败: {e}"}


def screenshot_app_tool(app: str, width=1440, height=900,
                        _public_id=None, _session_id=None, _user_id=None):
    """截取当前会话某个应用的 index.html 首屏。

    用真实 Chrome 渲染，支持 Canvas/WebGL/CSS。应用先 save_text 到 apps/{app}/
    index.html，再调用本工具；结果图会进入回答的图片消息。
    """
    app = (app or "").strip()
    if not _APP_RE.match(app):
        return {"error": "应用名不合法：只能使用字母、数字、下划线和短横线"}
    width = _clamp_side(width, 1440)
    height = _clamp_side(height, 900)
    try:
        ws = _workspace(_public_id, _session_id)
        page = os.path.join(ws, "apps", app, "index.html")
        if not os.path.isfile(page):
            return {"error": f"应用页面不存在：apps/{app}/index.html"}
        out_path = os.path.join(ws, "apps", app, "preview.png")
        try:
            from server.net.egress_proxy import get_proxy_url
            _proxy = get_proxy_url("strict")
        except Exception:
            _proxy = ""
        _capture_file(page, out_path, width, height, budget_ms=2600, proxy=_proxy)
        w, h = _png_meta(out_path)
        rel = os.path.relpath(out_path, _PROJECT_ROOT)
        return {
            "name": os.path.basename(out_path),
            "path": rel,
            "size": os.path.getsize(out_path),
            "ext": "png",
            "width": w,
            "height": h,
            "app": app,
        }
    except Exception as e:
        logger.warning(f"[SCREENSHOT] 应用截图失败 app={app}: {e}")
        return {"error": f"应用截图失败: {e}"}


def auto_screenshot_apps(files: list, existing_images: list, public_id: str,
                         session_id: str) -> list:
    """本轮改动了 apps/{app}/index.html 时自动补一张首屏图。

    模型已经显式调用过 screenshot_app 的话，existing_images 里已有 preview.png，
    这里不重复截。失败只记日志，不影响回答。
    """
    import re as _re
    apps = set()
    for f in files or []:
        rel = str((f or {}).get("path") or "").replace("\\", "/")
        m = _re.search(r"/apps/([^/]+)/index\.html$", rel)
        if m:
            apps.add(m.group(1))
    if not apps:
        return []
    have = set()
    for im in existing_images or []:
        rel = str((im or {}).get("path") or "").replace("\\", "/")
        m = _re.search(r"/apps/([^/]+)/preview\.png$", rel)
        if m:
            have.add(m.group(1))
    out = []
    for app in sorted(apps - have):
        r = screenshot_app_tool(app, _public_id=public_id, _session_id=session_id)
        if r and not r.get("error") and r.get("path"):
            out.append(r)
    return out
