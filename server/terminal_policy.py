"""终端命令风险分级：工作区内的生成/验证命令自动放行，只把真正高危的拦下来。

这不是沙箱，只是审批门的分流器。命令仍由宿主 PTY 执行；真正的隔离靠
TERMINAL_SANDBOX=docker。

两套口径（2026-12-01 调整）：

1. **工作区模式**（调用方传了 workspace）：默认放行。
   在会话工作区里写文件、跑 `node app.js`、`python3 patch.py`、`cat > .scratch/x`
   都属于应用生成/验证的日常动作，不该每步点一次「允许」。
   仍然要审批的只有：删除、安装依赖、联网、提权、越出工作区、后台常驻、
   命令替换/反引号（无法静态判定替换结果）。

2. **只读口径**（没传 workspace，兼容旧调用）：保持原来的保守白名单，
   只有 `ls/cat/grep/sed -n/find 只读` 这类命令免审批。

为什么不是「一律放行」：用户明确要求删除、安装依赖要拦；这些动作一旦误触
不可逆，而且生成应用并不需要它们。
"""
from __future__ import annotations

import os
import re
import shlex

# ---------- 只读口径（兼容旧调用，不传 workspace 时使用） ----------
_SAFE_BASE = {
    "pwd", "ls", "cat", "head", "tail", "grep", "rg", "wc", "file", "stat",
    "du", "df", "which", "type", "echo", "printf", "date", "uname",
    "sort", "uniq", "cut", "tr", "basename", "dirname", "realpath", "readlink",
    "cmp", "diff", "true", "false", "md5sum", "shasum", "sha256sum",
}
_SAFE_GIT = {"status", "log", "diff", "show", "rev-parse", "ls-files", "branch"}
_SAFE_NPM = {"--version", "ls", "list", "view"}
_SAFE_PY_NODE = {"--version", "-V"}
_SAFE_FIND_BAD = {
    "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0",
    "-fls", "-fprintf",
}
_SAFE_TAR_BAD = {
    "-x", "--extract", "-c", "--create", "-r", "--append", "-u", "--update",
    "--to-command", "--checkpoint-action",
}
_SAFE_GIT_BAD = {
    "checkout", "reset", "clean", "rm", "mv", "commit", "add", "push", "pull",
    "fetch", "apply", "stash", "rebase", "merge", "gc", "prune",
}
_REDIRECT_RE = re.compile(r">{1,2}\s*(?!/dev/null\b)\S")
_SUBST_RE = re.compile(r"(\$\(|`|\$\{[^}]*\})")
_BACKGROUND_RE = re.compile(r"(?:^|[^&<>])&(?![&\d])")
_SEPARATORS = re.compile(r"(\&\&|\|\||;|\n|\|)")

# ---------- 工作区模式：默认放行，只拦这些 ----------
_ALWAYS_ASK = {
    # 删除 / 覆盖 / 磁盘
    "rm", "rmdir", "shred", "unlink", "dd", "mkfs", "mkfs.ext4", "diskutil",
    "wipefs", "fdisk", "parted",
    # 权限 / 进程 / 系统
    "sudo", "su", "doas", "chmod", "chown", "chgrp", "kill", "pkill", "killall",
    "launchctl", "systemctl", "service", "crontab", "shutdown", "reboot", "halt",
    "mount", "umount", "security", "defaults", "osascript", "open", "xdg-open",
    # 网络
    "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "netcat", "telnet", "ftp",
    # 容器/虚拟化会越过工作区边界，必须逐次确认（docker ps 也不行：
    # 用户需要知道 agent 正在访问宿主机 Docker 守护进程）
    "docker", "docker-compose", "podman", "nerdctl", "colima", "kubectl",
    # 会执行任意命令的包装器（防「timeout 5 rm」绕过）
    "xargs", "eval", "exec", "env", "nohup", "timeout", "nice", "watch", "source", ".",
}
_ASK_IF_ARG = {
    # 这些命令本身可能安全，带这些参数就危险
    "find": {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint",
             "-fprint0", "-fls", "-fprintf"},
}
_PKG_MANAGERS = {"npm", "pnpm", "yarn", "bun", "pip", "pip3", "uv", "poetry", "conda",
                 "brew", "apt", "apt-get", "yum", "dnf", "apk", "npx"}
_PKG_SAFE = {
    # 只放「跑已有脚本 / 看版本 / 看清单」，安装与下载一律审批
    "npm": {"run", "test", "start", "--version", "-v", "ls", "list", "view"},
    "pnpm": {"run", "test", "start", "--version", "-v", "ls", "list", "view"},
    "yarn": {"run", "test", "start", "--version", "-v", "ls", "list", "info"},
    "bun": {"run", "test", "--version", "-v"},
    "pip": {"list", "show", "freeze", "--version", "-V"},
    "pip3": {"list", "show", "freeze", "--version", "-V"},
    "uv": {"run", "--version", "-V", "pip", "list"},
    "poetry": {"run", "--version", "-V", "show", "env"},
    "conda": {"list", "info", "--version", "-V"},
    "brew": set(),
    "apt": set(), "apt-get": set(), "yum": set(), "dnf": set(), "apk": set(),
    "npx": set(),
}
_SAFE_GIT_SUB = {"status", "log", "diff", "show", "rev-parse", "ls-files",
                 "branch", "describe", "blame"}
# 只读检查：允许在当前工作区外读取项目源码/日志，避免 agent 为看一个文件
# 反复弹审批；写入、删除、安装、联网、密钥/数据库仍然拦。
_READONLY_COMMANDS = {
    "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "sed", "ls", "find",
    "stat", "file", "wc", "du", "tree", "pwd", "ps", "which", "whereis", "type",
    "readlink", "realpath", "diff", "cmp", "md5sum", "shasum", "sha256sum",
}
_PROTECTED_READ_PREFIXES = (
    "/etc", "/var", "/root", "/proc", "/sys", "/boot", "/usr", "/bin", "/sbin",
    "/lib", "/opt", "/private/etc",
)
_INTERPRETERS = {"node", "python", "python3", "deno", "bun", "ruby", "php", "bash",
                 "sh", "zsh", "fish", "perl"}
# 写进解释器 -c/-e 或 terminal_write 的内容里出现这些 = 审批
_DANGER_TEXT_RE = re.compile(
    r"(?:^|[;&|]\s*|\bthen\s+|\bdo\s+)\s*"
    r"(rm|rmdir|shred|sudo|su|doas|dd|mkfs|chmod|chown|kill|pkill|killall|"
    r"launchctl|systemctl|shutdown|reboot|diskutil|mount|umount|"
    r"docker|docker-compose|podman|nerdctl|colima|kubectl|"
    r"curl|wget|ssh|scp|rsync|osascript|open)\b"
    r"|\b(?:pip3?|npm|pnpm|yarn|bun|brew|apt(?:-get)?|yum|dnf|apk|uv|poetry|conda)"
    r"\s+(?:install|add|i|upgrade|update|pack)\b"
    r"|\bgit\s+(?:push|pull|clone|reset|clean|checkout|rm)\b",
    re.I,
)
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# 即使路径在 workspace 内，也不自动放行这些敏感文件/目录的读取与写入。
_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|[/\\\s='\"])users\.db(?:$|[\s'\"/])"
    r"|(?:^|[/\\\s='\"])data/[^\s]*\.db(?:$|[\s'\"/])"
    r"|(?:^|[/\\\s='\"])\.env(?:$|[\s'\"/])"
    r"|(?:^|[/\\\s])(?:id_rsa|id_ed25519)(?:$|[\s'\"/])"
    r"|(?:^|[/\\\s])\.(?:ssh|aws|gnupg|kube)/"
    r"|(?:^|[/\\\s])(?:secret|token)s?(?:\.json|\.txt|/)",
    re.I,
)


def _outside_workspace(token: str, workspace: str | None) -> bool:
    """绝对路径 / ~ / .. 解析后不在 workspace 内 → True；/dev/null 例外。"""
    if token in ("/dev/null", "/dev/stdout", "/dev/stderr"):
        return False
    if token.startswith("~"):
        token = os.path.expanduser(token)
    if not workspace:
        if token.startswith("/"):
            return True
        return token == ".." or token.startswith("../") or "/../" in token
    try:
        root = os.path.abspath(workspace)
        if token.startswith("/"):
            target = os.path.abspath(token)
        elif token == ".." or token.startswith("../") or "/../" in token:
            target = os.path.abspath(os.path.join(root, token))
        else:
            return False
        return target != root and not target.startswith(root + os.sep)
    except Exception:
        return True


def _strip_heredocs(text: str) -> str:
    """去掉 heredoc 正文，只留下命令行本身。

    模型写临时脚本常用 `cat > .scratch/x.js << 'EOF' ... EOF`；正文里的引号/分号
    会让 shlex 解析失败，误判成「命令无法解析」。正文是数据，不参与命令判定。
    """
    lines = str(text or "").splitlines()
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = _HEREDOC_RE.search(line)
        i += 1
        if m:
            delim = m.group(2)
            while i < len(lines) and lines[i].strip() != delim:
                i += 1
            i += 1  # 跳过结束标记行
    return "\n".join(out)


def _split_top_level(text: str) -> list:
    """按 && / || / ; / 换行 / 管道拆分，但不动引号里的内容。"""
    out, buf = [], []
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if text.startswith("&&", i) or text.startswith("||", i):
            out.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in ";\n|":
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def _redirect_targets(text: str):
    """按字符扫描重定向目标，跳过引号内的 `>`（JS 代码里很常见）。"""
    i, quote = 0, None
    targets = []
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == ">" and not (i > 0 and text[i - 1] in "<>"):
            j = i + 1
            if j < n and text[j] == ">":
                j += 1
            while j < n and text[j] in " \t":
                j += 1
            if j >= n:
                break
            if text[j] in "'\"":
                q = text[j]
                j += 1
                start = j
                while j < n and text[j] != q:
                    j += 1
                targets.append(text[start:j])
            else:
                start = j
                while j < n and text[j] not in " \t|;&<>":
                    j += 1
                targets.append(text[start:j])
            i = j
            continue
        i += 1
    return [t for t in targets if t]


def _outside_redirects(text: str, workspace: str) -> str:
    """检查重定向目标；返回空串表示都在工作区内，否则返回原因。"""
    for target in _redirect_targets(text):
        target = target.strip()
        if not target or target.startswith("&"):
            continue
        if target in ("/dev/null", "/dev/stdout", "/dev/stderr"):
            continue
        if _outside_workspace(target, workspace):
            return f"重定向到工作区外：{target}"
    return ""


def _segment_workspace_safe(segment: str, workspace: str) -> tuple:
    """工作区模式：单段命令是否可自动放行。"""
    segment = segment.strip()
    if not segment:
        return True, ""
    try:
        parts = shlex.split(segment, posix=True)
    except Exception:
        return False, "命令无法解析"
    if not parts:
        return True, ""

    # --include=*.env / --exclude= 是 grep/find 的过滤条件，不是实际读取的文件。
    _check_parts = [a for a in parts
                    if not str(a).startswith(("--include=", "--exclude=", "--exclude-dir="))]
    if any(_SENSITIVE_PATH_RE.search(str(a)) for a in _check_parts):
        return False, "命令涉及数据库/密钥/敏感配置"
    # 去掉前置环境变量赋值（TESS_NODE=... node ...），值也做路径检查
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[0]):
        val = parts[0].split("=", 1)[1]
        if ("/" in val or val.startswith("..")) and _outside_workspace(val, workspace):
            return False, f"环境变量指向工作区外：{val}"
        parts = parts[1:]
    if not parts:
        return True, ""

    cmd = os.path.basename(parts[0])
    args = parts[1:]

    # 工作区外的只读源码/日志检查：不改变工作区，只读安全命令放行。
    if cmd in _READONLY_COMMANDS:
        if cmd == "sed" and any(a in ("-i", "--in-place") or a.startswith("--in-place=") for a in args):
            return False, "sed 原地修改文件"
        if cmd == "find" and any(a in _SAFE_FIND_BAD for a in args):
            return False, "find 带删除/执行动作"
        if cmd == "git" and (not args or args[0] not in _SAFE_GIT_SUB):
            return False, f"git {args[0] if args else '命令'} 会修改仓库或联网"
        for a in args:
            if a.startswith("/") and any(a == p or a.startswith(p + "/") for p in _PROTECTED_READ_PREFIXES):
                return False, f"拒绝读取系统敏感目录：{a}"
        return True, "工作区外只读检查"

    if cmd in _ALWAYS_ASK:
        return False, f"{cmd} 属于删除/安装/联网/提权等高风险命令"
    if cmd in _ASK_IF_ARG:
        if any(a in _ASK_IF_ARG[cmd] for a in args):
            return False, f"{cmd} 带删除/执行参数"
    if cmd == "cd":
        if not args:
            return True, ""
        if _outside_workspace(args[0], workspace):
            # terminal_run 把命令组放在子 shell 里执行，cd 不会把 PTY 留在外面；
            # 这里只允许与纯只读命令组合，写操作仍会由后续 segment 拦下。
            return True, "工作区外只读 cd（子 shell）"
        return True, ""
    if cmd == "git":
        sub = args[0] if args else ""
        if sub not in _SAFE_GIT_SUB:
            return False, f"git {sub or '命令'} 会修改仓库或联网"
    elif cmd in _PKG_MANAGERS:
        sub = args[0] if args else ""
        # 带 --version/-v 这类全局参数时允许
        if sub not in _PKG_SAFE.get(cmd, set()):
            return False, f"{cmd} {sub or '命令'} 可能安装/下载依赖"
        if any(a in ("install", "add", "upgrade", "update") for a in args[1:]):
            return False, f"{cmd} 子命令里仍带安装动作"
    elif cmd == "npx":
        return False, "npx 可能安装或下载依赖"

    # python -m pip install / uv pip install 这类「换层」的安装入口
    if cmd in ("python", "python3") and "pip" in args and (
            "install" in args or "download" in args or "ensurepip" in args):
        return False, "python -m pip 会安装依赖"

    if cmd in _INTERPRETERS:
        code = ""
        for i, a in enumerate(args):
            if a in ("-c", "-e", "--eval"):
                code = args[i + 1] if i + 1 < len(args) else ""
                break
        if code and _DANGER_TEXT_RE.search(code):
            return False, "解释器内联代码里包含删除/安装/联网/提权命令"

    for a in args:
        if a.startswith("-"):
            # --out=/tmp/x / --output=/tmp/x 这类等号参数也要看落点
            if "=" in a:
                val = a.split("=", 1)[1]
                if ("/" in val or val.startswith("..")) and _outside_workspace(val, workspace):
                    return False, f"参数落点在工作区外：{val}"
            continue
        if _outside_workspace(a, workspace):
            return False, f"路径跳出工作区：{a}"
    return True, ""


def _classify_readonly(text: str) -> dict:
    """旧的保守口径：只有只读白名单命令免审批。"""
    if not text:
        return {"auto_approve": False, "risk": "write", "reason": "空命令"}
    probe = re.sub(r"\d?>\s*/dev/null\b", "", text)
    probe = re.sub(r"\d?>&\d", "", probe)
    if _REDIRECT_RE.search(probe):
        return {"auto_approve": False, "risk": "write", "reason": "命令包含文件重定向"}
    if _BACKGROUND_RE.search(probe):
        return {"auto_approve": False, "risk": "write", "reason": "命令包含后台执行"}
    for segment in _SEPARATORS.split(probe):
        if segment in ("&&", "||", ";", "\n", "|"):
            continue
        ok, why = _segment_safe_readonly(segment)
        if not ok:
            return {"auto_approve": False, "risk": "write", "reason": why}
    return {"auto_approve": True, "risk": "read", "reason": "只读命令"}


def _segment_safe_readonly(segment: str) -> tuple:
    segment = segment.strip()
    if not segment:
        return True, ""
    try:
        parts = shlex.split(segment, posix=True)
    except Exception:
        return False, "命令无法解析"
    if not parts:
        return True, ""
    cmd = os.path.basename(parts[0])
    args = parts[1:]
    if any(a == "--output" or a.startswith("--output=") for a in args):
        return False, "命令带 --output 写文件"
    if _SUBST_RE.search(segment):
        return False, "包含命令替换或变量展开"
    if cmd in ("cd", "pushd", "popd"):
        if cmd != "cd":
            return False, "目录栈操作"
        if not args:
            return True, ""
        if _outside_workspace(args[0], None):
            return False, "cd 跳出工作区"
        return True, ""
    if cmd == "find":
        if any(a in _SAFE_FIND_BAD for a in args):
            return False, "find 带删除/执行动作"
    elif cmd == "tar":
        if any(a in _SAFE_TAR_BAD for a in args):
            return False, "tar 会写入/解包"
        if not any(a in ("-t", "-tf", "-tzf", "-tjf", "-tvf", "--list") for a in args):
            return False, "tar 不是列出模式"
    elif cmd == "unzip":
        if "-l" not in args and "-Z" not in args:
            return False, "unzip 不是列出模式"
    elif cmd == "gzip":
        if "-t" not in args:
            return False, "gzip 不是校验模式"
    elif cmd == "sed":
        if any(a in ("-i", "--in-place") for a in args):
            return False, "sed 原地修改"
        if any(re.search(r"(^|\s)[wW]\s", a) for a in args):
            return False, "sed 写文件"
    elif cmd == "git":
        sub = args[0] if args else ""
        if sub in _SAFE_GIT_BAD or sub not in _SAFE_GIT:
            return False, f"git {sub or '命令'} 会修改或联网"
    elif cmd in ("npm", "npx"):
        if cmd == "npx" or (args and args[0] not in _SAFE_NPM):
            return False, "npm/npx 可能安装或执行代码"
    elif cmd in ("python", "python3", "node", "deno"):
        if not any(a in _SAFE_PY_NODE for a in args):
            return False, "解释器可执行任意代码"
    elif cmd not in _SAFE_BASE:
        return False, f"{cmd} 不在只读白名单"
    for a in args:
        if a.startswith("-"):
            continue
        if _outside_workspace(a, None):
            return False, f"路径跳出工作区：{a}"
    return True, ""


def classify_terminal_command(command: str, workspace: str | None = None) -> dict:
    """返回 {auto_approve, risk, reason}。

    workspace 为空 → 旧只读口径；传了工作区 → 工作区内默认放行，只拦高危。
    """
    text = str(command or "").strip()
    if not text:
        return {"auto_approve": False, "risk": "write", "reason": "空命令"}
    if not workspace:
        return _classify_readonly(text)

    probe = _strip_heredocs(text)
    probe = re.sub(r"\d?>\s*/dev/null\b", "", probe)
    probe = re.sub(r"\d?>&\d", "", probe)
    if _SUBST_RE.search(probe):
        return {"auto_approve": False, "risk": "dangerous",
                "reason": "包含命令替换或反引号，无法静态判定"}
    if _BACKGROUND_RE.search(probe):
        return {"auto_approve": False, "risk": "dangerous", "reason": "命令包含后台执行"}

    why = _outside_redirects(probe, workspace)
    if why:
        return {"auto_approve": False, "risk": "dangerous", "reason": why}
    # cd 到工作区外时，任何重定向都可能落在外面的相对路径；整组拒绝自动放行。
    if _REDIRECT_RE.search(probe) and any(
            re.match(r"^cd\s", str(seg).strip()) for seg in _split_top_level(probe)):
        return {"auto_approve": False, "risk": "dangerous",
                "reason": "工作区外 cd 且包含文件重定向"}

    for segment in _split_top_level(probe):
        ok, reason = _segment_workspace_safe(segment, workspace)
        if not ok:
            return {"auto_approve": False, "risk": "dangerous", "reason": reason}
    return {"auto_approve": True, "risk": "workspace", "reason": "工作区内命令"}


def classify_terminal_write(data, workspace: str | None = None) -> dict:
    """终端写入（REPL 输入 / heredoc 结束符）的风险。

    写进 PTY 的文本本身不直接执行；但若包含一整条高危命令（例如 `rm -rf`），
    等同绕过 terminal_run 的审批，所以有高危字样时仍然问。
    """
    text = str(data or "")
    if not text.strip():
        return {"auto_approve": True, "risk": "write", "reason": "空输入"}
    if _DANGER_TEXT_RE.search(text):
        return {"auto_approve": False, "risk": "dangerous",
                "reason": "写入内容包含删除/安装/联网/提权命令"}
    return {"auto_approve": True, "risk": "write", "reason": "工作区终端输入"}


def classify_terminal_commands(commands, workspace: str | None = None) -> dict:
    if isinstance(commands, str):
        commands = [commands]
    if not commands:
        return {"auto_approve": False, "risk": "write", "reason": "空命令"}
    for cmd in commands:
        r = classify_terminal_command(cmd, workspace)
        if not r["auto_approve"]:
            return r
    if workspace:
        return {"auto_approve": True, "risk": "workspace", "reason": "工作区内命令"}
    return {"auto_approve": True, "risk": "read", "reason": "全部为只读命令"}
