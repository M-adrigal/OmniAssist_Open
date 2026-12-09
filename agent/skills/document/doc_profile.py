"""docx 排版画像与对照校验（save_word 自检、compare_docx 共用）。

2026-12-08 的教训：模型保存文档后靠 `profile_docx` 反复解析、肉眼比对，
结果只核了正文 4 项就宣称「100% 达标」，标题层级整个漏掉。这里把「目标 vs
实际」的对比做成一个纯函数，保存后直接给出未通过项清单。
"""
from __future__ import annotations

import os

from docx import Document
from docx.oxml.ns import qn


def _cm(value):
    try:
        return round(float(value.cm), 2)
    except Exception:
        return None


def _pt(value):
    try:
        return round(float(value.pt), 1)
    except Exception:
        return None


def _font_of(obj):
    """obj 可以是 style 或 run/paragraph；返回 (西文字体, 中文字体)。"""
    try:
        f = obj.font
    except Exception:
        return None, None
    name = f.name
    east = None
    try:
        rpr = obj.element.rPr if hasattr(obj.element, "rPr") else None
        if rpr is not None and rpr.rFonts is not None:
            east = rpr.rFonts.get(qn("w:eastAsia"))
    except Exception:
        pass
    return name, east


def _para_format(obj):
    try:
        pf = obj.paragraph_format
    except Exception:
        return {}
    return {
        "line_spacing": (round(float(pf.line_spacing), 2)
                         if isinstance(pf.line_spacing, (int, float)) else None),
        "space_before_pt": _pt(pf.space_before) if pf.space_before else None,
        "space_after_pt": _pt(pf.space_after) if pf.space_after else None,
        "first_line_indent_cm": _cm(pf.first_line_indent) if pf.first_line_indent else None,
        "align": str(pf.alignment).split(".")[-1].lower() if pf.alignment is not None else None,
    }


def profile_docx(path: str) -> dict:
    """提取关键排版指标（页边距/纸张、正文、各级标题）。失败返回 {}。"""
    if not path or not os.path.isfile(path):
        return {}
    try:
        doc = Document(path)
    except Exception:
        return {}
    out = {"file": os.path.basename(path)}

    try:
        sec = doc.sections[0]
        out["page"] = {
            "width_cm": _cm(sec.page_width),
            "height_cm": _cm(sec.page_height),
            "orientation": "landscape" if (sec.page_width or 0) > (sec.page_height or 0) else "portrait",
            "margins_cm": {
                "top": _cm(sec.top_margin),
                "bottom": _cm(sec.bottom_margin),
                "left": _cm(sec.left_margin),
                "right": _cm(sec.right_margin),
            },
        }
    except Exception:
        out["page"] = {}

    # 正文：Normal 样式优先；样式没设时回退到第一个正文段落的直接格式。
    # save_word 是把字体/字号写在 run 上的，只看 Normal 样式会误报「未设置」。
    body = {}
    try:
        normal = doc.styles["Normal"]
        name, east = _font_of(normal)
        body.update({
            "font": name or east,
            "font_east": east,
            "size_pt": _pt(normal.font.size) if normal.font.size else None,
        })
        body.update({k: v for k, v in _para_format(normal).items() if v is not None})
    except Exception:
        pass

    for p in doc.paragraphs:
        try:
            style_name = (p.style.name or "").lower()
        except Exception:
            style_name = ""
        if style_name.startswith("heading") or style_name.startswith("标题"):
            continue
        if not (p.text or "").strip():
            continue
        pf = _para_format(p)
        if body.get("line_spacing") is None and pf.get("line_spacing") is not None:
            body["line_spacing"] = pf["line_spacing"]
        if body.get("first_line_indent_cm") is None and pf.get("first_line_indent_cm") is not None:
            body["first_line_indent_cm"] = pf["first_line_indent_cm"]
        if p.runs:
            run = p.runs[0]
            rname, reast = _font_of(run)
            if run.font.size:
                body["size_pt"] = _pt(run.font.size)
            if rname or reast:
                body["font"] = rname or reast
        break
    out["body"] = body

    # 标题：按 Heading 1..4 样式取
    headings = {}
    for lvl in range(1, 5):
        try:
            st = doc.styles[f"Heading {lvl}"]
        except Exception:
            continue
        if st is None:
            continue
        name, east = _font_of(st)
        item = {
            "font": name or east,
            "size_pt": _pt(st.font.size) if st.font.size else None,
            "bold": bool(st.font.bold) if st.font.bold is not None else None,
        }
        item.update({k: v for k, v in _para_format(st).items() if v is not None})
        # 实际渲染以 run 级格式为准：save_word 把字号/加粗写在 run 上，
        # 只读样式会误报成模板默认值（14pt），把「已经对了」判成未通过。
        for p in doc.paragraphs:
            try:
                sn = (p.style.name or "").lower()
            except Exception:
                continue
            if sn != f"heading {lvl}" or not p.runs:
                continue
            run = p.runs[0]
            if run.font.size:
                item["size_pt"] = _pt(run.font.size)
            if run.font.name:
                item["font"] = run.font.name
            if run.bold is not None:
                item["bold"] = bool(run.bold)
            pf_run = _para_format(p)
            for k, v in pf_run.items():
                if v is not None and item.get(k) is None:
                    item[k] = v
            break
        headings[str(lvl)] = item
    out["headings"] = headings
    out["paragraph_count"] = len(doc.paragraphs)
    return out


def _fmt(v):
    if v is None:
        return "未设置"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def compare_profiles(target: dict, actual: dict) -> list:
    """返回差异项列表；只比较目标里明确设置过的指标。"""
    diffs = []

    def add(item, t, a, unit=""):
        if t is None:
            return
        ok = (t == a)
        diffs.append({"item": item,
                      "target": f"{_fmt(t)}{unit}",
                      "actual": f"{_fmt(a)}{unit}",
                      "ok": ok})

    tp = target.get("page") or {}
    ap = actual.get("page") or {}
    add("纸张方向", tp.get("orientation"), ap.get("orientation"))
    add("页宽", tp.get("width_cm"), ap.get("width_cm"), "cm")
    for k, label in (("top", "上边距"), ("bottom", "下边距"),
                     ("left", "左边距"), ("right", "右边距")):
        add(label, (tp.get("margins_cm") or {}).get(k),
            (ap.get("margins_cm") or {}).get(k), "cm")

    tb = target.get("body") or {}
    ab = actual.get("body") or {}
    add("正文字体", tb.get("font") or tb.get("font_east"),
        ab.get("font") or ab.get("font_east"))
    add("正文字号", tb.get("size_pt"), ab.get("size_pt"), "pt")
    add("正文行距", tb.get("line_spacing"), ab.get("line_spacing"))
    add("正文首行缩进", tb.get("first_line_indent_cm"), ab.get("first_line_indent_cm"), "cm")

    th = target.get("headings") or {}
    ah = actual.get("headings") or {}
    for lvl in sorted(th.keys(), key=lambda x: int(x)):
        t = th.get(lvl) or {}
        a = ah.get(lvl) or {}
        add(f"标题{lvl}字号", t.get("size_pt"), a.get("size_pt"), "pt")
        add(f"标题{lvl}加粗", t.get("bold"), a.get("bold"))
    return diffs


def format_report(diffs: list) -> str:
    """把差异列表渲染成 [自检] 文本。"""
    if not diffs:
        return ""
    total = len(diffs)
    passed = sum(1 for d in diffs if d["ok"])
    if passed == total:
        return f"[自检] {total}/{total} 项通过（与目标版式一致）"
    bad = [d for d in diffs if not d["ok"]]
    head = f"[自检] {passed}/{total} 项通过；未通过 {len(bad)} 项："
    lines = [head]
    for d in bad[:8]:
        lines.append(f"- {d['item']}：实际 {d['actual']}（目标 {d['target']}）")
    lines.append("未通过项先按差异修正再重新保存，不要在未通过时声称已完成。")
    return "\n".join(lines)


def verify_docx(target_path: str, actual_path: str) -> str:
    """对照两份 docx，返回自检文本；无法比对时返回空串。"""
    target = profile_docx(target_path)
    actual = profile_docx(actual_path)
    if not target or not actual:
        return ""
    return format_report(compare_profiles(target, actual))
