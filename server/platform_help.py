"""平台操作手册检索。

手册不放进系统提示词。模型只在用户问「怎么用平台」时调用 platform_help，
这里按关键词返回最相关的 1-3 个小节。
"""
import os
import re
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANUAL_PATH = os.path.join(_ROOT, "docs", "USER_MANUAL.md")
_LOCK = threading.Lock()
_CACHE = {"mtime": None, "sections": []}
_MAX_CHARS = 7000


def _parse(text: str) -> list:
    sections = []
    title = "使用说明"
    body = []
    for line in text.splitlines():
        if line.startswith("## "):
            if body:
                sections.append({"title": title, "text": "\n".join(body).strip()})
            title = line[3:].strip()
            body = []
        elif line.startswith("# "):
            continue
        else:
            body.append(line)
    if body:
        sections.append({"title": title, "text": "\n".join(body).strip()})
    return [s for s in sections if s["text"]]


def sections() -> list:
    try:
        mtime = os.path.getmtime(MANUAL_PATH)
    except OSError:
        return []
    with _LOCK:
        if _CACHE["mtime"] != mtime:
            with open(MANUAL_PATH, encoding="utf-8") as f:
                _CACHE["sections"] = _parse(f.read())
            _CACHE["mtime"] = mtime
        return list(_CACHE["sections"])


def _terms(query: str) -> list:
    q = (query or "").lower()
    latin = re.findall(r"[a-z0-9_+-]{2,}", q)
    han = re.findall(r"[\u4e00-\u9fff]{2,}", q)
    grams = []
    for h in han:
        if len(h) <= 4:
            grams.append(h)
        else:
            grams.extend(h[i:i + 2] for i in range(len(h) - 1))
    seen = []
    for t in latin + grams:
        if t not in seen:
            seen.append(t)
    return seen[:24]


def search_platform_manual(question: str) -> str:
    """按问题查找操作手册片段；返回适合直接给模型阅读的文本。"""
    q = (question or "").strip()
    if not q:
        return "请提供具体问题，例如：浏览器怎么打开、终端怎么用、文件在哪里。"
    items = sections()
    if not items:
        return "操作手册暂不可用：docs/USER_MANUAL.md 不存在或为空。"
    terms = _terms(q)
    scored = []
    for s in items:
        hay = (s["title"] + "\n" + s["text"]).lower()
        score = 0
        for t in terms:
            if t in s["title"].lower():
                score += 4
            score += min(hay.count(t), 4)
        if score:
            scored.append((score, s))
    scored.sort(key=lambda x: -x[0])
    picked = [s for _, s in scored[:3]]
    if not picked:
        toc = "；".join(s["title"] for s in items)
        return f"操作手册没有直接匹配「{q}」的内容。可查的小节：{toc}。"
    out = [f"操作手册匹配「{q}」："]
    for s in picked:
        out.append(f"\n## {s['title']}\n{s['text']}")
    text = "\n".join(out)
    return text[:_MAX_CHARS]
