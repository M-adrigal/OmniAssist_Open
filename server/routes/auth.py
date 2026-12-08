import hashlib
import hmac
import json
import os
import re
import secrets
import time
from base64 import b64encode as std_b64encode, urlsafe_b64encode, urlsafe_b64decode
from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from server.models import LoginRequest, LoginResponse, ChangePasswordRequest, CurrentUserResponse
from server.database import (
    authenticate,
    change_password,
    get_user_by_id,
    get_user_by_public_id,
    check_permission,
    get_role_permissions,
    get_user_must_change,
    validate_password_strength,
    DB_PATH,
)
from agent.logger import get_logger

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = get_logger("auth")

# public_id 的形状：`u_` + 20 位小写 hex（见 database._gen_public_id）。
# 单独抽成一函数，是为了在 get_current_user 边界上把"两套 ID 混用"拦在入口，
# 而不是等它变成 `WHERE user_id=?` 的静默空结果。
_PUBLIC_ID_RE = re.compile(r"^u_[0-9a-f]{20}$")


def _looks_like_public_id(value) -> bool:
    """判断是否为合法的对外不透明用户标识。

    故意严格（定长 + 固定前缀 + 小写 hex）：宽松匹配等于没校验，
    真正的价值在于"整数 db_id 或前端随手拼的字符串一定过不了"。
    """
    return isinstance(value, str) and bool(_PUBLIC_ID_RE.match(value))


# 令牌有效期：7 天。配合中间件滑动续期（剩余 < 阈值时自动换发新令牌），
# 活跃用户可一直保持登录，无需重新登录。
TOKEN_TTL = 7 * 24 * 3600
# 滑动续期阈值：剩余有效期低于该值时自动续期（活跃用户永不过期）。
# 默认 = TTL 的一半；配合中间件在每次有效请求后 set-cookie 新令牌。
TOKEN_RENEW_THRESHOLD = TOKEN_TTL // 2


def _load_or_create_secret() -> str:
    """持久化令牌签名密钥：首次启动生成并写入 data/.token_secret，
    之后每次启动复用同一密钥，避免服务重启导致全部旧 token 签名失效。

    文件不可写时降级为每次随机（服务重启会掉线，但不至于崩溃）。
    """
    secret_file = os.path.join(os.path.dirname(DB_PATH), ".token_secret")
    try:
        if os.path.exists(secret_file):
            with open(secret_file, "r") as f:
                s = f.read().strip()
                if len(s) >= 32:
                    return s
        s = secrets.token_hex(32)
        with open(secret_file, "w") as f:
            f.write(s)
        try:
            os.chmod(secret_file, 0o600)
        except Exception:
            pass
        return s
    except Exception:
        return secrets.token_hex(32)


TOKEN_SECRET = _load_or_create_secret()

_active_tokens: dict[str, float] = {}
# 已吊销令牌黑名单（内存态，重启清空）：logout 时加入，decode 时拒绝。
_revoked_tokens: set[str] = set()

# ---- 图形验证码（市面通用字符型图形验证码；单进程内存态，多 worker 时改用 Redis）----
# 验证码一次性使用、5 分钟过期，避免被复用或离线爆破。
_CAPTCHA_TTL = 5 * 60
_CAPTCHA_LEN = 4
# 去除易混淆字符（0/O/1/l/I）的字符集
_CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_captcha_store: dict[str, dict] = {}


def _purge_expired_captchas() -> None:
    now = time.time()
    expired = [k for k, v in _captcha_store.items() if v["expires"] <= now]
    for k in expired:
        _captcha_store.pop(k, None)


def _gen_captcha_image(code: str) -> str:
    """用 Pillow 生成带噪点和干扰线的验证码图片，返回 data:image/png;base64 字符串。

    底色跟着登录卡片走：卡片输入框是 #191b24，这里出同族的深蓝黑，
    字符用提亮过的冷色（淡蓝/淡青/淡紫…），干扰线和噪点压在底色附近。
    这样它看起来是卡片上的一小块显示窗，而不是贴上去的白纸。
    在「可被人类轻松识别」与「增加 OCR 难度」之间取平衡。Pillow 缺失时退化为纯文字 code 返回。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageFilter
    except Exception:
        logger.warning("Pillow 未安装，图形验证码降级为纯文本模式")
        return code

    import io
    import random

    width, height = 150, 52
    # 底：跟卡片输入框同族，每次轻微抖动，不至于每张都像同一块色板
    img = Image.new(
        "RGB",
        (width, height),
        (random.randint(17, 23), random.randint(19, 27), random.randint(27, 38)),
    )
    draw = ImageDraw.Draw(img)

    # 干扰线：贴着底色走（40~72），只提供一点纹理，不能在深底上抢字符
    for _ in range(random.randint(6, 9)):
        x1 = random.randint(0, width)
        y1 = random.randint(0, height)
        x2 = random.randint(0, width)
        y2 = random.randint(0, height)
        c = random.randint(38, 72)
        draw.line(
            [(x1, y1), (x2, y2)],
            fill=(c, c + random.randint(0, 10), c + random.randint(12, 30)),
            width=random.randint(1, 2),
        )

    # 加载可用字体（跨平台：macOS 中文字体 → Linux DejaVu → 内置默认）
    _font_path = None
    for _cand in (
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            ImageFont.truetype(_cand, 28)
            _font_path = _cand
            break
        except Exception:
            continue
    font_base = ImageFont.load_default() if _font_path is None else ImageFont.truetype(_font_path, 28)

    # 字符色：深底上必须够亮。整体收在同一冷色系里（蓝→青→紫→近白），
    # 一张图里四五个字母各是一种颜色会像霓虹灯招牌，跟这片暗场不合。
    # 暖色只在少数情况下出现，给一点变化，不至于每张都同一个调。
    palette = (
        (162, 214, 255),
        (168, 240, 246),
        (208, 194, 255),
        (236, 242, 255),
        (214, 205, 255),
    )
    warm = (255, 216, 180)

    # 字符等分时给两侧留边：150 // 4 + 2 = 39，四格共 156，最后一个字母
    # 会被右边缘切掉一截（实测 "m" 少了半边）。留 12px 内边距后再等分。
    pad = 6
    char_w = (width - pad * 2) // len(code)
    for i, ch in enumerate(code):
        # 每个字符随机字号 / 颜色 / Y 偏移
        font_size = random.randint(24, 32)
        try:
            font = ImageFont.truetype(_font_path, font_size) if _font_path else font_base
        except Exception:
            font = font_base
        base_c = warm if random.random() < 0.18 else random.choice(palette)
        color = tuple(max(0, min(255, c + random.randint(-16, 16))) for c in base_c)
        layer_h = height + 8
        layer = Image.new("RGBA", (char_w + 12, layer_h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        x_off = random.randint(2, 7)
        y_off = random.randint(4, 12)
        ld.text((x_off, y_off), ch, font=font, fill=color)
        angle = random.uniform(-28, 28)
        layer = layer.rotate(angle, resample=Image.BICUBIC, center=(layer.width // 2, layer.height // 2))
        paste_x = pad + i * char_w + random.randint(-3, 3)
        paste_y = random.randint(-4, 4)
        img.paste(layer, (paste_x, paste_y), layer)

    # 噪点：暗底上不能撒白点，否则每个点都像笔画的一部分。
    # 主体用略高于底色的灰蓝（45~100），再补十几颗微弱亮点当「星辰」，只做氛围。
    for _ in range(random.randint(110, 160)):
        x = random.randint(0, width - 1)
        y = random.randint(0, height - 1)
        v = random.randint(45, 100)
        draw.point((x, y), fill=(v, v + random.randint(-8, 10), v + random.randint(6, 26)))
    for _ in range(random.randint(8, 14)):
        x = random.randint(0, width - 1)
        y = random.randint(0, height - 1)
        v = random.randint(120, 175)
        draw.point((x, y), fill=(v, v + random.randint(0, 8), min(255, v + random.randint(10, 24))))

    # 轻微模糊让边缘更自然
    img = img.filter(ImageFilter.SMOOTH_MORE)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = std_b64encode(buf.getvalue()).decode()
    return f"data:image/png;base64,{b64}"


@router.get("/captcha")
def get_captcha(response: Response):
    """获取图形验证码：返回一次性 captcha_id 与 base64 图片，登录时需回传对应 code。"""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    _purge_expired_captchas()
    import random
    code = "".join(random.choice(_CAPTCHA_ALPHABET) for _ in range(_CAPTCHA_LEN))
    captcha_id = secrets.token_hex(16)
    _captcha_store[captcha_id] = {"code": code.lower(), "expires": time.time() + _CAPTCHA_TTL}
    image = _gen_captcha_image(code)
    return {"captcha_id": captcha_id, "image": image, "ttl": _CAPTCHA_TTL}


def _verify_captcha(captcha_id: str, captcha_code: str) -> tuple[bool, str]:
    """校验图形验证码（一次性、大小写不敏感）。返回 (是否通过, 失败原因)。"""
    _purge_expired_captchas()
    if not captcha_id or not captcha_code:
        return False, "请填写图形验证码"
    rec = _captcha_store.pop(captcha_id, None)
    if rec is None:
        return False, "验证码已失效，请刷新"
    if rec["expires"] <= time.time():
        return False, "验证码已过期，请刷新"
    if rec["code"] != captcha_code.strip().lower():
        return False, "图形验证码错误"
    return True, ""


# ---- 登录暴力破解防护（单进程内存态；多 worker 时改为共享存储如 Redis）----
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW = 15 * 60
_LOGIN_BLOCK = 15 * 60
_login_failures: dict[str, dict] = defaultdict(lambda: {"count": 0, "first": 0.0, "blocked_until": 0.0})


def _client_ip(request: Request) -> str:
    """取客户端真实 IP。

    绝不无条件信任 X-Forwarded-For：该头由客户端任意填写，直接采信意味着攻击者
    每次换一个 XFF 就是新的锁定键，登录失败锁定形同虚设（可无限制爆破）。
    仅当 TCP 连接方本身在可信代理白名单（环境变量 TRUSTED_PROXY_IPS，逗号分隔）
    时，才从 XFF 里自右往左取第一个不在白名单的跳作为真实客户端。
    """
    remote = request.client.host if request.client else "unknown"
    trusted_raw = os.getenv("TRUSTED_PROXY_IPS", "").strip()
    if not trusted_raw or remote == "unknown":
        return remote

    allow = {x.strip() for x in trusted_raw.split(",") if x.strip()}
    if remote not in allow:
        return remote

    hops = [h.strip() for h in (request.headers.get("X-Forwarded-For") or "").split(",") if h.strip()]
    for h in reversed(hops):
        if h not in allow:
            return h
    return hops[0] if hops else remote


def _login_keys(ip: str, username: str) -> tuple:
    """登录失败计数的两个维度，任一超限即拒绝。

    只用 ip 不行（可被伪造头绕过）；只用 username 也不行（遍历多账号时抓不到）。
    """
    return (f"u:{username}", f"ip:{ip}")


def _login_allowed(key: str) -> tuple[bool, int]:
    """返回 (是否允许, 剩余封禁秒数)。"""
    now = time.time()
    rec = _login_failures.get(key)
    if rec and rec["blocked_until"] > now:
        return False, int(rec["blocked_until"] - now)
    return True, 0


# 该字典历史上无上限、无过期，伪造 IP/用户名即可灌爆内存（低成本 DoS）
_LOGIN_FAILURES_MAX = 10000


def _prune_login_failures(now: float):
    """清理已过期的失败记录（封锁已解除且超过一个统计窗口未再失败）。"""
    stale = [k for k, r in _login_failures.items()
             if r["blocked_until"] <= now and now - r.get("last", 0) > _LOGIN_WINDOW]
    for k in stale:
        _login_failures.pop(k, None)


def _record_login_failure(key: str):
    now = time.time()
    if len(_login_failures) > _LOGIN_FAILURES_MAX:
        _prune_login_failures(now)
    rec = _login_failures[key]
    rec["count"] += 1
    rec["last"] = now
    if rec["count"] >= _LOGIN_MAX_ATTEMPTS:
        rec["blocked_until"] = now + _LOGIN_BLOCK
        logger.warning(f"登录失败次数过多，已临时封锁: {key}")


def _reset_login_failures(key: str):
    _login_failures.pop(key, None)


def _sign_payload(payload: dict) -> str:
    """用全局密钥对 payload 签名，返回 token 并登记活跃白名单。"""
    payload_json = json.dumps(payload, separators=(",", ":"))
    payload_b64 = urlsafe_b64encode(payload_json.encode()).decode().rstrip("=")
    sig = hmac.new(TOKEN_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    token = f"{payload_b64}.{sig}"
    _active_tokens[token] = time.time()
    return token


def _generate_token(public_id: str, username: str, user_type: str) -> str:
    """签发登录令牌。

    参数必须是 `public_id`（`u_` + 20 hex），**不是 `db_id`**。

    旧实现形参叫 `user_id`，内部又拿它去 `get_user_by_id()` 查一次、查不到就
    把入参原样当 uid 塞进载荷 —— 于是传整数 db_id 和传 public_id **都能"跑通"**，
    只是结果对错靠运气。这种"两个 ID 碰巧都能用"的签名必须消灭，否则下游改一行
    就可能在令牌里漏出可枚举的自增主键。
    """
    if not _looks_like_public_id(public_id):
        raise ValueError(
            f"_generate_token 只接受 public_id（形如 u_ + 20 位小写 hex），收到 {public_id!r}；"
            "内部整数主键绝不可写进令牌载荷"
        )
    payload = {
        "uid": public_id,
        "un": username,
        "ut": user_type,
        "iat": int(time.time()),
        "exp": int(time.time()) + TOKEN_TTL,
    }
    return _sign_payload(payload)


def renew_token(token: str, payload: dict) -> str:
    """滑动续期：基于现有 payload 重新签发 token（刷新 exp/iat）。

    注意：不立即吊销旧 token（保留 _active_tokens 登记），避免并发请求
    （同一 token 同时到达）中旧 token 被判失效导致偶发 401；旧 token 到
    原 exp 自然失效。登出时 logout 端点会显式吊销。
    """
    new_payload = {
        "uid": payload.get("uid"),
        "un": payload.get("un", ""),
        "ut": payload.get("ut", ""),
        "iat": int(time.time()),
        "exp": int(time.time()) + TOKEN_TTL,
    }
    return _sign_payload(new_payload)


def decode_token(token: str) -> Optional[dict]:
    if token in _revoked_tokens:
        return None
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(TOKEN_SECRET.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload_json = urlsafe_b64decode(payload_b64 + "==")
        payload = json.loads(payload_json)
        if payload.get("exp", 0) < time.time():
            _active_tokens.pop(token, None)
            return None
        # 软白名单：token 有效即接受（含服务重启后白名单清空但签名/有效期仍有效的情况）
        _active_tokens[token] = time.time()
        return payload
    except Exception:
        return None


def validate_token(token: str) -> bool:
    return decode_token(token) is not None


def get_current_user(request: Request) -> Optional[dict]:
    """解析当前登录用户。

    返回两个 ID，语义严格分离（详见 docs/ARCHITECTURE.md「用户双 ID」）：

      public_id  对外不透明标识（`u_` + 20 位 hex）。用于 JWT 载荷、URL 参数、
                 文件目录名、前端可见的一切地方。**不是主键，不能当外键用。**
      db_id      users 表自增主键。用于所有 DB 关联、权限判定、沙箱目录。
                 **绝不可暴露给前端**，否则自增序列就把用户规模泄了。

    ⚠️ 键名故意不叫 "id"：曾经叫 "id" 而值是 public_id，任何人都可能顺手把它
    传进 `WHERE user_id=?`（该列是 INTEGER），结果是**静默返回 0 条**而不是报错
    —— 项目里 `/task-status/all` 永远返回 `{}` 就是这么来的。
    """
    token = request.cookies.get("auth_token") or request.headers.get("Authorization", "").replace("Bearer ", "")
    if not token:
        return None
    payload = decode_token(token)
    if not payload:
        return None
    pid = payload.get("uid")
    # 从 public_id 解析出内部整数 id；失败安全：解析不到视为未登录
    db_user = get_user_by_public_id(pid) if pid else None
    if not db_user:
        return None
    # 边界校验：两套 ID 的形态必须区分得开，否则下游混用无法被察觉
    if not _looks_like_public_id(pid) or not isinstance(db_user.get("id"), int):
        logger.warning(f"用户标识形态异常，拒绝该会话: uid={pid!r}")
        return None
    return {
        "public_id": pid,               # 对外不透明 id（字符串），前端不直接感知自增主键
        "db_id": db_user["id"],         # 内部整数 id，仅用于 DB 关联与权限判定
        "username": db_user["username"],
        "user_type": db_user["user_type"],
    }


def require_admin(request: Request):
    return require_permission(request, "users", "read")


def require_permission(request: Request, resource: str, action: str):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    if not check_permission(user["user_type"], resource, action):
        raise HTTPException(status_code=403, detail=f"权限不足：需要 {resource}:{action}")
    return user


def require_login(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


@router.post("/login", response_model=LoginResponse)
def login(req: LoginRequest, request: Request):
    ip = _client_ip(request)
    keys = _login_keys(ip, req.username)

    # 图形验证码校验（市面通用：登录前先过图形验证，拦截自动化爆破）
    ok, reason = _verify_captcha(req.captcha_id, req.captcha_code)
    if not ok:
        # 验证码错误也计入失败次数，避免绕过限流反复尝试
        for k in keys:
            _record_login_failure(k)
        raise HTTPException(status_code=400, detail=reason)

    for k in keys:
        allowed, wait = _login_allowed(k)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多，请 {wait} 秒后再试",
            )

    user = authenticate(req.username, req.password)
    if not user:
        for k in keys:
            _record_login_failure(k)
        logger.warning(f"用户登录失败: {req.username} (密码错误) from {ip}")
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    for k in keys:
        _reset_login_failures(k)
    token = _generate_token(user["public_id"], user["username"], user["user_type"])
    logger.info(f"用户登录成功: {req.username} (user_id={user['id']}, type={user['user_type']}) from {ip}")
    return LoginResponse(
        token=token,
        message="登录成功",
        user_type=user["user_type"],
        username=user["username"],
        must_change_password=user.get("must_change_password", False),
    )


@router.post("/logout")
def logout(request: Request):
    token = request.cookies.get("auth_token") or request.headers.get("Authorization", "").replace("Bearer ", "")
    # 退出登录时停止该用户仍在执行/等待审批的任务，避免后台孤儿任务。
    try:
        from server.routes.auth import get_current_user
        _u = get_current_user(request)
        if _u:
            from server.chat.tasks import cancel_user_tasks
            cancel_user_tasks(_u["db_id"])
    except Exception:
        pass
    if token:
        _revoked_tokens.add(token)
        _active_tokens.pop(token, None)
        logger.info("用户登出，令牌已吊销")
    return {"message": "已登出"}


@router.put("/password")
def update_password(req: ChangePasswordRequest, request: Request):
    user = require_login(request)

    ok, reason = validate_password_strength(req.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=f"新密码强度不足：{reason}。要求：密码至少 8 位，且需包含大写字母、小写字母、数字、特殊符号中至少两类")

    if req.new_password != req.confirm_password:
        raise HTTPException(status_code=400, detail="两次输入的新密码不一致")

    try:
        change_password(user["db_id"], req.old_password, req.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if user["user_type"] == "admin":
        pw_file = os.path.join(os.path.dirname(DB_PATH), ".db_web_password")
        from server.database import _hash_password
        with open(pw_file, "w") as f:
            f.write(_hash_password(req.new_password))
        try:
            os.chmod(pw_file, 0o600)
        except Exception:
            pass

    logger.info(f"用户修改密码: {user['username']} (user_id={user['db_id']})")
    return {"message": "密码修改成功"}


@router.get("/me", response_model=CurrentUserResponse)
def get_me(request: Request):
    user = require_login(request)
    db_user = get_user_by_id(user["db_id"])
    if not db_user:
        raise HTTPException(status_code=404, detail="用户不存在")
    return CurrentUserResponse(
        public_id=db_user["public_id"],
        username=db_user["username"],
        user_type=db_user["user_type"],
        description=db_user.get("description", ""),
    )


@router.get("/permissions")
def get_my_permissions(request: Request):
    user = require_login(request)
    permissions = get_role_permissions(user["user_type"])
    return {
        "role": user["user_type"],
        "permissions": permissions,
    }