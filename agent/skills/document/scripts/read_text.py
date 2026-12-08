"""读取本会话已经产出的文本文件原文。

用途：用户要求“改一下 / 调整 / 优化 / 重写”某个已生成的文件时，先调用本工具
把原文件读回来，再在原文基础上改，最后用 save_text 以**同一个文件名**覆盖。
不要凭对话历史里的印象重写，也不要把文件名改成 -v2 / -final / -新版 ——
那会留下两个文件，用户看到的是“旧的还在、新的又冒出来”。

Args:
    filename: 文件名，必须带扩展名，例如 "racing-game-webgl.html"、"报告.md"。
              只写文件名，不要写路径。
    subdir: 可选，文件所在的子目录名，与当时 save_text 的 subdir 一致。
            文件在文本产出根目录时留空。

Returns:
    str: 文件全文；文件不存在或不是文本文件时，返回明确原因和当前已有文件清单。
"""
import os

_ALLOWED_EXTS = {
    'md', 'txt', 'html', 'htm', 'csv', 'json', 'xml', 'yaml', 'yml',
    'css', 'js', 'ts', 'py', 'log', 'ini', 'cfg', 'toml', 'sql', 'sh', 'svg',
}
_MAX_CHARS = 120_000


def execute(filename: str, subdir: str = "") -> str:
    filename = os.path.basename((filename or "").strip())
    if not filename or filename in (".", ".."):
        return "文件名无效，请给出文件名（如 racing-game-webgl.html）"

    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext not in _ALLOWED_EXTS:
        return f"只能读取文本类文件（.{ext} 不支持）；可用扩展名：" + ", ".join(sorted(_ALLOWED_EXTS))

    subdir = os.path.basename((subdir or "").strip())
    if subdir in (".", ".."):
        subdir = ""

    # 新布局：应用在 apps/{app}/，文档在 files/；旧数据仍在 text_output/
    _base = "document_output"
    _legacy = ""
    if os.path.basename(os.path.dirname(_base)) == "workspaces":
        _legacy = os.path.join(
            os.path.dirname(os.path.dirname(_base)),
            "sessions", os.path.basename(_base), "artifacts", "text_output")
    stem = os.path.splitext(filename)[0]
    candidates = []
    if subdir:
        candidates += [os.path.join("document_output", "apps", subdir, filename),
                       os.path.join("document_output", "files", subdir, filename),
                       os.path.join("document_output", "uploads", subdir, filename),
                       os.path.join("document_output", "text_output", subdir, filename)]
        if _legacy:
            candidates.append(os.path.join(_legacy, subdir, filename))
    else:
        candidates += [os.path.join("document_output", "apps", filename),
                       os.path.join("document_output", "apps", stem, filename),
                       os.path.join("document_output", "files", filename),
                       os.path.join("document_output", "uploads", filename),
                       os.path.join("document_output", "text_output", filename)]
        if _legacy:
            candidates.append(os.path.join(_legacy, filename))
    path = next((p for p in candidates if os.path.isfile(p)), "")
    if not path:
        # 给模型一条可执行的线索：列出同层已有文件
        names = []
        for d in {os.path.dirname(p) for p in candidates}:
            try:
                for n in os.listdir(d):
                    if n.startswith("."):
                        continue
                    sub = os.path.join(d, n)
                    if os.path.isdir(sub):
                        try:
                            names.extend(n + "/" + x for x in os.listdir(sub) if not x.startswith("."))
                        except OSError:
                            pass
                    else:
                        names.append(n)
            except OSError:
                pass
        names = sorted(set(names))
        hint = "；当前已有文件：" + "、".join(names[:20]) if names else ""
        return f"文件不存在：{filename}{hint}"

    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except UnicodeDecodeError:
        return f"{filename} 不是 UTF-8 文本，无法读取"
    except OSError as e:
        return f"读取失败：{e}"

    if len(content) > _MAX_CHARS:
        return (content[:_MAX_CHARS]
                + f"\n\n... [文件过长，已截断；原长 {len(content)} 字符。"
                  "如需完整内容请分段处理或直接下载]")
    return content
