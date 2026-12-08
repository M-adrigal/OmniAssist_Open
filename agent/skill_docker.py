"""Docker execution backend for user Skill scripts.

Host 上的 Python 钩子仍然保留，但只作为纵深防御；真正隔离由容器提供。
容器与宿主使用相同绝对路径挂载，因此 `_build_wrapper` 生成的文件边界逻辑
无需改写成另一套路径。

用法：
    SKILL_SANDBOX=docker   # 强制 Docker，不可用时报错
    SKILL_SANDBOX=auto     # 有镜像才用，开发环境可退回 host
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid

from agent.logger import get_logger

logger = get_logger("skill_docker")

DEFAULT_IMAGE = "omniassist-skill-sandbox:latest"


def docker_bin() -> str:
    p = shutil.which("docker")
    if p:
        return p
    for cand in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker",
                 os.path.expanduser("~/.local/bin/docker"), "/usr/bin/docker"):
        if os.path.isfile(cand):
            return cand
    return ""


def image_name() -> str:
    return (os.environ.get("SKILL_DOCKER_IMAGE") or DEFAULT_IMAGE).strip()


def image_exists(image: str = "") -> bool:
    d = docker_bin()
    if not d:
        return False
    try:
        r = subprocess.run([d, "image", "inspect", image or image_name()],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def mode() -> str:
    m = (os.environ.get("SKILL_SANDBOX") or "auto").strip().lower()
    return m if m in ("host", "docker", "require", "auto") else "auto"


def should_use_docker(profile: dict = None) -> bool:
    m = mode()
    if m == "host":
        return False
    if not docker_bin() or not image_exists():
        return False
    # auto 是开发/部署兜底：有网络声明的 Skill 需要 egress proxy 监听在
    # 容器可达地址；若仍绑 127.0.0.1，auto 继续走 host，避免“镜像建好了
    # 反而所有联网技能连不上”。显式 SKILL_SANDBOX=docker/require 不受此限。
    if m == "auto" and profile:
        caps = (profile.get("capabilities") or {})
        domains = ((caps.get("network") or {}).get("domains") or [])
        runtime = str(profile.get("runtime") or "").lower()
        bind = (os.environ.get("EGRESS_PROXY_BIND") or "127.0.0.1").strip()
        if domains and runtime != "docker" and bind not in ("0.0.0.0", "::"):
            return False
    return True


def run(wrapper: str, *, timeout: int, profile: dict, mounts: list,
        workdir: str = "", memory_mb: int = 512) -> subprocess.CompletedProcess:
    """在一次性容器中执行 wrapper，返回与 subprocess.run 兼容的结果。"""
    d = docker_bin()
    if not d:
        raise RuntimeError("未找到 docker，无法启用 SKILL_SANDBOX=docker")
    image = image_name()
    name = "omni-skill-" + uuid.uuid4().hex[:12]
    limits = (profile or {}).get("limits") or {}
    memory = int(limits.get("memory_mb") or memory_mb or 512)
    _proxy = str((profile or {}).get("_proxy_url") or "").strip()
    net = (os.environ.get("SKILL_DOCKER_NETWORK") or "").strip()
    if not net:
        net = "bridge" if _proxy else "none"
    cmd = [
        d, "run", "--rm", "--init", "--name", name,
        "--network", net,
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=128", f"--memory={memory}m",
        "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "-w", workdir or "/tmp",
        "-e", "HOME=/tmp",
        "-e", "PYTHONUNBUFFERED=1",
    ]
    if _proxy:
        _p = _proxy.replace("127.0.0.1", "host.docker.internal")
        cmd += [
            "--add-host", "host.docker.internal:host-gateway",
            "-e", f"HTTP_PROXY={_p}", "-e", f"HTTPS_PROXY={_p}",
            "-e", f"ALL_PROXY={_p}", "-e", "NO_PROXY=localhost,127.0.0.1,::1",
        ]
    # 同一绝对路径挂载：wrapper 里的 user_doc / skill_dir 边界仍然成立。
    seen = set()
    for host, mode_ in mounts:
        host = os.path.abspath(host)
        if not os.path.exists(host) or host in seen:
            continue
        seen.add(host)
        cmd += ["-v", f"{host}:{host}:{mode_}"]
    # 工作目录必须可写；如果没在挂载里，补一个只读项目根（不覆盖用户目录）。
    image_user = (os.environ.get("SKILL_DOCKER_USER") or "").strip()
    if not image_user:
        try:
            image_user = f"{os.getuid()}:{os.getgid()}"
        except AttributeError:
            image_user = ""
    if image_user:
        cmd += ["--user", image_user]
    cmd += [image, "python", "-c", wrapper]
    logger.info(f"Skill Docker 执行: image={image} network={net} memory={memory}m mounts={mounts}")
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    finally:
        # --rm 已清理；异常退出时再兜底一次（失败不影响主流程）。
        try:
            subprocess.run([d, "rm", "-f", name], capture_output=True, timeout=5)
        except Exception:
            pass
