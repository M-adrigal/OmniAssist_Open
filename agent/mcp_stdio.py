"""本地命令型 MCP 服务：在这台机器上拉起一个子进程，一行一条 JSON 对话。

## 为什么需要它

MCP 生态里绝大多数服务是 stdio 型（`npx @modelcontextprotocol/server-github`、
各家厂商的本地工具包）。它们没有地址、没有端口，靠标准输入输出通信。只支持
HTTP 的产品，遇到这类服务只能让用户自己装一层桥 —— 那是把 MCP 的知识推回给
用户，也正是我们自己最该避免的事。

## 和 HTTP 客户端的差别（只在这三处）

1. **谁启动谁**：HTTP 是我们去请求一个已经在跑的服务；stdio 是我们把服务拉起来。
   所以「连不上」要分成「命令找不到」「起来就退出」「一直不回话」三种。
2. **进程是消耗品**：一次探测/调用一个进程，用完就关。好处是不会留下僵尸进程、
   不会把上一个用户的登录态带给下一个人；代价是每次多几百毫秒启动时间。
   对「分析一份文档」这种秒级操作可以忽略，对高频小工具就偏慢 —— 这是明确的
   取舍，不是没想到。
3. **`stderr` 不是垃圾**：stdio 服务把日志写在 stderr 上，它往往就是「为什么起不来」
   的唯一线索。所以单独收着，失败时一并交给用户。

## 一个必须防的坑

子进程会把 `stdout` 当成协议流。任何 `print()` 都会污染它 —— 我们自己踩过
「进程起来了、每行都不是 JSON」的怪状。这里允许跳过少量噪声行，但超过阈值就
如实报「它把日志打到了标准输出」，而不是假装连不上。
"""

import json
import os
import queue
import shlex
import subprocess
import threading
import time

from agent.logger import get_logger
from agent.mcp_client import (
    CALL_TIMEOUT,
    CLIENT_NAME,
    CLIENT_VERSION,
    CONNECT_TIMEOUT,
    PROTOCOL_VERSION,
    MCPClient,
    MCPError,
    _observe,
    _short,
)

logger = get_logger(__name__)

# 子进程日志最多留这么多行：够看清报错，又不会被一个刷屏的服务吃光内存
_STDERR_LINES = 200
# 允许跳过几行非 JSON（有些服务启动时会打 banner）
_NOISE_LIMIT = 5

# 代理变量必须从子进程环境里摘掉：本机的死代理端口会让子进程连不上自家 API，
# 症状是「服务起来了但一直不返回」，与 llm.py 的 trust_env=False 同一个坑。
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "http_proxy", "https_proxy", "all_proxy", "no_proxy")


def command_line(command: str, args=None) -> str:
    """给人看的命令行（不用于执行）。"""
    return shlex.join([command or ""] + [str(a) for a in (args or [])])


class StdioMCPClient:
    """一个子进程一次会话。`initialize` → `tools/list` → `tools/call` → `close`。"""

    def __init__(self, command: str, args=None, env: dict = None,
                 timeout: float = CALL_TIMEOUT, cwd: str = None):
        self.command = (command or "").strip()
        self.args = [str(a) for a in (args or [])]
        self.extra_env = dict(env or {})
        self.timeout = timeout
        self.cwd = cwd
        self.server_info = {}
        self.protocol_version = ""
        self.label = command_line(self.command, self.args) or "（没有填命令）"

        self._proc = None
        self._lines = queue.Queue()
        self._stderr = []
        self._stderr_lock = threading.Lock()
        self._next_id = 0
        self._noise = 0
        self._initialized = False

    # ===== 进程 =====

    def _spawn(self):
        argv = [self.command] + self.args
        env = {k: v for k, v in os.environ.items() if k not in _PROXY_KEYS}
        env.update({str(k): str(v) for k, v in self.extra_env.items()})
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=self.cwd or None,
            )
        except FileNotFoundError:
            raise MCPError(f"找不到这个命令：{self.command}", kind="launch",
                           reason="missing")
        except PermissionError:
            raise MCPError(f"这个命令没有执行权限：{self.command}", kind="launch",
                           reason="denied")
        except OSError as e:
            raise MCPError(f"起不来这个命令：{e}", kind="launch", reason="oserror")

        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self):
        try:
            for line in self._proc.stdout:
                self._lines.put(line)
        except Exception:  # 管道被关：正常退出/被杀都会走到
            pass
        finally:
            self._lines.put(None)   # EOF 标记，让等待方立刻知道进程没了

    def _pump_stderr(self):
        try:
            for line in self._proc.stderr:
                with self._stderr_lock:
                    self._stderr.append(line)
                    if len(self._stderr) > _STDERR_LINES:
                        self._stderr = self._stderr[-_STDERR_LINES:]
        except Exception:
            pass

    def _stderr_tail(self, limit: int = 600) -> str:
        with self._stderr_lock:
            return _short("".join(self._stderr[-40:]), limit)

    def close(self):
        """关掉子进程。必须幂等：探测路径的 finally 可能和异常路径都调一次。"""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # ===== 协议 =====

    def _send(self, payload: dict):
        if self._proc is None:
            self._spawn()
        data = json.dumps(payload, ensure_ascii=False) + "\n"
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            tail = self._stderr_tail()
            raise MCPError(
                f"服务启动后立刻退出了{('。它说：' + tail) if tail else ''}",
                kind="launch", reason="exited", body=tail,
            )

    def _read(self, msg_id: int, timeout: float):
        deadline = time.time() + timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise MCPError(f"{self.label} 在 {int(timeout)} 秒内没有回应",
                               kind="network", reason="timeout")
            try:
                line = self._lines.get(timeout=remain)
            except queue.Empty:
                continue
            if line is None:
                tail = self._stderr_tail()
                raise MCPError(
                    f"服务启动后立刻退出了{('。它说：' + tail) if tail else ''}",
                    kind="launch", reason="exited", body=tail,
                )
            line = (line or "").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self._noise += 1
                logger.debug(f"跳过 stdout 噪声行: {line[:120]}")
                if self._noise <= _NOISE_LIMIT:
                    continue
                raise MCPError(
                    f"{self.label} 输出的不是约定格式，可能把日志打到了标准输出",
                    kind="protocol", body=_short(line, 300), reason="noise",
                )
            if not isinstance(msg, dict):
                continue
            if msg.get("id") != msg_id:
                continue     # 通知，或别的请求的响应
            if msg.get("error"):
                err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                raise MCPError(err.get("message") or "未知错误",
                               code=err.get("code"), kind="rpc")
            return msg.get("result")

    def _request(self, method: str, params: dict = None, timeout: float = None,
                 notify: bool = False):
        if notify:
            self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})
            return None
        self._next_id += 1
        msg_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": msg_id, "method": method,
                    "params": params or {}})
        return self._read(msg_id, timeout or self.timeout)

    # ===== 协议动作（与 HTTP 客户端同形） =====

    def initialize(self) -> dict:
        params = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        }
        try:
            result = self._request("initialize", params, timeout=CONNECT_TIMEOUT) or {}
        except MCPError as e:
            # 新规范取消了握手，老服务必须有。不认这个方法的当作无需握手
            if e.code in (-32601, -32600):
                self._initialized = True
                return {}
            raise
        self.protocol_version = (result or {}).get("protocolVersion") or ""
        self.server_info = (result or {}).get("serverInfo") or {}
        try:
            self._request("notifications/initialized", notify=True)
        except MCPError as e:
            logger.debug(f"notifications/initialized 未确认（可忽略）: {e}")
        self._initialized = True
        return result or {}

    def list_tools(self) -> list:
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
        if not self._initialized:
            self.initialize()
        result = self._request("tools/call",
                               {"name": name, "arguments": arguments or {}}) or {}
        is_error = bool(result.get("isError"))
        text = MCPClient._flatten(result.get("content"))
        return text, is_error


def probe_stdio(server: dict, timeout: float = CONNECT_TIMEOUT) -> dict:
    """探一个本地命令型服务。返回结构与 `mcp_client.probe()` 完全一致。"""
    started = time.time()
    command = (server.get("command") or "").strip()
    if not command:
        return {
            "ok": False, "tools": [], "error": "还没有填命令", "server_info": {},
            "elapsed_ms": 0,
            "observe": {"kind": "launch", "status": None, "sent_credential": False,
                        "www_authenticate": "", "content_type": "", "body_head": "",
                        "code": None, "reason": "missing", "protocol": ""},
        }

    client = StdioMCPClient(command, server.get("args") or [],
                            env=server.get("env") or {}, timeout=timeout)
    try:
        client.initialize()
        tools = client.list_tools()
        return {
            "ok": True,
            "tools": tools,
            "error": "",
            "server_info": client.server_info,
            "elapsed_ms": int((time.time() - started) * 1000),
            "observe": _observe(client, False),
        }
    except MCPError as e:
        return {
            "ok": False,
            "tools": [],
            "error": str(e),
            "server_info": {},
            "elapsed_ms": int((time.time() - started) * 1000),
            "observe": _observe(client, False, e),
        }
    except Exception as e:  # 兜底：不让畸形响应把接口打成 500
        logger.warning(f"stdio 探活异常（{client.label}）: {e}")
        observe = _observe(client, False)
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
    finally:
        client.close()
