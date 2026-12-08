"""会话级交互式终端（PTY）。

只给 Agent 用：每个 (user_id, session_id) 一个独立 bash，工作目录固定在该会话
workspace。命令执行仍是任意命令，因此工具注册为 write 级、需要审批；这里不把它
伪装成安全沙箱——真正的隔离由宿主/容器负责。
"""
import atexit
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import threading
import time
import uuid

from agent.logger import get_logger

logger = get_logger("terminal")

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SESSIONS = {}
_LOCK = threading.RLock()
_MAX_BUF = 128 * 1024
_IDLE_CLOSE = 30 * 60
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# 直接启动宿主机 Chrome 会绕过平台浏览器管理，并触发 macOS「Chrome Safe Storage」
# 钥匙串弹窗；模型应使用 browser_* / screenshot_app。
_INTERACTIVE_RE = re.compile(r"^\s*(python3?|node|bash|sh|zsh|irb|sqlite3|psql|mysql)\s*(?:-q)?\s*$", re.IGNORECASE)
_HOST_CHROME_RE = re.compile(
    r"(/Applications/Google Chrome\.app/Contents/MacOS/Google Chrome"
    r"|Google Chrome\.app/Contents/MacOS/Google Chrome"
    r"|\bopen\s+-a\s+[\"']?Google Chrome"
    r"|\bgoogle-chrome\b|\bchromium\b)",
    re.IGNORECASE,
)


def _workspace(public_id: str, session_id: str) -> str:
    if not public_id or not session_id:
        raise RuntimeError("缺少用户或会话身份")
    from agent.session_files import workspace_dir, ensure_workspace
    ws = workspace_dir(_PROJECT_ROOT, str(public_id), str(session_id))
    if os.path.isdir(ws):
        return ws
    # 共享工作区的 session 依赖 workspaces/{sid} -> {wid} 链接；链接被清理/还没建时
    # 退回 canonical workspace，避免「终端打不开但文件都还在」。
    try:
        from server.database import get_session
        s = get_session(str(session_id)) or {}
        wid = s.get("workspace_id") or ""
        if wid:
            canonical = workspace_dir(_PROJECT_ROOT, str(public_id), str(wid))
            if not os.path.isdir(canonical):
                ensure_workspace(_PROJECT_ROOT, str(public_id), str(wid), s.get("title") or "")
            if os.path.isdir(canonical):
                logger.warning("终端会话工作区链接缺失，改用 canonical workspace: session=%s wid=%s",
                               session_id, wid)
                return canonical
    except Exception as e:
        logger.warning("终端解析工作区失败 session=%s: %s", session_id, e)
    raise RuntimeError("会话工作区不存在")


def _clean(text: str) -> str:
    return _ANSI_RE.sub("", text or "").replace("\r\n", "\n").replace("\r", "")


def _sandbox_mode() -> str:
    mode = (os.environ.get("TERMINAL_SANDBOX") or "host").strip().lower()
    return mode if mode in ("host", "docker", "require") else "host"


def _docker_command(workspace: str, public_id: str = "") -> list:
    """构造终端容器命令。网络默认 none；需要出网时显式配置。"""
    docker = shutil.which("docker")
    if not docker:
        for p in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker",
                  os.path.expanduser("~/.local/bin/docker"), "/usr/bin/docker"):
            if os.path.isfile(p):
                docker = p
                break
    if not docker:
        raise RuntimeError("未找到 docker，无法启用 TERMINAL_SANDBOX=docker")
    image = os.environ.get("TERMINAL_DOCKER_IMAGE", "omniassist-terminal:latest")
    network = os.environ.get("TERMINAL_DOCKER_NETWORK", "none")
    name = "omni-term-" + uuid.uuid4().hex[:12]
    cmd = [
        docker, "run", "--rm", "--init", "-i", "--name", name,
        "--network", network,
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=256", "--memory=512m",
        "-v", f"{os.path.abspath(workspace)}:/workspace:rw",
        "-w", "/workspace",
        "-e", "HOME=/workspace",
        "-e", "TERM=xterm-256color",
        "-e", "NO_COLOR=", 
        "-e", "PYTHONUNBUFFERED=1",
    ]
    if network != "none":
        cmd += ["--add-host", "host.docker.internal:host-gateway"]
        # 终端走宿主出口代理时使用；容器内 127.0.0.1 不是宿主。
        if os.environ.get("TERMINAL_DOCKER_PROXY", "0") == "1":
            try:
                from server.net.egress_proxy import get_proxy_url
                p = get_proxy_url("strict", public_id).replace("127.0.0.1", "host.docker.internal")
                cmd += ["-e", f"HTTP_PROXY={p}", "-e", f"HTTPS_PROXY={p}",
                        "-e", f"ALL_PROXY={p}", "-e", "NO_PROXY=localhost,127.0.0.1,::1"]
            except Exception:
                pass
    cmd += [image, "/bin/bash", "--noprofile", "--norc", "-i"]
    return cmd


class TerminalSession:
    def __init__(self, key, workspace: str, public_id: str = ""):
        self.key = key
        self.workspace = workspace
        self.created = time.time()
        self.last_used = time.time()
        self.master, slave = pty.openpty()
        mode = _sandbox_mode()
        self.sandbox = mode
        shell = os.environ.get("TERMINAL_SHELL") or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
        try:
            from server.net.egress_proxy import get_proxy_url
            _proxy_url = get_proxy_url("strict", public_id)
        except Exception:
            _proxy_url = ""
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": workspace,
            "TERM": "xterm-256color",
            "NO_COLOR": "",
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
            "PYTHONUNBUFFERED": "1",
            "PS1": "$ ",
            "PS2": "> ",
            "PROMPT_COMMAND": "",
        }
        if _proxy_url:
            env.update({
                "HTTP_PROXY": _proxy_url, "HTTPS_PROXY": _proxy_url,
                "ALL_PROXY": _proxy_url, "NO_PROXY": "localhost,127.0.0.1,::1",
            })
        if mode in ("docker", "require"):
            try:
                args = _docker_command(workspace, public_id)
            except Exception:
                if mode == "require":
                    raise
                logger.warning("Docker 终端不可用，退回宿主 PTY")
                mode = "host"
                self.sandbox = mode
                args = [shell, "--noprofile", "--norc", "-i"] if shell.endswith("bash") else [shell, "-i"]
            # Docker CLI 需要宿主 HOME/DOCKER_CONFIG 才能找到 Colima/Desktop 的 context；
            # 容器内的 HOME 由 -e HOME=/workspace 单独控制。
            cli_env = dict(env)
            cli_env["HOME"] = os.environ.get("HOME", cli_env.get("HOME", workspace))
            for k in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"):
                if os.environ.get(k):
                    cli_env[k] = os.environ[k]
            self.proc = subprocess.Popen(
                args, cwd=workspace, env=cli_env, stdin=slave, stdout=slave,
                stderr=slave, start_new_session=True,
            )
            os.close(slave)
            os.set_blocking(self.master, False)
            self._buf = ""
            self._lock = threading.Lock()
            self._drain_initial()
            return
        args = [shell, "--noprofile", "--norc", "-i"] if shell.endswith("bash") else [shell, "-i"]
        self.proc = subprocess.Popen(
            args, cwd=workspace, env=env, stdin=slave, stdout=slave,
            stderr=slave, start_new_session=True,
        )
        os.close(slave)
        os.set_blocking(self.master, False)
        self._buf = ""
        self._lock = threading.Lock()
        self._drain_initial()

    def _drain_initial(self):
        # 吃掉 bash 启动时的提示符/无意义输出
        deadline = time.time() + 0.4
        while time.time() < deadline:
            r, _, _ = select.select([self.master], [], [], 0.05)
            if not r:
                continue
            try:
                data = os.read(self.master, 65536)
            except OSError:
                break
            if not data:
                break
            self._buf += data.decode("utf-8", "replace")
        self._buf = ""

    def _read_into(self, timeout: float) -> str:
        out = []
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self.master], [], [], min(0.08, max(0.01, end - time.time())))
            if not r:
                continue
            try:
                data = os.read(self.master, 65536)
            except OSError:
                break
            if not data:
                break
            out.append(data.decode("utf-8", "replace"))
        return "".join(out)

    def read_raw(self, timeout: float = 0.2) -> str:
        """给 xterm WebSocket 用的原始输出（保留 ANSI）。"""
        with self._lock:
            self.last_used = time.time()
            return self._read_into(timeout)

    def write_raw(self, data: str) -> None:
        """给 xterm WebSocket 用的原始输入，不读回显。"""
        with self._lock:
            self.last_used = time.time()
            try:
                os.write(self.master, str(data).encode("utf-8"))
            except OSError:
                pass

    def resize(self, cols: int, rows: int) -> None:
        """同步 PTY 窗口大小；xterm 尺寸变化时调用。"""
        try:
            import fcntl
            import struct
            import termios
            cols = max(20, min(int(cols or 80), 400))
            rows = max(5, min(int(rows or 24), 200))
            fcntl.ioctl(self.master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
        except Exception:
            pass

    def write(self, data: str) -> str:
        with self._lock:
            self.last_used = time.time()
            os.write(self.master, str(data).encode("utf-8"))
            time.sleep(0.08)
            return _clean(self._read_into(0.25))[-_MAX_BUF:]

    def run(self, command: str, timeout: float = 30) -> str:
        with self._lock:
            self.last_used = time.time()
            os.write(self.master, (str(command) + "\n").encode("utf-8"))
            deadline = time.time() + max(1.0, min(float(timeout or 30), 120))
            chunks = []
            last_data = time.time()
            while time.time() < deadline:
                r, _, _ = select.select([self.master], [], [], 0.1)
                if r:
                    try:
                        data = os.read(self.master, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data.decode("utf-8", "replace"))
                    last_data = time.time()
                elif time.time() - last_data > 0.45:
                    break
            text = _clean("".join(chunks))
            # 命里常见的空提示符行没有信息量，压掉
            lines = [ln for ln in text.split("\n") if ln.strip() not in ("", "$", "#", ">")]
            return "\n".join(lines)[-_MAX_BUF:]

    def close(self):
        try:
            if self.proc.poll() is None:
                try:
                    os.write(self.master, b"exit\n")
                except OSError:
                    pass
                # bash 的交互子进程（python REPL 等）不在同一进程，单 terminate bash
                # 会留下仍然占着工作区 cwd 的子进程；整个会话组一起收。
                try:
                    import signal
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except Exception:
                    self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(self.proc.pid), 9)
                    except Exception:
                        self.proc.kill()
        except Exception:
            pass
        try:
            os.close(self.master)
        except OSError:
            pass


def get_terminal(user_id, public_id, session_id, tab="main"):
    """供人工 xterm WebSocket 复用会话 PTY。"""
    return _get(user_id, public_id, session_id, tab=tab, create=True)


def _get(user_id, public_id, session_id, create=True, tab="main"):
    key = (int(user_id or 0), str(session_id or ""), str(tab or "main"))
    with _LOCK:
        s = _SESSIONS.get(key)
        if s and (s.proc.poll() is not None or time.time() - s.last_used > _IDLE_CLOSE):
            try: s.close()
            except Exception: pass
            _SESSIONS.pop(key, None)
            s = None
        if s is None and create:
            s = TerminalSession(key, _workspace(public_id, session_id), public_id)
            _SESSIONS[key] = s
        return s


def terminal_run_tool(command: str = "", timeout=30, _user_id=None, _public_id=None,
                      _session_id=None, _tab="main", commands=None):
    """执行一条命令或一组命令；返回 output / cwd / exit_code。

    `commands` 是批量入口：同组命令用一次 PTY 写入、一次审批执行，
    避免 `ls`、`cat`、`grep` 各占一轮模型调用。
    """
    if isinstance(commands, (list, tuple)) and commands:
        script = "\n".join(str(c) for c in commands if str(c).strip())
    else:
        script = str(command or "")
    if not script.strip():
        return {"error": "command 不能为空"}
    if _HOST_CHROME_RE.search(script):
        return {"error": "不要直接启动宿主机 Chrome（会触发钥匙串弹窗）。"
                         "浏览器交互用 browser_open/browser_click/browser_screenshot；"
                         "应用截图用 screenshot_app。"}
    try:
        s = _get(_user_id, _public_id, _session_id, tab=_tab)
        # 交互式 REPL 不能追加标记命令，否则标记会被当成 REPL 输入；
        # 这种调用只返回输出，cwd/exit_code 留空，由后续 terminal_read 读取。
        if _INTERACTIVE_RE.match(script.strip()) and "\n" not in script.strip():
            return {"output": s.run(script, timeout=timeout), "cwd": "", "exit_code": None,
                    "session": str(_session_id), "sandbox": s.sandbox}
        # 末尾打两个标记，一次拿到退出码和真实 cwd；模型不用再靠 pwd 猜目录。
        wrapped = (script + "\n"
                   "__omni_ec=$?\n"
                   "printf '\\n__OMNI_EXIT__%s\\n' \"$__omni_ec\"\n"
                   "printf '__OMNI_CWD__%s\\n' \"$PWD\"\n")
        raw = s.run(wrapped, timeout=timeout)
        cwd = ""
        exit_code = None
        # 交互式 shell 会回显整段包装脚本（宿主机/容器回显范围不同）。
        # 先去掉回显，再解析标记；标记行本身不进入 output。
        if raw.startswith(wrapped):
            raw = raw[len(wrapped):]
        elif raw.startswith(script + "\n"):
            raw = raw[len(script) + 1:]
        m_exit = re.search(r"__OMNI_EXIT__(\d+)", raw)
        if m_exit:
            exit_code = int(m_exit.group(1))
        m_cwd = re.search(r"^__OMNI_CWD__(.+)$", raw, re.MULTILINE)
        if m_cwd:
            cwd = m_cwd.group(1).strip()
        # cd 到工作区外只允许只读检查；执行完立刻把 PTY 拉回工作区，
        # 避免下一次相对路径写入意外落到平台源码/宿主目录。
        if cwd and cwd != s.workspace and not cwd.startswith(s.workspace + os.sep):
            try:
                s.run("cd " + shlex.quote(s.workspace), timeout=3)
                cwd = s.workspace
            except Exception:
                pass

        def _is_noise(ln: str) -> bool:
            t = ln.strip()
            if not t:
                return False
            if "__omni_ec" in t or "__OMNI_EXIT__" in t or "__OMNI_CWD__" in t:
                return True
            if t.startswith("printf ") or t.startswith("$ ") or t.startswith("# "):
                return True
            if re.match(r"^bash-?[\d.]*#\s*", t):
                return True
            return False

        _lines = [ln for ln in raw.splitlines() if not _is_noise(ln)]
        _first = script.strip().splitlines()[0].strip() if script.strip() else ""
        if _lines and _first and _lines[0].strip() == _first:
            _lines = _lines[1:]
        body = "\n".join(_lines).strip()
        if not m_exit:
            body = body.replace("__OMNI_CWD__", "").replace("__OMNI_EXIT__", "").strip()
        return {"output": body, "cwd": cwd, "exit_code": exit_code,
                "session": str(_session_id), "sandbox": s.sandbox}
    except Exception as e:
        logger.warning(f"[TERMINAL] run 失败: {e}")
        return {"error": f"终端执行失败: {e}"}


def terminal_write_tool(data: str, _user_id=None, _public_id=None, _session_id=None, _tab="main"):
    try:
        s = _get(_user_id, _public_id, _session_id, tab=_tab)
        return {"output": s.write(str(data)), "session": str(_session_id),
                "sandbox": s.sandbox}
    except Exception as e:
        return {"error": f"终端写入失败: {e}"}


def terminal_read_tool(timeout=1, _user_id=None, _public_id=None, _session_id=None, _tab="main"):
    try:
        s = _get(_user_id, _public_id, _session_id, tab=_tab)
        return {"output": _clean(s._read_into(float(timeout or 1)))[-_MAX_BUF:],
                "session": str(_session_id), "sandbox": s.sandbox}
    except Exception as e:
        return {"error": f"终端读取失败: {e}"}


def terminal_close_tool(_user_id=None, _public_id=None, _session_id=None, _tab="main"):
    """关闭一个终端标签；_tab 为空时关闭该会话全部标签。"""
    uid, sid = int(_user_id or 0), str(_session_id or "")
    with _LOCK:
        if _tab:
            targets = [_SESSIONS.pop((uid, sid, str(_tab)), None)]
        else:
            targets = [v for k, v in list(_SESSIONS.items())
                       if k[0] == uid and k[1] == sid]
            for k in [k for k in _SESSIONS if k[0] == uid and k[1] == sid]:
                _SESSIONS.pop(k, None)
    targets = [t for t in targets if t]
    if not targets:
        return {"closed": False}
    sandbox = targets[0].sandbox
    for s in targets:
        s.close()
    return {"closed": True, "sandbox": sandbox, "count": len(targets)}


def cleanup_idle():
    now = time.time()
    with _LOCK:
        for key, s in list(_SESSIONS.items()):
            if s.proc.poll() is not None or now - s.last_used > _IDLE_CLOSE:
                try: s.close()
                except Exception: pass
                _SESSIONS.pop(key, None)


atexit.register(lambda: [s.close() for s in list(_SESSIONS.values())])
