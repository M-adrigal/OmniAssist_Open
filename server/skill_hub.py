"""SkillHub 技能广场（skillhub.cn）的检索、详情与安装。

## 为什么用它的公开接口而不是抓 HTML

skillhub.cn 是客户端渲染的 SPA（服务端只返回一个 7KB 的壳），页面里没有
可解析的列表。它自己的前端调用的是 `https://api.skillhub.cn/api/...`，
这几个接口是公开只读的，返回结构化 JSON —— 解析 HTML 反而是在赌别人的
构建产物，这里直接用接口，并把它当成「外部不可信数据」处理。

## 抓取边界

- 只读公开接口，不带用户的任何凭据；付费技能不下载（见下）。
- 列表 30 分钟缓存，详情按 slug 缓存；搜索词也进缓存键。
- 网络失败返回带 code 的错误，不返回半截数据让前端误以为搜到了。

## 安装的安全边界

下载回来的 zip **不直接落盘**，而是交给 `server/skill_install.py` 走与
用户上传完全相同的链路：zip 安全解压（路径穿越/符号链接/炸弹）、结构校验、
风险扫描（P0 拦截 / P1 待确认）、只写 `user_skills` 表。

付费技能（`labels.pricing_type`）一律拒绝安装：平台没有完成支付流程，
直接下载等于绕过作者的付费墙。详情里会明确告诉用户「去站点购买后
再上传」。
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from agent.logger import get_logger

logger = get_logger("skill_hub")

API_BASE = "https://api.skillhub.cn"
LIST_PATH = "/api/skills"
CATEGORIES_PATH = "/api/v1/categories"
DETAIL_PATH = "/api/v1/skills/{slug}"
DOWNLOAD_PATH = "/api/v1/download"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")

_TIMEOUT = 20
_LIST_TTL = 30 * 60          # 列表变化不频繁，半小时足够
_DETAIL_TTL = 30 * 60
_MAX_PAGE_SIZE = 50
_MAX_ZIP_BYTES = 10 * 1024 * 1024     # 与上传上限一致
_MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_DESC_FALLBACK = 900     # 派生 description 时的长度上限（留给 frontmatter 校验余量）

# 图标只允许从这些域取，避免被详情里的任意 URL 当成 SSRF 跳板。
_ICON_HOST_SUFFIXES = (
    "myqcloud.com", "tencent-cloud.com", "tencent-cloud.cn",
    "skillhub.cn", "qcloud.com",
)

_SORT_MAP = {
    "score": ("score", "desc"),
    "downloads": ("downloads", "desc"),
    "stars": ("stars", "desc"),
    "updated": ("updated_at", "desc"),
    "new": ("created_at", "desc"),
}

_list_cache = {}     # key -> {"at": float, "data": dict}
_detail_cache = {}   # key -> {"at": float, "data": dict}
_categories_cache = {"at": 0.0, "data": None}


class HubError(Exception):
    """广场接口不可用 / 数据不合法。code 供前端区分展示。"""

    def __init__(self, message: str, code: str = "hub_unavailable"):
        super().__init__(message)
        self.code = code


# ===== HTTP =====

def _get(url: str, *, timeout: int = _TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise HubError("技能不存在（可能已被下架）", code="not_found")
        raise HubError(f"SkillHub 接口返回 {e.code}", code="hub_http")
    except urllib.error.URLError as e:
        raise HubError(f"连不上 SkillHub：{getattr(e, 'reason', e)}", code="hub_network")
    except TimeoutError:
        raise HubError("SkillHub 响应超时", code="hub_timeout")


def _get_json(url: str) -> dict:
    raw = _get(url)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HubError("SkillHub 返回的不是合法 JSON", code="hub_bad_json")
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        raise HubError(str(data.get("message") or "SkillHub 返回错误"), code="hub_api")
    return data


# ===== 数据整形 =====

def _text(v, limit: int = 0) -> str:
    s = str(v or "").strip()
    return s[:limit] if limit else s


def _is_paid(item: dict) -> bool:
    labels = item.get("labels") or {}
    return bool(labels.get("pricing_type"))


def _needs_key(item: dict) -> bool:
    labels = item.get("labels") or {}
    return str(labels.get("requires_api_key") or "").lower() == "true"


def _item_shape(s: dict, installed: set) -> dict:
    ns = s.get("namespace") or {}
    slug = _text(s.get("slug"))
    handle = _text(ns.get("handle") or ns.get("displayName"))
    publisher = s.get("publisher") or {}
    return {
        "slug": slug,
        "namespace": handle,
        "canonical": _text(ns.get("canonicalName") or (f"@{handle}/{slug}" if handle else slug)),
        "name": _text(s.get("name") or s.get("displayName") or slug, 120),
        "description": _text(s.get("description_zh") or s.get("description"), 600),
        "category": _text(s.get("category")),
        "categories": [_text(c.get("name")) for c in (s.get("subCategories") or [])][:6],
        "version": _text(s.get("version")),
        "downloads": int(s.get("downloads") or 0),
        "stars": int(s.get("stars") or 0),
        "score": int(s.get("score") or 0),
        "publisher": _text(publisher.get("name") or s.get("ownerName")),
        "verified": bool(s.get("verified") or publisher.get("verified")),
        "paid": _is_paid(s),
        "requires_api_key": _needs_key(s),
        "icon": bool(s.get("iconUrl")),
        # 安装后落库的是 frontmatter 里的 name，通常等于 slug；两者任一命中都算已装
        "installed": bool(slug and (slug in installed or _text(s.get("name")) in installed)),
    }


def _installed_names(user_id: int) -> set:
    try:
        from server.database import get_user_skills
        return {r["skill_name"] for r in get_user_skills(user_id)}
    except Exception:
        return set()


# ===== 列表 / 分类 / 详情 =====

def search(q: str = "", category: str = "", sort: str = "score",
           page: int = 1, page_size: int = 20, *, user_id: int = 0,
           force: bool = False) -> dict:
    """按关键词/分类检索广场技能。结果按 30 分钟缓存。"""
    q = _text(q, 60)
    category = _text(category, 40)
    sort_key = sort if sort in _SORT_MAP else "score"
    try:
        page = max(1, int(page))
        page_size = min(_MAX_PAGE_SIZE, max(1, int(page_size)))
    except (TypeError, ValueError):
        page, page_size = 1, 20
    sort_by, order = _SORT_MAP[sort_key]

    key = (q, category, sort_key, page, page_size)
    hit = _list_cache.get(key)
    now = time.time()
    if hit and not force and now - hit["at"] < _LIST_TTL:
        data = hit["data"]
    else:
        params = {
            "page": str(page), "pageSize": str(page_size),
            "sortBy": sort_by, "order": order,
        }
        if q:
            params["keyword"] = q
        if category:
            params["category"] = category
        url = API_BASE + LIST_PATH + "?" + urllib.parse.urlencode(params)
        raw = _get_json(url)
        payload = raw.get("data") or {}
        skills = payload.get("skills") or []
        data = {
            "items": [_item_shape(s, set()) for s in skills],
            "total": int(payload.get("total") or 0),
            "page": page,
            "page_size": page_size,
        }
        _list_cache[key] = {"at": now, "data": data}
        # 缓存只留最近 80 个键，防止用户狂搜把内存撑大
        if len(_list_cache) > 80:
            for k in sorted(_list_cache, key=lambda k: _list_cache[k]["at"])[:20]:
                _list_cache.pop(k, None)

    # installed 与用户相关，不能进缓存：每次按当前用户重算
    if user_id:
        installed = _installed_names(user_id)
        data = {**data, "items": [
            {**it, "installed": bool(it["slug"]) and (
                it["slug"] in installed or it["name"] in installed)}
            for it in data["items"]]}
    return {**data, "cached": bool(hit) and not force}


def categories() -> list:
    now = time.time()
    if _categories_cache["data"] and now - _categories_cache["at"] < _LIST_TTL:
        return _categories_cache["data"]
    raw = _get_json(API_BASE + CATEGORIES_PATH)
    items = []
    for c in (raw.get("items") or []):
        if not c.get("active", True):
            continue
        items.append({
            "key": _text(c.get("key")),
            "name": _text(c.get("name") or c.get("key")),
            "sort": int(c.get("sortOrder") or 0),
        })
    items.sort(key=lambda x: x["sort"])
    _categories_cache.update({"at": now, "data": items})
    return items


def detail(slug: str, namespace: str = "", *, force: bool = False) -> dict:
    """技能详情：简介、版本、文件数、安全报告、是否付费。"""
    slug = _text(slug, 120)
    namespace = _text(namespace, 120)
    if not slug:
        raise HubError("缺少 slug", code="bad_request")
    key = (slug, namespace)
    hit = _detail_cache.get(key)
    now = time.time()
    if hit and not force and now - hit["at"] < _DETAIL_TTL:
        return {**hit["data"], "cached": True}

    params = {"namespace": namespace} if namespace else {}
    url = API_BASE + DETAIL_PATH.format(slug=urllib.parse.quote(slug, safe=""))
    if params:
        url += "?" + urllib.parse.urlencode(params)
    raw = _get_json(url)
    s = raw.get("skill") or {}
    ns = raw.get("namespace") or {}
    handle = _text(ns.get("handle") or ns.get("displayName") or namespace)
    publisher = raw.get("publisher") or {}
    latest = raw.get("latestVersion") or {}
    stats = s.get("stats") or {}
    reports = []
    for name, rep in (raw.get("securityReports") or {}).items():
        reports.append({
            "vendor": _text(name),
            "status": _text(rep.get("status")),
            "text": _text(rep.get("statusText")),
            "url": _text(rep.get("reportUrl")),
        })
    files = []
    try:
        files = _files(slug, namespace)
    except HubError:
        files = []      # 文件列表拿不到不该让详情整页失败

    data = {
        "slug": slug,
        "namespace": handle,
        "canonical": _text(ns.get("canonicalName") or (f"@{handle}/{slug}" if handle else slug)),
        "name": _text(s.get("displayName") or slug, 120),
        "description": _text(s.get("summary_zh") or s.get("summary"), 1200),
        "overview": _text(s.get("overviewMd"), 20000),
        "category": _text(s.get("category")),
        "categories": [_text(c.get("name")) for c in (s.get("subCategories") or [])][:8],
        "version": _text(latest.get("version") or s.get("version")),
        "changelog": _text(latest.get("changelog"), 500),
        "downloads": int(stats.get("downloads") or s.get("downloads") or 0),
        "stars": int(stats.get("stars") or s.get("stars") or 0),
        "publisher": _text(publisher.get("name")),
        "verified": bool(s.get("isAuthorVerified") or publisher.get("verified")),
        "paid": _is_paid(s),
        "requires_api_key": _needs_key(s),
        "icon": bool(s.get("iconUrl")),
        "icon_url": _text(s.get("iconUrl"), 500),
        "files": [{"path": _text(f.get("path"), 300), "size": int(f.get("size") or 0)}
                  for f in files][:200],
        "files_count": len(files),
        "security": reports,
        "source_url": _text(s.get("sourceUrl"), 500),
    }
    _detail_cache[key] = {"at": now, "data": data}
    if len(_detail_cache) > 200:
        for k in sorted(_detail_cache, key=lambda k: _detail_cache[k]["at"])[:50]:
            _detail_cache.pop(k, None)
    return {**data, "cached": False}


def _files(slug: str, namespace: str = "") -> list:
    params = {"namespace": namespace} if namespace else {}
    url = API_BASE + f"/api/v1/skills/{urllib.parse.quote(slug, safe='')}/files"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    raw = _get_json(url)
    return raw.get("files") or []


# ===== 图标（代理，避免 CSP 与跨域）=====

def icon(slug: str, namespace: str = "") -> tuple:
    """返回 (bytes, content_type)。只取白名单域名下的图标。"""
    slug = _text(slug, 120)
    namespace = _text(namespace, 120)
    icon_url = ""
    hit = _detail_cache.get((slug, namespace))
    if hit:
        icon_url = hit["data"].get("icon_url") or ""
    if not icon_url:
        params = {"namespace": namespace} if namespace else {}
        url = API_BASE + DETAIL_PATH.format(slug=urllib.parse.quote(slug, safe=""))
        if params:
            url += "?" + urllib.parse.urlencode(params)
        raw = _get_json(url)
        icon_url = _text(((raw.get("skill") or {}).get("iconUrl")), 500)

    parsed = urllib.parse.urlparse(icon_url or "")
    if parsed.scheme != "https" or not parsed.hostname:
        raise HubError("没有可用的图标", code="no_icon")
    host = parsed.hostname.lower()
    if not any(host == suf or host.endswith("." + suf) for suf in _ICON_HOST_SUFFIXES):
        raise HubError("图标域名不在白名单内", code="icon_blocked")

    # 原图常是 1MB 的 1024x1024 PNG，列表一页 20 张就 20MB。腾讯云 COS 支持
    # 即时缩略图（实测 1MB → 8.5KB），优先取缩略图，失败再退回原图。
    candidates = [icon_url]
    if "myqcloud.com" in host:
        sep = "&" if "?" in icon_url else "?"
        candidates.insert(0, icon_url + sep + "imageMogr2/thumbnail/96x96")

    last_err = None
    for u in candidates:
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
                ctype = (r.headers.get("Content-Type") or "image/png").split(";")[0].strip()
                if not ctype.startswith("image/"):
                    raise HubError("图标不是图片", code="icon_blocked")
                data = r.read(_MAX_ICON_BYTES + 1)
        except HubError:
            raise
        except Exception as e:
            last_err = e
            continue
        if len(data) > _MAX_ICON_BYTES:
            raise HubError("图标过大", code="icon_blocked")
        return data, ctype
    raise HubError(f"读取图标失败：{str(last_err)[:80]}", code="icon_failed")


# ===== 安装 =====

def download(slug: str, namespace: str = "", version: str = "") -> bytes:
    """下载技能 zip。付费技能不下载（返回 HubError code=paid）。"""
    slug = _text(slug, 120)
    namespace = _text(namespace, 120)
    version = _text(version, 40)
    if not slug:
        raise HubError("缺少 slug", code="bad_request")

    info = detail(slug, namespace)
    if info.get("paid"):
        raise HubError(
            "这是付费技能，平台没有完成支付流程，不能直接安装。"
            "可以到 SkillHub 页面购买后导出，再通过「上传技能」安装。",
            code="paid",
        )

    params = {"slug": slug}
    if namespace:
        params["namespace"] = namespace
    if version:
        params["version"] = version
    url = API_BASE + DOWNLOAD_PATH + "?" + urllib.parse.urlencode(params)

    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT * 2) as r:
            declared = int(r.headers.get("Content-Length") or 0)
            if declared > _MAX_ZIP_BYTES:
                raise HubError(
                    f"技能包 {declared // (1024 * 1024)}MB 超过 "
                    f"{_MAX_ZIP_BYTES // (1024 * 1024)}MB 上限", code="too_big")
            data = r.read(_MAX_ZIP_BYTES + 1)
    except HubError:
        raise
    except urllib.error.HTTPError as e:
        if e.code in (401, 402, 403):
            raise HubError("该技能需要登录或付费，无法直接下载", code="paid")
        raise HubError(f"下载技能包失败：HTTP {e.code}", code="download_failed")
    except Exception as e:
        raise HubError(f"下载技能包失败：{str(e)[:80]}", code="download_failed")
    if len(data) > _MAX_ZIP_BYTES:
        raise HubError("技能包超过大小上限", code="too_big")
    return data


def install(user_id: int, slug: str, namespace: str = "",
            version: str = "", *, acknowledge: bool = False) -> dict:
    """从广场安装技能：下载 → 与上传同一条校验链路 → 写库。"""
    from server.skill_install import InstallError, install_zip_bytes

    info = detail(slug, namespace)
    raw = download(slug, namespace, version)
    try:
        result = install_zip_bytes(
            user_id, raw, acknowledge=acknowledge, source="hub",
            truncate_description=True,
            derive_name_from=info.get("slug") or slug,
            description_fallback=(info.get("description") or "")[:MAX_DESC_FALLBACK],
        )
    except InstallError as e:
        if e.code == "blocked":
            raise          # P0：路由要带 findings 返回 400
        raise HubError(str(e), code=e.code)
    result["hub"] = {
        "slug": info.get("slug"),
        "canonical": info.get("canonical"),
        "version": info.get("version"),
        "publisher": info.get("publisher"),
        "verified": info.get("verified"),
    }
    logger.info(
        f"从 SkillHub 安装技能 (user={user_id}, slug={info.get('canonical')}, "
        f"version={info.get('version')}, status={result.get('status')})"
    )
    return result
