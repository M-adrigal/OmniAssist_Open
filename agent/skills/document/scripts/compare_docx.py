"""
对照两份 .docx 的排版差异，返回逐项「目标 / 实际 / 是否通过」清单。

Args:
    reference: 参考文档路径（相对工作区，如 uploads/原件.docx）
    actual: 自己生成的文档路径（相对工作区，如 word_output/产出.docx）

Returns:
    str: 差异清单；全部一致时返回「全部通过」
"""
# DEPENDENCIES: python-docx
import os


def execute(reference: str, actual: str) -> str:
    from agent.skills.document.doc_profile import profile_docx, compare_profiles, format_report

    def _resolve(p):
        p = str(p or "").strip()
        if not p:
            return ""
        return p if os.path.isabs(p) else os.path.join(os.getcwd(), p)

    ref, act = _resolve(reference), _resolve(actual)
    if not os.path.isfile(ref):
        return f"找不到参考文档：{reference}"
    if not os.path.isfile(act):
        return f"找不到待对照文档：{actual}（先用 list_workspace_files 确认路径）"

    t, a = profile_docx(ref), profile_docx(act)
    if not t or not a:
        return "文档解析失败（可能是加密或不含正文）"
    diffs = compare_profiles(t, a)
    if not diffs:
        return "参考文档里没有可对照的排版指标（未设置样式）"
    report = format_report(diffs)
    bad = [d for d in diffs if not d["ok"]]
    if not bad:
        return f"全部通过：{len(diffs)} 项指标与参考文档一致"
    return report
