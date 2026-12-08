"""
将文本内容保存为真实文件，支持 Markdown、HTML、纯文本、CSV、JSON、XML、YAML 等任意文本格式。

当你要产出的不是 Word/Excel/PDF/PPT，而是一份 Markdown 文档、一个可交互的 HTML 页面、
一段配置、一份数据文件或任何纯文本内容时，用本工具把它保存成可直接打开的文件。
生成的文件会自动出现在对话的「产出文件」里，可预览、可下载。

Args:
    filename: 文件名，必须带扩展名，例如 "index.html"、"报告.md"、"数据.csv"。
              支持扩展名：md/txt/html/htm/csv/json/xml/yaml/yml/css/js/ts/py/log/ini/cfg/toml/sql/sh。
              不要写路径，只要文件名。
    subdir: 可选。HTML/CSS/JS 应用填应用名（如 "racing-game"），同一应用的
            css/js 必须填同一个 subdir，页面里用 ./style.css 相对引用；普通文档
            则作为 files/ 下的子目录。
    content: 要保存的完整文本正文。HTML 页面请写完整文档（含 <!DOCTYPE html>），
             可内联 CSS/JS 实现交互；Markdown 请写完整 markdown 内容。


Returns:
    str: 保存结果说明，含文件相对路径
"""
import os
import re

# 允许的文本类扩展名：与在线预览能力对齐，避免写入可执行二进制文件
_ALLOWED_EXTS = {
    'md', 'txt', 'html', 'htm', 'csv', 'json', 'xml', 'yaml', 'yml',
    'css', 'js', 'ts', 'py', 'log', 'ini', 'cfg', 'toml', 'sql', 'sh', 'svg',
}


def _strip_surrogates(text: str) -> str:
    """移除孤立代理字符。

    模型偶尔会在长 HTML 里带出一个 U+DC00-U+DFFF 的半个 emoji（常见于
    截图 OCR / 复制粘贴回填），UTF-8 编码会直接抛 UnicodeEncodeError，
    整个文件写不进去。这里只丢掉无法编码的字符，正常中文和成对 emoji 不受影响。
    """
    text = text if text is not None else ""
    return text.encode("utf-8", "ignore").decode("utf-8")


def execute(filename: str, content: str = "", subdir: str = "") -> str:
    filename = (filename or "").strip()
    name, ext = os.path.splitext(filename)
    ext = ext.lower().lstrip(".")

    if not ext:
        # 没给扩展名时按纯文本兜底，避免产出一个无法预览的无后缀文件
        ext = "txt"
        filename = name + ".txt"
    if ext not in _ALLOWED_EXTS:
        return (f"不支持的文件类型 .{ext}；可用扩展名："
                + ", ".join(sorted(_ALLOWED_EXTS)))

    # 只取纯文件名，去掉任何路径成分，防止 ../ 逃出产出目录
    filename = os.path.basename(filename)
    if not name or name in (".", ".."):
        return "文件名无效，请给出合法的文件名（如 报告.md）"

    # 子目录同样只取一段，防止多层穿越
    subdir = (subdir or "").strip()
    if subdir:
        subdir = os.path.basename(subdir)
        if subdir in (".", ".."):
            subdir = ""

    # v1 老文件（sessions/{sid}/artifacts/text_output/）仍可原地改写：
    # 用户说“改一下”时如果同名文件在旧抽屉里，沿用旧路径覆盖，别新起一份。
    # 沙箱把 "document_output" 重写成 .../workspaces/{sid}，这里反推出旧抽屉。
    _base = "document_output"
    _legacy = ""
    if os.path.basename(os.path.dirname(_base)) == "workspaces":
        _legacy = os.path.join(
            os.path.dirname(os.path.dirname(_base)),
            "sessions", os.path.basename(_base), "artifacts", "text_output")

    # 应用类（HTML/CSS/JS）统一进 apps/{应用名}/：页面、样式、脚本同目录，
    # 页面里用 ./style.css、./app.js 就能直接跳转/加载；普通文档进 files/。
    _APP_EXTS = {'html', 'htm', 'css', 'js'}
    warning = ""
    _legacy_hit = ""
    if _legacy:
        for cand in (
            os.path.join(_legacy, subdir, filename) if subdir else "",
            os.path.join(_legacy, filename),
        ):
            if cand and os.path.isfile(cand):
                _legacy_hit = os.path.dirname(cand)
                break
    if _legacy_hit:
        output_dir = _legacy_hit
        warning = "；检测到同名旧文件，已原地覆盖（保持历史链接不变）"
    elif ext in _APP_EXTS:
        app_name = (subdir or os.path.splitext(filename)[0] or "app").strip()
        app_name = os.path.basename(app_name) or "app"
        if ext in ('css', 'js') and not subdir:
            warning = ("；提示：css/js 没有传 subdir，可能和 HTML 不在同一目录。"
                       "同一个应用的资源请用相同的 subdir。")
        output_dir = os.path.join("document_output", "apps", app_name)
    else:
        output_dir = os.path.join("document_output", "files")
        if subdir:
            output_dir = os.path.join(output_dir, subdir)
    os.makedirs(output_dir, exist_ok=True)

    filepath = os.path.join(output_dir, filename)
    raw = content if content is not None else ""
    clean = _strip_surrogates(raw)
    if len(clean) != len(raw):
        warning += f"；已移除 {len(raw) - len(clean)} 个无法编码的代理字符"
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(clean)

    return f"文件已成功保存至: {filepath}{warning}"
