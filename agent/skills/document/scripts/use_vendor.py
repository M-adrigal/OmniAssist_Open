"""把本地精选前端依赖复制到当前应用的 vendor/ 目录。

只从 static/app-vendor/manifest.json 里取文件，不联网、不接受任意 URL。
复制后 HTML 用 ./vendor/xxx.js 引用，CSP 的 'self' 才能放行。
"""
import hashlib
import json
import os
import re


_MANIFEST = os.path.join("static", "app-vendor", "manifest.json")
_APP_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _load_manifest() -> dict:
    with open(_MANIFEST, "r", encoding="utf-8") as f:
        return json.load(f)


def _read_deps(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"libraries": []}
    except (OSError, ValueError):
        return {"libraries": []}


def _write_deps(path: str, deps: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(deps, f, ensure_ascii=False, indent=2)


def execute(lib: str, app: str, version: str = "") -> str:
    """安装一个本地 vendor 依赖。

    Args:
        lib: 依赖名，例如 chart.js / three / echarts（先用 list_vendor_libs 查）。
        app: 应用名，与 save_text 的 subdir 一致，例如 racing-game。
        version: 可选版本；留空取目录里的唯一/最新版本。
    """
    lib = (lib or "").strip()
    app = (app or "").strip()
    version = (version or "").strip()
    if not _APP_RE.match(app):
        return "应用名不合法：只能使用字母、数字、下划线和短横线（1-64 字符）"

    try:
        manifest = _load_manifest()
    except (OSError, ValueError) as e:
        return f"读取本地依赖清单失败：{e}"

    matches = [x for x in (manifest.get("libraries") or []) if x.get("name") == lib]
    if version:
        matches = [x for x in matches if x.get("version") == version]
    if not matches:
        names = sorted({x.get("name") for x in (manifest.get("libraries") or [])})
        return f"没有本地依赖 {lib} {version}；可用：{', '.join(names) or '（空）'}"

    # 同名多版本时取版本号最大的一个（清单很小，直接字符串排序够用）
    item = sorted(matches, key=lambda x: str(x.get("version") or ""))[-1]
    src = os.path.join("static", "app-vendor", item["entry"])
    if not os.path.isfile(src):
        return f"依赖文件缺失：{item['entry']}"

    with open(src, "rb") as f:
        payload = f.read()
    digest = hashlib.sha256(payload).hexdigest()
    if item.get("sha256") and digest != item["sha256"]:
        return "依赖文件校验失败（sha256 不匹配），已拒绝复制"

    out_dir = os.path.join("document_output", "apps", app, "vendor")
    os.makedirs(out_dir, exist_ok=True)
    out_name = item.get("file") or os.path.basename(src)
    out_path = os.path.join(out_dir, out_name)
    with open(out_path, "wb") as f:
        f.write(payload)

    # 许可证一起复制，避免分发时丢版权声明
    license_file = item.get("license_file")
    if license_file:
        lic_src = os.path.join("static", "app-vendor", license_file)
        if os.path.isfile(lic_src):
            with open(lic_src, "rb") as rf:
                lic = rf.read()
            with open(os.path.join(out_dir, os.path.basename(license_file)), "wb") as wf:
                wf.write(lic)

    deps_path = os.path.join("document_output", "apps", app, "deps.json")
    deps = _read_deps(deps_path)
    deps["libraries"] = [
        x for x in (deps.get("libraries") or [])
        if not (x.get("name") == item["name"])
    ]
    deps["libraries"].append({
        "name": item["name"],
        "version": item["version"],
        "file": f"vendor/{out_name}",
        "sha256": digest,
        "license": item.get("license", ""),
    })
    _write_deps(deps_path, deps)

    kind = item.get("kind") or "script"
    if kind == "module":
        snippet = f'<script type="module" src="./vendor/{out_name}"></script>'
    else:
        snippet = f'<script src="./vendor/{out_name}"></script>'
    return (
        f"已安装 {item['name']} {item['version']} 到 apps/{app}/vendor/{out_name}\n"
        f"HTML 引用：{snippet}\n"
        f"依赖清单：apps/{app}/deps.json\n"
        "注意：只能使用 ./vendor/ 相对路径，禁止改回 CDN 外链。"
    )
