"""把一次探测在 HTTP 层看到的事实，翻译成「用户现在处在哪种处境」。

## 为什么单独一层

`agent/mcp_client` 只描述事实：HTTP 401、响应头里有 `WWW-Authenticate`、这次带了
凭据。它不知道「界面上该说什么」，也不该知道。

这里才决定含义：同一个 401，「没带凭据」意味着「去拿一串来」，「带了被拒」意味着
「拿错了或过期了」，带了授权声明则意味着「这个服务只能用浏览器登录」。三种处境
用户要做的事完全不同，光看状态码分不出来。

## 判据只用结构化事实

状态码、响应头、有没有带凭据 —— **绝不解析错误文案**。文案会随对方改措辞而失效，
状态码和响应头是协议的一部分。唯一的例外是把对方自己的话（响应体片段）原样带给
用户看，那不是判断依据，是证据。
"""

import re

# 处境 → 轻重。level: ok = 不用管；attention = 用户动一下就能解决；error = 目前解决不了。
# 键就是下发给前端的 state，前端按它决定显示什么、给什么按钮。
STATE_LEVEL = {
    "connected":       "ok",
    "connected_empty": "ok",
    "need_login":      "attention",
    "login_expired":   "attention",
    "need_token":      "attention",
    "token_rejected":  "attention",
    "no_permission":   "attention",
    "bad_path":        "attention",
    "not_mcp":         "attention",
    "command_missing": "attention",
    "process_failed":  "attention",
    "unreachable":     "error",
    "server_error":    "error",
    "incompatible":    "error",
    "unknown":         "error",
}

# 出现这些状态码说明「服务在，但这次请求被拒」，其中 401 的细分见 _decide
_AUTH_STATUS = (401, 403)


def resource_metadata(www_authenticate: str) -> str:
    """从 `WWW-Authenticate` 里取出授权服务器地址。

    有这一项，说明对方走的是标准的浏览器授权流程 —— 用户根本拿不到可粘贴的密钥，
    再怎么引导他去「生成令牌」都是死路。所以它是 `need_login` 的唯一判据。
    """
    wa = www_authenticate or ""
    if not wa:
        return ""
    m = re.search(r'resource_metadata\s*=\s*"([^"]+)"', wa, re.I)
    if not m:
        m = re.search(r"resource_metadata\s*=\s*([^\s,]+)", wa, re.I)
    return m.group(1).strip() if m else ""


def auth_realm(www_authenticate: str) -> str:
    m = re.search(r'realm\s*=\s*"([^"]*)"', www_authenticate or "", re.I)
    return m.group(1) if m else ""


def auth_scheme(www_authenticate: str) -> str:
    """`Bearer realm="x"` → `bearer`。用来区分「要令牌」和「要用户名密码」。"""
    wa = (www_authenticate or "").strip()
    if not wa:
        return ""
    return (wa.split()[0] or "").lower()


def looks_html(content_type: str, body_head: str) -> bool:
    """判断回来的是不是一个网页。

    这是最高频的真实错误：把官网首页当成接口地址。它是 200，不是错误码，
    只看状态码会以为通了。
    """
    if "text/html" in (content_type or "").lower():
        return True
    head = (body_head or "").lstrip().lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def decide(result: dict) -> str:
    """按事实判定处境。result 是 `probe()` 的返回值。"""
    observe = result.get("observe") or {}

    if result.get("ok"):
        return "connected" if (result.get("tools") or []) else "connected_empty"

    kind = observe.get("kind") or "unknown"
    status = observe.get("status")
    sent = bool(observe.get("sent_credential"))
    wa = observe.get("www_authenticate") or ""

    if kind == "network":
        return "unreachable"
    if kind == "launch":
        # 本地命令型专有：命令找不到 / 起来就退出。和「网络不通」不是一个问题，
        # 混在一起会让人去查网络，而真正的原因写在那条命令的报错里。
        return "command_missing" if observe.get("reason") == "missing" else "process_failed"
    if kind == "rpc":
        # 握手都不认（-32601 已在 client 层当「无需握手」处理掉），走到这里
        # 说明是别的协议方法对不上 —— 版本不兼容，用户改不了
        return "incompatible" if observe.get("code") in (-32601, -32600) else "unknown"

    if status in _AUTH_STATUS:
        if status == 403:
            # 能识别出你是谁，但不给这个权限；和「没带凭据」是两回事。
            # 但没带凭据就被 403 的也很常见（多数服务对未认证一律 403），
            # 这种情况按「先去填凭据」处理更实用。
            return "no_permission" if sent else "need_token"
        if resource_metadata(wa):
            # 声明了授权服务器：只有浏览器授权一条路。带过凭据还 401 就是过期了
            return "login_expired" if sent else "need_login"
        return "token_rejected" if sent else "need_token"

    if status in (404, 405):
        return "bad_path"
    if status and status >= 500:
        return "server_error"
    if looks_html(observe.get("content_type"), observe.get("body_head")):
        return "not_mcp"
    if kind == "protocol":
        # 回的不是 JSON，但也不是网页（可能是纯文本报错）
        return "not_mcp"
    if status and 400 <= status < 500:
        return "bad_path"
    return "unknown"


def _hint(state: str, observe: dict, result: dict) -> dict:
    """给这个处境配一句话、一个动作。文案里不出现协议名词。"""
    level = STATE_LEVEL.get(state, "error")
    tool_n = len(result.get("tools") or [])
    reason = observe.get("reason") or ""
    scheme = auth_scheme(observe.get("www_authenticate") or "")

    def h(title, detail="", action="none", label="", available=True, **extra):
        out = {
            "level": level,
            "title": title,
            "detail": detail,
            "action": action,
            "action_label": label,
            "available": available,
        }
        out.update(extra)
        return out

    if state == "connected":
        return h("已连接", f"拉到 {tool_n} 个工具，打开开关就能用。")
    if state == "connected_empty":
        return h("连上了，但对方没有提供工具", "它没有提供任何工具。")

    if state == "need_login":
        return h("这个服务要在浏览器里登录",
                 "这一步本平台还没法替你做。",
                 action="login", label="登录", available=False,
                 oauth={"resource_metadata": resource_metadata(
                     observe.get("www_authenticate") or "")})
    if state == "login_expired":
        return h("之前的登录已经失效",
                 "需要重新登录一次才能继续用。",
                 action="login", label="重新登录", available=False,
                 oauth={"resource_metadata": resource_metadata(
                     observe.get("www_authenticate") or "")})

    if state == "need_token":
        if scheme == "basic":
            return h("这个服务要用户名和密码",
                     "不是一串密钥，是注册时用的账号密码。",
                     action="fill_token", label="填写账号密码")
        tail = f"（服务标识：{auth_realm(observe.get('www_authenticate') or '')}）" \
            if auth_realm(observe.get("www_authenticate") or "") else ""
        return h("这个服务要一串密钥",
                 f"去对方网站的设置页生成，粘进来填一次就记住了。{tail}",
                 action="fill_token", label="填写密钥")

    if state == "token_rejected":
        return h("这串密钥被拒绝了",
                 "可能填错了、已经过期，或者在对方平台上被撤销过。",
                 action="fill_token", label="重新填写")

    if state == "no_permission":
        return h("连上了，但权限不够",
                 "这串密钥能证明你是谁，但对方没给它这个权限，去平台上补上再测。",
                 action="fill_token", label="重新填写")

    if state == "bad_path":
        return h("这个地址不存在",
                 "常见写法是在域名后面加 /mcp，具体以对方给的那一段为准。",
                 action="fix_url", label="修改地址")

    if state == "command_missing":
        return h("找不到这个命令",
                 "命令名可能写错了，或者这台机器上还没装它。",
                 action="fix_command", label="修改命令")

    if state == "process_failed":
        tail = (observe.get("body_head") or "").strip()
        return h("这个命令启动后就退出了",
                 (f"它最后说的是：{tail}" if tail else
                  "启动参数可能不对，或者它需要的东西没装好。"),
                 action="fix_command", label="检查命令")

    if state == "not_mcp":
        return h("这个地址不是工具服务",
                 "回来的是一个网页。要填对方提供的服务地址，不是网站首页。",
                 action="fix_url", label="修改地址")

    if state == "unreachable":
        if reason == "refused":
            return h("对方没有响应",
                     "这个端口上没有服务在跑。如果连的是本机服务，先把它启动起来。",
                     action="check_service", label="重新测试")
        if reason == "dns":
            return h("这个域名找不到",
                     "地址里的域名可能打错了。",
                     action="fix_url", label="修改地址")
        if reason == "tls":
            return h("安全连接建不起来",
                     "对方的证书有问题，或者这个地址其实不支持 https。",
                     action="fix_url", label="修改地址")
        if reason == "timeout":
            return h("对方一直没有回应",
                     "网络可能不通，或者对方挂了。稍等一会儿再试。",
                     action="check_service", label="重新测试")
        return h("连不上", result.get("error") or "",
                 action="check_service", label="重新测试")

    if state == "server_error":
        return h("对方服务出错了",
                 "不是你这边的问题。稍后重试；一直这样就可能是对方在维护。",
                 action="retry", label="重试")

    if state == "incompatible":
        proto = observe.get("protocol") or ""
        return h("这个服务的版本对不上",
                 f"它不支持当前使用的协议版本{('（对方是 ' + proto + '）') if proto else ''}。",
                 action="none")

    return h("连接失败", (result.get("error") or "")[:200],
             action="retry", label="重试")


def classify(result: dict) -> dict:
    """给 `probe()` 的结果补上 `state` 与 `hint`。

    返回新 dict，不改入参 —— 调用方常常要留着原始结果打日志。
    """
    observe = result.get("observe") or {}
    state = decide(result)
    out = dict(result)
    out["state"] = state
    out["hint"] = _hint(state, observe, result)
    return out
