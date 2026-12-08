"""列出可用的本地前端依赖库（离线 vendor 目录）。

当生成 HTML/CSS/JS 应用需要图表、3D、可视化等库时，先调用本工具确认
有没有现成的本地版本；不要再写 CDN 外链（CSP 会拦截）。
"""
import json
import os


_MANIFEST = os.path.join("static", "app-vendor", "manifest.json")


def execute() -> str:
    try:
        with open(_MANIFEST, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError:
        return "本地依赖目录不可用：static/app-vendor/manifest.json 不存在"
    libs = data.get("libraries") or []
    if not libs:
        return "本地依赖目录为空；请使用原生 JS/CSS，或让管理员补充 vendor 库。"
    lines = ["可用本地依赖（禁止改用 CDN）："]
    for lib in libs:
        lines.append(
            f"- {lib.get('name')} {lib.get('version')} "
            f"({lib.get('license')}) → use_vendor(lib=\"{lib.get('name')}\", "
            f"version=\"{lib.get('version')}\", app=\"应用名\")"
        )
    lines.append("复制后 HTML 用 ./vendor/{file} 相对路径引用。")
    return "\n".join(lines)
