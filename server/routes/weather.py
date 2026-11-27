"""登录页天气背景的数据接口。

设计要点
--------
- **公开端点**：登录页在未认证状态下就要调用，故列入 AUTH_WHITELIST。
- **按城市缓存 5 分钟**：天气是城市级信息，朝阳和海淀没有区别。缓存让
  「100 个用户各自轮询」在上游只体现为「每 5 分钟一次」，不会超免费额度。
- **不引入新依赖**：上游全部走 urllib。ipwho.is 提供 IP→经纬度，Open-Meteo
  提供天气，两者都无需注册和 key。
- **两个天气源**：open-meteo 精度高但**在国内网络下连不上**（TLS 握手超时），
  wttr.in 是同一网络的备胎。失败的那个下次排到后面，不再每次都先等一次超时。
- **永不抛 500**：登录页背景取不到天气应当是「保持上一次的画面」，不是白屏。
  上游失败时依次降级：过期缓存 → 默认城市 → 静态兜底值。
- **WEATHER_MOCK**：没有外网时强制返回指定天象，用于界面调试与自动化测试。

返回字段是前端契约，改名前先看 scripts/test_weather_api.py。
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from fastapi import APIRouter, Request

router = APIRouter(prefix="/api/weather", tags=["weather"])

CACHE_TTL = int(os.environ.get("WEATHER_CACHE_TTL", "300") or 300)
UPSTREAM_TIMEOUT = float(os.environ.get("WEATHER_TIMEOUT", "4") or 4)

FALLBACK_LAT = float(os.environ.get("WEATHER_FALLBACK_LAT", "39.9042") or 39.9042)
FALLBACK_LON = float(os.environ.get("WEATHER_FALLBACK_LON", "116.4074") or 116.4074)
FALLBACK_CITY = os.environ.get("WEATHER_FALLBACK_CITY", "北京")

MOCK_SKY = (os.environ.get("WEATHER_MOCK") or "").strip().lower()
MOCK_CLOUD = os.environ.get("WEATHER_MOCK_CLOUD")
MOCK_IS_DAY = os.environ.get("WEATHER_MOCK_IS_DAY")

# WMO 天气代码 → 内部天象枚举。
# 内部枚举是天象层的唯一输入，前端不再自己解释 WMO 代码：
# 以后换数据源（和风、心知）只改这张表，前端一行不动。
_WMO_TO_SKY = {
    0: "clear",   1: "clear",
    2: "partly",
    3: "overcast",
    45: "fog",    48: "fog",
    51: "drizzle", 53: "drizzle", 55: "drizzle", 56: "drizzle", 57: "drizzle",
    61: "rain",   63: "rain",   66: "rain",   67: "rain",   80: "rain", 81: "rain",
    65: "heavy_rain", 82: "heavy_rain",
    71: "snow",   73: "snow",   75: "snow",   77: "snow",   85: "snow", 86: "snow",
    95: "thunder", 96: "thunder", 99: "thunder",
}

SKY_VALUES = (
    "clear", "partly", "overcast", "fog",
    "drizzle", "rain", "heavy_rain", "snow", "thunder",
)

# wttr.in 用的是 WWO（WorldWeatherOnline）代码，和 WMO 不是一套：
# 113 晴 / 116 多云 / 119 阴 / 143 雾 ……，数值区间完全错开，
# 拿 WMO 表去查只会全部落到 overcast。所以单独一张表。
_WWO_TO_SKY = {
    113: "clear",
    116: "partly",
    119: "overcast", 122: "overcast",
    143: "fog", 248: "fog", 260: "fog",
    185: "drizzle", 263: "drizzle", 266: "drizzle", 281: "drizzle", 284: "drizzle",
    293: "rain", 296: "rain", 299: "rain", 302: "rain", 305: "rain",
    311: "rain", 314: "rain", 353: "rain", 356: "rain",
    308: "heavy_rain", 359: "heavy_rain",
    179: "snow", 182: "snow", 227: "snow", 230: "snow", 317: "snow", 320: "snow",
    323: "snow", 326: "snow", 329: "snow", 332: "snow", 335: "snow", 338: "snow",
    350: "snow", 362: "snow", 365: "snow", 368: "snow", 371: "snow",
    374: "snow", 377: "snow",
    200: "thunder", 386: "thunder", 389: "thunder", 392: "thunder", 395: "thunder",
}

# 上次成功的天气源排最前。国内网络下 open-meteo 时常握手超时，
# 不记这个的话，每次缓存过期的第一个访客都要白等一次 4 秒超时。
_PROVIDER_FIRST = os.environ.get("WEATHER_PROVIDER", "open-meteo").strip() or "open-meteo"
# 刚挂掉的源在这么久之内排到后面，避免每轮都先等它一次超时；
# 但**只是排后面，没有拉黑**——网络是抖的，600 秒后照样先试它。
_PROVIDER_DOWN_UNTIL: dict = {}
_PROVIDER_DOWN_TTL = 600

# 缓存：{ "39.90,116.41": (写入时刻, payload) }
_cache: dict = {}
_cache_lock = threading.Lock()
_STALE_MAX = 6 * 3600  # 超过 6 小时的旧数据不再当兜底，宁可回默认城市


def _http_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "OmniAssist/1.0 (+weather-bg)"})
    with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _client_ip(request: Request) -> str:
    """取客户端真实 IP。放在反向代理后时取 X-Forwarded-For 的第一段。"""
    fwd = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or ""
    raw = fwd.split(",")[0].strip() if fwd else ""
    if not raw:
        raw = getattr(request.client, "host", "") or ""
    return raw


def _is_routable(ip: str) -> bool:
    """只对公网地址做定位查询。内网/本机地址查出来的是机房位置，没有意义。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        return False
    # IPv4-mapped IPv6（::ffff:1.2.3.4）按内层地址判断
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return not (mapped.is_private or mapped.is_loopback or mapped.is_reserved)
    return True


def _cache_get(key: str, allow_stale: bool = False):
    with _cache_lock:
        hit = _cache.get(key)
    if not hit:
        return None
    ts, payload = hit
    age = time.time() - ts
    if age <= CACHE_TTL:
        return payload, age
    if allow_stale and age <= _STALE_MAX:
        return payload, age
    return None


def _cache_put(key: str, payload: dict) -> None:
    with _cache_lock:
        if len(_cache) > 512:
            _cache.clear()
        _cache[key] = (time.time(), payload)


def _resolve_location(ip: str):
    """IP → 城市与经纬度。失败返回 None，由调用方降级。

    `lang=zh-CN` 是接口自带的参数：不带它返回的是 "Nanchang" / "Jiangxi Sheng"，
    带上是「南昌」/「江西省」。用它而不是自己维护一张拼音→中文的表——
    表永远不全，而登录页左上角要显示的就是这两个字段。
    """
    if not _is_routable(ip):
        return None
    try:
        data = _http_json("https://ipwho.is/" + urllib.parse.quote(ip, safe="") + "?lang=zh-CN")
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("success"):
        return None
    lat, lon = data.get("latitude"), data.get("longitude")
    if lat is None or lon is None:
        return None
    try:
        tz = data.get("timezone") or {}
        return {
            "lat": float(lat),
            "lon": float(lon),
            "city": data.get("city") or "",
            "region": data.get("region") or "",
            "country": data.get("country") or "",
            # 时区跟着位置走：wttr 不返回时区，只有经纬度还得自己算昼夜，
            # 所以定位这一步顺手把时区带下来，别让天气源再去猜
            "tz": (tz.get("id") or "") if isinstance(tz, dict) else "",
            "tz_offset": (tz.get("offset") if isinstance(tz, dict) else None),
        }
    except (TypeError, ValueError):
        return None


def _fetch_openmeteo(lat: float, lon: float) -> dict:
    query = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,weather_code,is_day,cloud_cover,precipitation",
        "timezone": "auto",
    })
    data = _http_json("https://api.open-meteo.com/v1/forecast?" + query)
    cur = data.get("current") or {}
    try:
        code = int(cur.get("weather_code") or 0)
    except (TypeError, ValueError):
        code = 0
    return {
        "temp": cur.get("temperature_2m"),
        "code": code,
        "sky": _WMO_TO_SKY.get(code, "overcast"),
        "cloud": int(cur.get("cloud_cover") or 0),
        "is_day": int(cur.get("is_day") or 0),
        "precip": cur.get("precipitation") or 0.0,
        "observed": cur.get("time") or "",
        "timezone": data.get("timezone") or "",
        "utc_offset": data.get("utc_offset_seconds") or 0,
    }


def _clock_minutes(text) -> int | None:
    """"06:47 AM" → 407。看不懂就返回 None，由调用方退回「白天」。"""
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])\s*$", str(text or ""))
    if not m:
        return None
    hour, minute = int(m.group(1)) % 12, int(m.group(2))
    if m.group(3).upper() == "PM":
        hour += 12
    return hour * 60 + minute


def _is_daylight(astronomy: dict, tz_offset, now=None) -> int:
    """按日出日落算昼夜。

    wttr.in 不给 is_day，只给当天的 sunrise/sunset（当地钟点）。
    不知道时区时按服务器本地时间估——同一台机器上差不了几小时，
    比「永远当白天」好，比「按 6~18 点硬切」准。
    """
    rise = _clock_minutes((astronomy or {}).get("sunrise"))
    fall = _clock_minutes((astronomy or {}).get("sunset"))
    if rise is None or fall is None:
        return 1
    if tz_offset is None:
        tz_offset = int(time.timezone * -1) or 0
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    local = moment + datetime.timedelta(seconds=int(tz_offset))
    mins = local.hour * 60 + local.minute
    return 1 if rise <= mins < fall else 0


def _fetch_wttr(loc: dict) -> dict:
    """备胎天气源。wttr.in 接收经纬度，返回 WWO 代码、气温、云量与当天日出日落。"""
    url = f"https://wttr.in/{loc['lat']:.4f},{loc['lon']:.4f}?format=j1"
    data = _http_json(url)
    conds = data.get("current_condition") or []
    if not conds:
        raise ValueError("wttr 返回体里没有 current_condition")
    cur = conds[0]
    try:
        code = int(cur.get("weatherCode") or 0)
    except (TypeError, ValueError):
        code = 0
    days = data.get("weather") or [{}]
    astro = (days[0].get("astronomy") or [{}])[0]
    try:
        temp = float(cur.get("temp_C"))
    except (TypeError, ValueError):
        temp = None
    try:
        cloud = int(cur.get("cloudcover") or 0)
    except (TypeError, ValueError):
        cloud = 0
    try:
        precip = float(cur.get("precipMM") or 0.0)
    except (TypeError, ValueError):
        precip = 0.0
    return {
        "temp": temp,
        "code": code,
        "sky": _WWO_TO_SKY.get(code, "overcast"),
        "cloud": cloud,
        "is_day": _is_daylight(astro, loc.get("tz_offset")),
        "precip": precip,
        "observed": cur.get("observation_time") or "",
        "timezone": loc.get("tz") or "",
        "utc_offset": loc.get("tz_offset") or 0,
    }


def _provider_order() -> tuple:
    """先试哪个源。上次成功的优先；刚挂掉的让位给另一个。"""
    first = _PROVIDER_FIRST if _PROVIDER_FIRST in ("open-meteo", "wttr") else "open-meteo"
    other = "wttr" if first == "open-meteo" else "open-meteo"
    if _PROVIDER_DOWN_UNTIL.get(first, 0) > time.time():
        return (other, first)
    return (first, other)


def _fetch_weather(loc: dict) -> dict:
    """依次尝试两个源，全挂才抛给调用方去走缓存兜底。

    顺序会随结果自己调整：某个源超时后在 10 分钟内排到后面，
    另一个顶上来；它恢复后（下一次它先试并且成功）再换回来。
    """
    global _PROVIDER_FIRST
    error = None
    for name in _provider_order():
        try:
            out = (_fetch_openmeteo(loc["lat"], loc["lon"]) if name == "open-meteo"
                   else _fetch_wttr(loc))
        except Exception as exc:  # noqa: BLE001 —— 换源继续，最后没源了才抛
            _PROVIDER_DOWN_UNTIL[name] = time.time() + _PROVIDER_DOWN_TTL
            error = exc
            continue
        _PROVIDER_DOWN_UNTIL.pop(name, None)
        _PROVIDER_FIRST = name
        out["provider"] = name
        return out
    raise error


def _default_payload(reason: str) -> dict:
    """所有上游都不可用时的兜底。宁可是一个平稳的晴天，也不要白屏。"""
    return {
        "ok": True,
        "source": reason,
        "provider": "",
        "city": FALLBACK_CITY,
        "region": "",
        "country": "",
        "lat": FALLBACK_LAT,
        "lon": FALLBACK_LON,
        "temp": None,
        "code": 0,
        "sky": "clear",
        "cloud": 0,
        "is_day": 1,
        "precip": 0.0,
        "observed": "",
        "timezone": "",
        "utc_offset": 0,
        "fetched_at": int(time.time()),
    }


def _mock_payload() -> dict:
    sky = MOCK_SKY if MOCK_SKY in SKY_VALUES else "clear"
    try:
        cloud = int(MOCK_CLOUD) if MOCK_CLOUD is not None else (0 if sky == "clear" else 60)
    except (TypeError, ValueError):
        cloud = 60
    try:
        is_day = int(MOCK_IS_DAY) if MOCK_IS_DAY is not None else 1
    except (TypeError, ValueError):
        is_day = 1
    payload = _default_payload("mock")
    payload.update({
        "sky": sky,
        "cloud": max(0, min(100, cloud)),
        "is_day": 1 if is_day else 0,
        "code": 0,
    })
    return payload


@router.get("/current")
def weather_current(request: Request):
    """当前天象。公开端点，登录页直接调用。

    返回体里 source 说明数据来路，便于排查：
      mock     —— WEATHER_MOCK 强制指定
      live     —— 上游实时
      cache    —— 5 分钟内的缓存
      stale    —— 上游失败，退回旧缓存
      degraded —— 位置查到了、天气取不到（城市是真的，天气留空）
      offline  —— 全都失败，连城市都是兜底的
    provider 是具体哪个源给的数据（open-meteo / wttr），offline 时为空。
    """
    if MOCK_SKY:
        out = _mock_payload()
        out["cached"] = False
        out["age"] = 0
        return out

    loc = _resolve_location(_client_ip(request))
    located = loc is not None
    if loc is None:
        loc = {"lat": FALLBACK_LAT, "lon": FALLBACK_LON,
               "city": FALLBACK_CITY, "region": "", "country": "",
               # 内网/本机访客没有可信位置，时区按服务器本地算：
               # 服务器与用户在同一时区是常见情形，比按 UTC 硬算准得多
               "tz": "server", "tz_offset": -int(time.timezone)}

    key = f"{loc['lat']:.2f},{loc['lon']:.2f}"

    hit = _cache_get(key)
    if hit:
        payload, age = hit
        out = dict(payload)
        out["source"] = "cache"
        out["cached"] = True
        out["age"] = int(age)
        return out

    try:
        weather = _fetch_weather(loc)
    except Exception:
        stale = _cache_get(key, allow_stale=True)
        if stale:
            payload, age = stale
            out = dict(payload)
            out["source"] = "stale"
            out["cached"] = True
            out["age"] = int(age)
            return out
        # 位置查到了、只是天气取不到：城市是真的，别把它一起丢掉——
        # 前端据此只显示「在哪」，不显示「天怎么样」
        out = _default_payload("degraded" if located else "offline")
        if located:
            out.update({
                "city": loc["city"], "region": loc["region"],
                "country": loc["country"], "lat": loc["lat"], "lon": loc["lon"],
            })
        out["cached"] = False
        out["age"] = 0
        return out

    payload = {
        "ok": True,
        "source": "live",
        "city": loc["city"],
        "region": loc["region"],
        "country": loc["country"],
        "lat": loc["lat"],
        "lon": loc["lon"],
        "fetched_at": int(time.time()),
        **weather,
    }
    _cache_put(key, payload)
    out = dict(payload)
    out["cached"] = False
    out["age"] = 0
    return out
