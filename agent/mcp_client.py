"""MCP 客户端：只做 Streamable HTTP 一种传输。

## 为什么 MVP 只上远程 HTTP

stdio 型 MCP server 是被拉起来的**子进程**，有内存、有工作目录、有登录态 ——
进程本身是单租户的，共享给两个用户等于两个人共用一个终端。远程 HTTP 才是
「一份服务多人用」的形态，每次请求各自带凭据。所以第一版只支持 `http(s)://`。

## 协议细节（踩过才知道的部分）

1. **响应可能是 JSON，也可能是 SSE**。带 `Accept: application/json, text/event-stream`
   过去，服务端可以二选一。只按 JSON 解会把一半服务商的返回解成空。
2. **`Mcp-Session-Id`**：initialize 的响应头里可能有，后续每个请求都要带回。
   2026-07-28 规范去掉了它，但存量服务还要。
3. **initialize 可能不存在**。新规范取消了握手，老服务则必须有。所以：报了
   `-32601`（方法不存在）就当作「无需握手」继续，别把它当致命错误。
4. **不走系统代理**。本机 `HTTP_PROXY` 常常指向一个已经关掉的端口，走代理会得到
   一个和网络无关的 `Connection refused`——和 llm.py 的 `trust_env=False` 同一个坑。
5. **工具结果必须截断**。外部工具吐一个 2MB 的 JSON 进上下文，这轮对话就废了。
"""

import json
import re
import socket
import urllib.error
import urllib.request

from agent.logger import get_logger

logger = get_logger(__name__)

PROTOCOL_VERSION = "2026-07-28"
CLIENT_NAME = "OmniAssist"
CLIENT_VERSION = "2.0.0"

CONNECT_TIMEOUT = 10.0
CALL_TIMEOUT = 60.0
MAX_RESULT_CHARS = 16000

# 明确关掉代理：环境变量里残留一个死代理端口时，直连反而成功、走代理全失败
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class MCPError(Exception):
    """MCP 调用失败。

    失败有两层信息，别混着用：
    - `code`：JSON-RPC 错误码，协议层自己报的（-32601 之类）
    - `status` / `headers` / `body`：HTTP 层看到的事实（401 是什么原因、
      响应头里有没有声明授权地址）

    `kind` 标明失败发生在哪一层（network / http / protocol / rpc），上层据此
    判断用户处在哪种处境，而不是去正则解析 message 文本 —— 文本会随措辞变，
    状态码和响应头不会。
    """

    def __init__(self, message: str, code: int = None, kind: str = "",
                 status: int = None, headers: dict = None, body: str = "",
                 content_type: str = "", reason: str = ""):
        super().__init__(message)
        self.code = code
        self.kind = kind
        self.status = status
        self.headers = headers or {}
        self.body = body or ""
        self.content_type = content_type or ""
        self.reason = reason or ""


def _short(text: str, limit: int = 300) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text[:limit]


def _header_dict(headers) -> dict:
    """把 HTTPMessage 转成小写键的普通 dict。

    `HTTPMessage.get()` 是大小写不敏感的，但它一旦被 `dict(...)` 包成普通字典就
    不再敏感 —— 各服务商写的 `WWW-Authenticate` / `www-authenticate` 都有，
    统一转小写再查是唯一稳妥的做法。
    """
    try:
        return {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    except Exception:
        return {}


# 这些头由客户端自己管，自定义请求头一律不许覆盖 ——
# 覆盖 Content-Type / Accept 会让服务端按别的形态回包，症状是「解析出空结果」。
# 解析配置时也读这份清单，保证「解析时看到的」就是「真正会发出去的」。
RESERVED_HEADERS = {
    "content-type", "accept", "authorization",
    "mcp-session-id", "mcp-protocol-version",
}


def _safe_headers(raw) -> dict:
    """清洗自定义请求头：丢掉保留头、丢掉非法字段名、去掉换行（防 header injection）。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, val in raw.items():
        name = str(key or "").strip()
        if not name or name.lower() in RESERVED_HEADERS:
            continue
        if not re.match(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$", name):
            continue
        out[name] = str("" if val is None else val).replace("\r", " ").replace("\n", " ").strip()[:1500]
    return {k: v for k, v in out.items() if v}


def _network_reason(reason) -> str:
    """把底层网络异常归成有限几种，好在界面上说人话。

    原始文本（`[Errno 61] Connection refused`）对用户没有意义，用户要的是
    「我该检查什么」。归成 refused / dns / tls / timeout / other 五类就够。
    """
    text = str(reason or "").lower()
    if isinstance(reason, socket.gaierror) or "nodename nor servname" in text \
            or "name or service not known" in text or "getaddrinfo" in text:
        return "dns"
    if "refused" in text:
        return "refused"
    if "certificate" in text or "ssl" in text or "tls" in text:
        return "tls"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    return "other"


class MCPClient:
    """一个 server 一个实例。用完即弃，不跨请求复用（会话 ID 由服务端决定）。"""

    def __init__(self, url: str, token: str = "", timeout: float = CALL_TIMEOUT,
                 extra_headers: dict = None):
        self.url = url or ""
        self.token = token or ""
        self.timeout = timeout
        # 有些服务不用 Authorization: Bearer，而是 X-Api-Key 之类的自定义头。
        # 这些头按人加密存（见 mcp_store.set_headers），和 token 一样是「身份」。
        self.extra_headers = _safe_headers(extra_headers)
        self.session_id = ""
        self.protocol_version = ""
        self.server_info = {}
        self._next_id = 0
        self._initialized = False

    # ===== 底层传输 =====

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        h.update(self.extra_headers)
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    def _post(self, payload: dict, timeout: float):
        """发一条 JSON-RPC 消息，返回 (状态码, 响应头, 响应体文本)。"""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=self._headers(), method="POST")
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, resp.headers, body
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            return e.code, e.headers, body
        except socket.timeout:
            raise MCPError(f"连接 MCP 服务超时（{self.url}）", kind="network", reason="timeout")
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            raise MCPError(f"连不上 MCP 服务（{self.url}）：{reason}",
                           kind="network", reason=_network_reason(reason))

    @staticmethod
    def _parse_body(content_type: str, body: str) -> list:
        """把响应体解成消息列表。JSON 与 SSE 两种形态都认。"""
        body = (body or "").strip()
        if not body:
            return []
        if "text/event-stream" in (content_type or ""):
            msgs = []
            for block in body.split("\n\n"):
                chunk = []
                for line in block.splitlines():
                    if line.startswith("data:"):
                        chunk.append(line[5:].lstrip())
                if not chunk:
                    continue
                raw = "\n".join(chunk).strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    msgs.append(json.loads(raw))
                except ValueError:
                    continue
            return msgs
        try:
            parsed = json.loads(body)
        except ValueError:
            # 常见原因有两个：地址填成了网站首页（回来一整页 HTML），
            # 或者这个端点压根不是 MCP。原始内容要留着，界面上才说得清。
            raise MCPError(f"MCP 返回了非 JSON 内容：{_short(body, 160)}",
                           kind="protocol", body=body, content_type=content_type)
        return parsed if isinstance(parsed, list) else [parsed]

    def _request(self, method: str, params: dict = None, timeout: float = None,
                 notify: bool = False):
        """发一条请求并取回 result。notify=True 时不带 id、不等结果。"""
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            payload["id"] = self._next_id

        status, raw_headers, body = self._post(payload, timeout or self.timeout)
        headers = _header_dict(raw_headers)

        # 会话 ID 只在 initialize 的响应头里给一次，之后要一直带着
        sid = headers.get("mcp-session-id") or ""
        if sid and not self.session_id:
            self.session_id = sid

        ctype = headers.get("content-type") or ""

        if status == 202 or (not (body or "").strip() and notify):
            return None
        if status >= 400:
            # 这里只描述事实（401、响应头里声明了什么），不猜原因。
            # 「401 意味着令牌错了还是要浏览器授权」由 server/mcp/diagnose.py 判。
            detail = _short(body, 200)
            raise MCPError(
                f"MCP 服务返回 HTTP {status}{('：' + detail) if detail else ''}",
                kind="http", status=status, headers=headers, body=body,
                content_type=ctype,
            )

        msgs = self._parse_body(ctype, body)
        if notify:
            return None
        mine = [m for m in msgs if m.get("id") == payload["id"]]
        msg = mine[0] if mine else (msgs[0] if len(msgs) == 1 else None)
        if msg is None:
            raise MCPError(f"MCP 没有返回与请求匹配的结果（method={method}）")
        if msg.get("error"):
            err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
            raise MCPError(err.get("message") or "未知错误", err.get("code"), kind="rpc")
        return msg.get("result")

    # ===== 协议动作 =====

    def initialize(self) -> dict:
        """握手。老服务必须有，新规范没有这一条 —— 报 -32601 就跳过。"""
        params = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        }
        try:
            result = self._request("initialize", params, timeout=CONNECT_TIMEOUT) or {}
        except MCPError as e:
            if e.code in (-32601, -32600):
                self._initialized = True
                return {}
            raise
        self.protocol_version = (result or {}).get("protocolVersion") or ""
        self.server_info = (result or {}).get("serverInfo") or {}
        try:
            self._request("notifications/initialized", notify=True, timeout=CONNECT_TIMEOUT)
        except MCPError as e:
            # 通知失败不影响后续调用：很多服务直接 202 或者不认这条通知
            logger.debug(f"notifications/initialized 未确认（可忽略）: {e}")
        self._initialized = True
        return result or {}

    def list_tools(self) -> list:
        """拉全部工具（带 cursor 翻页）。返回 MCP 原始 tool 定义列表。"""
        if not self._initialized:
            self.initialize()
        tools, cursor, guard = [], None, 0
        while guard < 20:
            guard += 1
            params = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params, timeout=CONNECT_TIMEOUT) or {}
            batch = result.get("tools") or []
            if isinstance(batch, list):
                tools.extend([t for t in batch if isinstance(t, dict) and t.get("name")])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict = None) -> tuple:
        """调用一个工具，返回 (文本结果, 是否出错)。

        MCP 把「工具自己失败」放在 `isError` 里而不是 JSON-RPC error 里，
        所以两种都要处理：前者是模型能读懂并改主意的信息，后者是传输/协议故障。
        """
        if not self._initialized:
            self.initialize()
        result = self._request("tools/call", {"name": name, "arguments": arguments or {}}) or {}
        is_error = bool(result.get("isError"))
        text = self._flatten(result.get("content"))
        return text, is_error

    def close(self):
        """HTTP 没有常驻连接要关。存在它只是为了和 stdio 客户端共用同一段调用代码。"""
        return None

    @staticmethod
    def _flatten(content) -> str:
        """把 content 数组压成文本。图片/资源只给一行说明，不塞 base64。"""
        if not content:
            return ""
        if isinstance(content, str):
            return content[:MAX_RESULT_CHARS]
        parts = []
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            kind = item.get("type")
            if kind == "text":
                parts.append(item.get("text") or "")
            elif kind == "image":
                parts.append(f"[图片 {item.get('mimeType') or '未知类型'}，已省略]")
            elif kind == "resource":
                res = item.get("resource") or {}
                parts.append(res.get("text") or f"[资源 {res.get('uri') or ''}]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False)[:500])
        text = "\n".join([p for p in parts if p])
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n…（结果过长，已截断，原长 {len(text)} 字）"
        return text


def _observe(client: "MCPClient", sent_credential: bool, error: "MCPError" = None) -> dict:
    """把这次连接在 HTTP 层看到的事实整理成一张「勘验记录」。

    `sent_credential` 是关键：同样是 401，「没带凭据」和「带了被拒」是两种完全
    不同的处境（前者要去拿，后者说明拿错了或过期了），光看状态码分不出来。
    """
    if error is None:
        return {
            "kind": "connected",
            "status": None,
            "sent_credential": sent_credential,
            "www_authenticate": "",
            "content_type": "",
            "body_head": "",
            "code": None,
            "reason": "",
            "protocol": client.protocol_version,
        }
    headers = error.headers or {}
    return {
        "kind": error.kind or "unknown",
        "status": error.status,
        "sent_credential": sent_credential,
        "www_authenticate": headers.get("www-authenticate", ""),
        "content_type": error.content_type or headers.get("content-type", ""),
        "body_head": _short(error.body, 400),
        "code": error.code,
        "reason": error.reason,
        "protocol": client.protocol_version,
    }


def probe(url: str, token: str = "", timeout: float = CONNECT_TIMEOUT,
          extra_headers: dict = None) -> dict:
    """探活 + 拉工具清单。给「测试连通」按钮和注册前的缓存共用。

    返回 {ok, tools, error, server_info, elapsed_ms, observe}，不抛错 —— 调用方
    都是展示型场景，抛错只会让界面转圈后什么都没说。

    `observe` 是这次连接在 HTTP 层的事实（状态码、授权声明、是否带了凭据）。
    **本函数不做解释**：「401 表示要授权还是要填令牌」由
    `server.mcp.diagnose.classify()` 判。传输层只管把事实拿全，产品语义留在
    server 层，这样 agent 层不依赖 Web 侧的任何东西。
    """
    import time
    started = time.time()
    sent = bool((token or "").strip() or _safe_headers(extra_headers))
    client = MCPClient(url, token=token, timeout=timeout, extra_headers=extra_headers)
    try:
        client.initialize()
        tools = client.list_tools()
        return {
            "ok": True,
            "tools": tools,
            "error": "",
            "server_info": client.server_info,
            "elapsed_ms": int((time.time() - started) * 1000),
            "observe": _observe(client, sent),
        }
    except MCPError as e:
        return {
            "ok": False,
            "tools": [],
            "error": str(e),
            "server_info": {},
            "elapsed_ms": int((time.time() - started) * 1000),
            "observe": _observe(client, sent, e),
        }
    except Exception as e:  # 兜底：不让一个畸形响应把接口打成 500
        logger.warning(f"MCP 探活异常（{url}）: {e}")
        # 没走到 MCPError 就说明失败发生在我们的解析逻辑里，不是对方的问题；
        # 归成 unknown，别冒充 connected
        observe = _observe(client, sent)
        observe["kind"] = "unknown"
        observe["reason"] = type(e).__name__
        return {
            "ok": False,
            "tools": [],
            "error": f"{type(e).__name__}: {e}",
            "server_info": {},
            "elapsed_ms": int((time.time() - started) * 1000),
            "observe": observe,
        }


# ===== 按 transport 分发（路由与工具层只调这两个，不自己判类型） =====

def open_client(server: dict, token: str = "", extra_headers: dict = None,
                timeout: float = None):
    """按服务定义开一个客户端。两种客户端同形：initialize / list_tools / call_tool / close。

    `server` 是 `mcp_store` 的行；stdio 的 `env` 由调用方先解密填进去
    （`mcp_store.get_env`），不放在列表接口里，避免密钥跟着列表到处流。
    """
    transport = (server.get("transport") or "http").lower()
    if transport == "stdio":
        from agent.mcp_stdio import StdioMCPClient
        return StdioMCPClient(
            server.get("command") or "",
            server.get("args") or [],
            env=server.get("env") or {},
            timeout=timeout or CALL_TIMEOUT,
        )
    return MCPClient(
        server.get("url") or "",
        token=token,
        timeout=timeout or CALL_TIMEOUT,
        extra_headers=extra_headers,
    )


def probe_server(server: dict, token: str = "", extra_headers: dict = None,
                 timeout: float = None) -> dict:
    """探一个服务，按 transport 选传输。返回结构与 `probe()` 一致。"""
    transport = (server.get("transport") or "http").lower()
    if transport == "stdio":
        from agent.mcp_stdio import probe_stdio
        return probe_stdio(server, timeout=timeout or CONNECT_TIMEOUT)
    return probe(
        server.get("url") or "",
        token=token,
        timeout=timeout or CONNECT_TIMEOUT,
        extra_headers=extra_headers,
    )
