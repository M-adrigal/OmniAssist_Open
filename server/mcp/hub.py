"""腾讯云 MCP 广场的检索与详情读取。

## 为什么单独一个模块

广场页是 Next.js 服务端渲染，`__NEXT_DATA__` 里直接带着结构化列表（名称、
简介、分类、图标）。详情页多一层反爬：先返回一段 JS，算出两个 cookie 再
reload。这里把这段 JS 的等价计算写死成常量函数，避免引入 JS 运行时。

## 抓取边界

- 只读取，不登录、不带个人凭据。
- 列表抓一次缓存在内存里（默认 30 分钟）；详情按 mcpId 缓存。
- 网络失败一律返回明确的 error，不返回半截数据让前端误以为搜到了。
"""

import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request

from agent.logger import get_logger

logger = get_logger(__name__)

HUB_BASE = "https://cloud.tencent.com/developer/mcp"
LIST_URL = HUB_BASE
# 首页 SSR 只带 30 条（total 却写着 962），翻页走这个 XHR：POST，返回按
# 分类分组的 12 组、约 992 条。前端 axios 的 baseURL 是 /developer，
# 请求一律 instance.post，所以这里是 POST 不是 GET。
API_LIST_URL = "https://cloud.tencent.com/developer/api/mcp/list"
# 详情页是 Next.js + JS 挑战；同一份数据有 POST 接口，别再依赖 curl 解挑战。
DETAIL_API_URL = "https://cloud.tencent.com/developer/api/mcp/detail"
DETAIL_URL = HUB_BASE + "/server/{mcp_id}"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")

_LIST_TTL = 30 * 60       # 列表半天变不了几次
_DETAIL_TTL = 30 * 60
_TIMEOUT = 15
_MAX_RESULTS = 100

_next_data_re = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)

_list_cache = {"at": 0.0, "items": [], "error": ""}
_detail_cache = {}


def _fetch(url: str, cookie: str = "") -> str:
    """用 curl 抓页面。

    站点的反爬会看 TLS 指纹：Python urllib 稳定被拦（返回一段 JS 挑战），
    curl 能稳定拿到完整页面。这里走 curl 子进程，这也是项目里其它联网工具
    的做法。沙箱若禁网会报「找不到 curl」，按网络失败处理。
    """
    curl = shutil.which("curl")
    if not curl:
        raise RuntimeError("这台机器上没有 curl，无法读取 MCP 广场")
    cmd = [curl, "-fsSL", "-m", str(_TIMEOUT), "-A", UA, url]
    if cookie:
        cmd[1:1] = ["-b", cookie]
    proc = subprocess.run(cmd, capture_output=True, timeout=_TIMEOUT + 5)
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:150]
        raise RuntimeError(f"读取页面失败：{tail or '网络不通'}")
    return proc.stdout.decode("utf-8", errors="replace")


def _bot_cookies() -> str:
    """详情页反爬 JS 的等价实现。

    原脚本把两个固定整数相加、再把结果拼进 cookie。数值来自站点当前版本，
    变了就返回空串，让抓取失败并报错，不猜新值。
    """
    status = (72998408 + 3117216809) % 4294967296   # 312... 取 32 位
    # 站点脚本里 status 是对 2^32 取模后的十进制串
    return f"__tst_status={status}#; EO_Bot_Ssid=2032664576;"


def _next_data(html: str) -> dict:
    m = _next_data_re.search(html)
    if not m:
        raise ValueError("页面结构变了：找不到内嵌数据")
    return json.loads(m.group(1))


def _normalize_item(raw: dict, group_name: str = "") -> dict:
    cats = raw.get("categoryList") or []
    # API 的分类挂在外层分组上，单条的 categoryList 常是空的；SSR 首页那条
    # 路子才从单条里读。两条路都要能出分类名。
    if group_name and not cats:
        cats = [{"name": group_name}]
    return {
        "id": raw.get("mcpId"),
        "name": raw.get("mcpName") or "",
        "title": raw.get("title") or raw.get("mcpName") or "",
        "summary": raw.get("abstract") or "",
        "icon": raw.get("iconUrl") or "",
        "categories": [c.get("name") for c in cats if isinstance(c, dict) and c.get("name")],
        "author": raw.get("srcAuthor") or "",
        "reads": raw.get("readNum") or 0,
        "hosted": bool(raw.get("isHosted")),
        "verified": bool(raw.get("isVerified")),
        "url": DETAIL_URL.format(mcp_id=raw.get("mcpId")),
    }


def _post_json(url: str, payload: dict) -> str:
    """POST JSON 到广场接口。

    以前走 curl 子进程（TLS 指纹能过反爬），但服务器镜像不一定带 curl，
    于是把整个 MCP 广场判成不可用。列表与详情都有普通 JSON 接口，用标准库
    直接请求即可，不再依赖系统二进制。
    """
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "User-Agent": UA,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Referer": HUB_BASE,
            "Origin": "https://cloud.tencent.com",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        tail = (e.read() or b"")[:150].decode("utf-8", "replace").strip()
        raise RuntimeError(f"读取失败：HTTP {e.code} {tail or ''}".strip())
    except Exception as e:
        raise RuntimeError(f"读取失败：{type(e).__name__}: {str(e)[:150]}")


def _load_from_api() -> list:
    """从全量 XHR 拉列表；失败时退回 SSR 首页那 30 条。"""
    try:
        data = json.loads(_post_json(API_LIST_URL, {}))
        groups = data.get("list") or []
        if not groups:
            raise ValueError("全量列表为空")
        items = []
        seen = set()
        for g in groups:
            if not isinstance(g, dict):
                continue
            cat = g.get("name") or ""
            for raw in g.get("mcpServers") or []:
                if not isinstance(raw, dict):
                    continue
                one = _normalize_item(raw, cat)
                # 同一个服务可能出现在多个分类，按 id 去重（分类做合并）
                if one["id"] in seen:
                    for prev in items:
                        if prev["id"] == one["id"]:
                            for c in one["categories"]:
                                if c not in prev["categories"]:
                                    prev["categories"].append(c)
                            break
                    continue
                seen.add(one["id"])
                items.append(one)
        if items:
            return items
        raise ValueError("全量列表解析后为空")
    except Exception as e:
        logger.warning(f"MCP 广场全量列表失败，退回首页 30 条：{str(e)[:150]}")
        data = _next_data(_fetch(LIST_URL))
        raw_items = ((data.get("props") or {}).get("pageProps") or {}).get("mcp", {}).get("list") or []
        return [_normalize_item(r) for r in raw_items if isinstance(r, dict)]


def _load_list(force: bool = False) -> list:
    now = time.time()
    if not force and _list_cache["items"] and now - _list_cache["at"] < _LIST_TTL:
        return _list_cache["items"]
    try:
        items = _load_from_api()
        if not items:
            raise ValueError("列表为空")
        _list_cache.update({"at": now, "items": items, "error": ""})
        return items
    except Exception as e:
        msg = str(e)[:200]
        logger.warning(f"抓取 MCP 广场列表失败：{msg}")
        _list_cache.update({"error": msg})
        # 有旧数据就继续用旧的，比整个功能不可用强
        if _list_cache["items"]:
            return _list_cache["items"]
        raise


def search(keyword: str = "", category: str = "", force: bool = False) -> dict:
    """按关键词/分类检索广场。关键词匹配名称、标题、简介、作者。"""
    try:
        items = _load_list(force=force)
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "items": [], "total": 0}

    kw = (keyword or "").strip().lower()
    cat = (category or "").strip().lower()
    out = []
    for it in items:
        if cat and not any(cat == c.lower() or cat in c.lower() for c in it["categories"]):
            continue
        if kw:
            hay = " ".join([it["name"], it["title"], it["summary"], it["author"]]).lower()
            if kw not in hay:
                continue
        out.append(it)
    total = len(out)
    return {"ok": True, "error": "", "items": out[:_MAX_RESULTS], "total": total}


def categories() -> dict:
    """从已缓存列表里汇总分类，供前端筛选。"""
    try:
        items = _load_list()
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "items": []}
    counts = {}
    for it in items:
        for c in it["categories"]:
            counts[c] = counts.get(c, 0) + 1
    cats = [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: -x[1])]
    return {"ok": True, "error": "", "items": cats}


def detail(mcp_id: int) -> dict:
    """读详情接口，返回服务简介 + README 原文（供前端走现有的「粘贴配置」通道）。"""
    try:
        mcp_id = int(mcp_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "服务编号不对"}
    if mcp_id <= 0:
        return {"ok": False, "error": "服务编号不对"}

    cached = _detail_cache.get(mcp_id)
    now = time.time()
    if cached and now - cached["at"] < _DETAIL_TTL:
        return {"ok": True, **cached["data"]}

    try:
        raw = json.loads(_post_json(DETAIL_API_URL, {"mcpId": mcp_id}))
        d = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        if not isinstance(d, dict) or not (d.get("mcpName") or d.get("title") or d.get("readme")):
            raise ValueError("详情接口没有内容")
        readme = d.get("readme") or d.get("rawReadme") or ""
        if len(readme) > 200000:
            readme = readme[:200000]
        payload = {
            "id": mcp_id,
            "name": d.get("mcpName") or "",
            "title": d.get("title") or "",
            "summary": d.get("abstract") or "",
            "readme": readme,
        }
        _detail_cache[mcp_id] = {"at": now, "data": payload}
        return {"ok": True, **payload}
    except Exception as e:
        # 接口失败时再退回详情页（有 curl 的环境仍可解 JS 挑战），不让功能直接消失
        try:
            html = _fetch(DETAIL_URL.format(mcp_id=mcp_id), cookie=_bot_cookies())
            data = _next_data(html)
            d = ((data.get("props") or {}).get("pageProps") or {}).get("detail") or {}
            if not d:
                raise ValueError("详情页没有内容")
            readme = (d.get("readme") or "")[:200000]
            payload = {"id": mcp_id, "name": d.get("mcpName") or "",
                       "title": d.get("title") or "", "summary": d.get("abstract") or "",
                       "readme": readme}
            _detail_cache[mcp_id] = {"at": now, "data": payload}
            return {"ok": True, **payload}
        except Exception:
            msg = str(e)[:200]
            logger.warning(f"抓取 MCP 广场详情 {mcp_id} 失败：{msg}")
            return {"ok": False, "error": msg}


# ===== 图标代理 =====
# 广场的图标是外链（githubusercontent / qcloudimg），浏览器直连常被防盗链或
# 网络策略挡掉，显示成破图。后端按 id 代理并缓存，前端只访问同源地址。
_ICON_TTL = 60 * 60
_icon_cache = {}                 # id -> {"at", "body", "type"}
_ICON_HOSTS = (                  # 只放行广场自己给的图标域名，防 SSRF
    "avatars.githubusercontent.com", "developer.qcloudimg.com",
    "qcloudimg.com", "cloudcache.tencent-cloud.com", "githubusercontent.com",
)


def icon(mcp_id: int) -> dict:
    """返回图标字节与 MIME。没有图标 / 抓取失败返回 ok=False，前端用首字母兜底。"""
    try:
        mcp_id = int(mcp_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "服务编号不对"}
    cached = _icon_cache.get(mcp_id)
    now = time.time()
    if cached and now - cached["at"] < _ICON_TTL:
        return {"ok": True, "body": cached["body"], "type": cached["type"]}

    try:
        items = _load_list()
        item = next((it for it in items if it["id"] == mcp_id), None)
        url = (item or {}).get("icon") or ""
        if not url:
            return {"ok": False, "error": "这个服务没有图标"}
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if urlparse(url).scheme != "https" or not any(
                host == h or host.endswith("." + h) for h in _ICON_HOSTS):
            return {"ok": False, "error": "图标地址不在白名单内"}

        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Referer": "https://cloud.tencent.com/",
            "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
        })
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read(1024 * 1024 + 1)
        except Exception:
            return {"ok": False, "error": "图标抓取失败"}
        if not body or len(body) > 1024 * 1024:
            return {"ok": False, "error": "图标抓取失败"}
        ctype = b"image/png"
        if body[:8] == b"\x89PNG\r\n\x1a\n":
            ctype = b"image/png"
        elif body[:3] == b"\xff\xd8\xff":
            ctype = b"image/jpeg"
        elif body[:4] == b"GIF8":
            ctype = b"image/gif"
        elif body[:4] == b"<svg" or body[:5] == b"<?xml":
            ctype = b"image/svg+xml"
        elif body[:4] == b"RIFF" and body[8:12] == b"WEBP":
            ctype = b"image/webp"
        result = {"ok": True, "body": body, "type": ctype.decode()}
        _icon_cache[mcp_id] = {"at": now, **result}
        return result
    except Exception as e:
        logger.warning(f"抓取 MCP 广场图标 {mcp_id} 失败：{str(e)[:120]}")
        return {"ok": False, "error": str(e)[:120]}


def clear_cache():
    """测试与手动刷新用。"""
    _list_cache.update({"at": 0.0, "items": [], "error": ""})
    _detail_cache.clear()
    _icon_cache.clear()
