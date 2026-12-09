"""PTC（Programmatic Tool Calling）执行：run_code + 文件队列工具桥。

模型写一段 Python，程序里 `import omni_tools` 调用平台工具；SDK 与宿主通过
工作区里的隐藏队列目录通信（写请求文件 → 宿主执行 → 写响应文件），因此
**不需要开放沙箱网络**，也不需要把服务端模块暴露给沙箱。

宿主侧每条工具调用都走 `execute_gated()`，并发额度与审计不绕过；
需要审批的工具不进入 PTC 白名单（代码里调用会直接报错）。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid

from agent.logger import get_logger
from agent.parallel_executor import execute_gated

logger = get_logger("ptc")

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MAX_CALLS = 80            # 单次 run_code 内工具调用上限
_MAX_OUTPUT = 20000        # 回给模型的输出上限
_CALL_TIMEOUT = 120        # 单条工具调用等待上限（秒）
_POLL_INTERVAL = 0.02

# PTC 预设不启用的工具：运维/终端/浏览器/插件与工作流/技能创作/委派。
# 这些要么需要审批，要么会改变平台自身状态，不适合在代码里静默执行。
_PTC_EXCLUDE_PREFIX = ("diag_", "terminal_", "browser_")
_PTC_EXCLUDE = {
    "run_code", "delegate_dynamic", "delegate_parallel",
    "create_user_skill", "update_user_skill", "delete_user_skill",
    "restore_user_skill", "install_skill_template", "sync_skills_to_db",
    "mcp_add", "mcp_probe", "mcp_list", "declare_secret", "list_user_secrets",
}


def _available_tools(registry) -> list:
    """PTC 白名单：排除需审批、运维、终端、插件与技能创作类工具。"""
    out = []
    for name in sorted(registry.list_tools().keys()):
        if name in _PTC_EXCLUDE or name.startswith(_PTC_EXCLUDE_PREFIX):
            continue
        try:
            if registry.needs_approval(name):
                continue
        except Exception:
            continue
        out.append(name)
    return out


def _build_sdk(tools: list, registry, spool: str, call_timeout: int) -> str:
    """生成 omni_tools 模块源码：每个工具一个 **kwargs 函数。"""
    lines = [
        "import json as _json",
        "import os as _os",
        "import time as _time",
        "import uuid as _uuid",
        "",
        f"_SPOOL = {spool!r}",
        f"_CALL_TIMEOUT = {int(call_timeout)}",
        "",
        "def _call(name, kwargs):",
        "    _id = _uuid.uuid4().hex",
        '    _req = _os.path.join(_SPOOL, "req-" + _id + ".json")',
        '    _tmp = _req + ".tmp"',
        '    with open(_tmp, "w", encoding="utf-8") as _f:',
        '        _json.dump({"tool": name, "args": kwargs}, _f, ensure_ascii=False)',
        "    _os.replace(_tmp, _req)",
        "    _deadline = _time.time() + _CALL_TIMEOUT",
        '    _res = _os.path.join(_SPOOL, "res-" + _id + ".json")',
        "    while _time.time() < _deadline:",
        "        if _os.path.exists(_res):",
        '            with open(_res, "r", encoding="utf-8") as _f:',
        "                _data = _json.load(_f)",
        "            try:",
        "                _os.remove(_res)",
        "            except OSError:",
        "                pass",
        '            if _data.get("error"):',
        '                raise RuntimeError(str(_data.get("result") or "工具执行失败"))',
        '            return _data.get("result")',
        "        _time.sleep(0.02)",
        '    raise TimeoutError("工具调用超时: " + name)',
        "",
    ]
    for name in tools:
        info = registry.list_tools().get(name, {})
        desc = str(info.get("description") or "").strip().splitlines()[0][:160]
        lines.append(f"def {name}(**kwargs):")
        lines.append(f"    {json.dumps(desc, ensure_ascii=False)}")
        lines.append(f"    return _call({name!r}, kwargs)")
        lines.append("")
    return "\n".join(lines)


class _Bridge(threading.Thread):
    """宿主侧守护线程：把 SDK 的请求文件变成真实的工具调用。"""

    def __init__(self, registry, spool, user_id, public_id, session_id, allowed):
        super().__init__(daemon=True)
        self.registry = registry
        self.spool = spool
        self.user_id = user_id
        self.public_id = public_id
        self.session_id = session_id
        self.allowed = set(allowed)
        self.calls = 0
        self.errors = 0
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                names = os.listdir(self.spool)
            except OSError:
                break
            for fn in names:
                if not (fn.startswith("req-") and fn.endswith(".json")):
                    continue
                rid = fn[4:-5]
                path = os.path.join(self.spool, fn)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        req = json.load(f)
                except Exception:
                    continue
                try:
                    os.remove(path)
                except OSError:
                    pass
                payload = self._exec(req)
                self._write(rid, payload)
            time.sleep(_POLL_INTERVAL)

    def _exec(self, req):
        tool = str((req or {}).get("tool") or "")
        args = (req or {}).get("args") or {}
        if not isinstance(args, dict):
            args = {}
        if tool not in self.allowed:
            self.errors += 1
            return {"error": True,
                    "result": f"[PTC] 该工具在 PTC 模式下不可用: {tool}（需审批或属于平台管理类）"}
        if self.calls >= _MAX_CALLS:
            self.errors += 1
            return {"error": True, "result": f"[PTC] 单次运行最多 {_MAX_CALLS} 次工具调用，已停止"}
        self.calls += 1
        try:
            result, error = execute_gated(
                self.registry, tool, args, self.user_id, self.public_id,
                session_id=self.session_id,
            )
        except Exception as e:
            self.errors += 1
            return {"error": True, "result": f"[PTC] 工具执行异常: {e}"}
        if error:
            self.errors += 1
        return {"error": bool(error), "result": result}

    def _write(self, rid, payload):
        path = os.path.join(self.spool, f"res-{rid}.json")
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, default=str)
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"[PTC] 写回结果失败: {e}")


def _wrap_code(code: str, sdk_source: str) -> str:
    """把用户代码包成沙箱要求的 execute() 函数，并注入 omni_tools。"""
    body = "\n".join("    " + line if line.strip() else "" for line in code.splitlines())
    return (
        "def execute():\n"
        "    import types as _t, sys as _sys\n"
        "    _m = _t.ModuleType('omni_tools')\n"
        f"    exec({sdk_source!r}, _m.__dict__)\n"
        "    _sys.modules['omni_tools'] = _m\n"
        f"{body}\n"
        "    return ''\n"
    )


def run_ptc_code_tool(code: str = "", timeout=120, _user_id=None, _public_id=None,
                      _session_id=None) -> str:
    """工具入口：在沙箱里执行 PTC 程序，返回程序输出 + 调用统计。"""
    if not _user_id or not _public_id or not _session_id:
        return "[PTC] 缺少用户或会话身份，无法执行。"
    code = str(code or "")
    if not code.strip():
        return "[PTC] code 不能为空：请把任务写成一段 Python 程序。"
    try:
        timeout = max(10, min(int(timeout or 120), 300))
    except Exception:
        timeout = 120

    try:
        # 服务以 `python server/main.py` 启动时，全局单例挂在 __main__；
        # 直接 import server.main 会拿到另一份模块（注册表为空）。
        try:
            from __main__ import get_tool_registry, get_sandbox_pool
        except ImportError:
            from server.main import get_tool_registry, get_sandbox_pool
        registry = get_tool_registry()
        sandbox_pool = get_sandbox_pool()
        if registry is None or sandbox_pool is None:
            return "[PTC] 工具环境未就绪（注册表/沙箱未初始化）。"
    except Exception as e:
        return f"[PTC] 工具环境初始化失败: {e}"

    from agent.session_files import workspace_dir
    ws = workspace_dir(_PROJECT_ROOT, str(_public_id), str(_session_id))
    spool = os.path.join(ws, ".ptc", uuid.uuid4().hex)
    try:
        os.makedirs(spool, exist_ok=True)
    except OSError as e:
        return f"[PTC] 创建运行目录失败: {e}"

    allowed = _available_tools(registry)
    sdk = _build_sdk(allowed, registry, spool, _CALL_TIMEOUT)
    bridge = _Bridge(registry, spool, int(_user_id), str(_public_id),
                     str(_session_id), allowed)
    bridge.start()
    try:
        sandbox = sandbox_pool.get(int(_user_id))
        out = sandbox.execute(
            _wrap_code(code, sdk), {}, timeout=timeout,
            user_id=int(_user_id), public_id=str(_public_id),
            session_id=str(_session_id), tool_name="run_code",
        )
    except Exception as e:
        logger.error(f"[PTC] 执行异常: {e}")
        out = f"[PTC] 执行异常: {e}"
    finally:
        bridge.stop()
        bridge.join(timeout=3)
        shutil.rmtree(spool, ignore_errors=True)

    summary = (f"\n\n[PTC] 工具调用 {bridge.calls} 次"
               f"（失败 {bridge.errors} 次）")
    result = str(out or "").strip()
    if len(result) > _MAX_OUTPUT:
        result = result[:_MAX_OUTPUT] + "\n... [输出过长已截断]"
    return result + summary
