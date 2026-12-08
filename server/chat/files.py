"""产出文件快照/对比与图片多模态块。

文件路径仍以项目根为基准：document_output/{public_id}/sessions/{sid}/artifacts。
"""
import base64
import os

from agent.logger import get_logger

logger = get_logger("chat")


def _snapshot_output_files(user_id, session_id=None):
    """收集产出文件相对路径集合。

    给了 session_id 就只看该会话的 artifacts 抽屉；没有则看整个用户目录
    （兼容老调用）。这样并行的两个会话不会把对方新写的文件当成自己的。
    """
    root = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "document_output", str(user_id),
    )
    from agent.session_files import scoped_snapshot
    return scoped_snapshot(root, session_id)


def _snapshot_output_state(user_id, session_id=None):
    """产出文件状态：{相对路径: (mtime_ns, size)}，用于识别「覆盖写」。"""
    root = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "document_output", str(user_id),
    )
    from agent.session_files import scoped_state
    return scoped_state(root, session_id)


def _build_existing_output_files_prompt(user_id, session_id=None):
    """把本会话已有的产出文件清单注入提示词。

    模型看不见磁盘，只能看见“文件已生成：xxx”的历史回复；让它改一个文件时，
    它既不知道原文件叫什么，也不知道可以读回来 —— 于是会起一个 -v2 的新名字。
    这里先把它有什么、叫什么摆在眼前，再让 read_text 去拿原文。
    """
    try:
        files = sorted(_snapshot_output_files(user_id, session_id))
    except Exception:
        return ""
    files = [f for f in files
             if "/vendor/" not in f.replace(os.sep, "/")
             and not f.replace(os.sep, "/").endswith("/deps.json")]
    if not files:
        return ""
    shown = []
    ws_prefix = f"workspaces/{session_id}/" if session_id else ""
    legacy_prefix = f"sessions/{session_id}/artifacts/" if session_id else ""
    for rel in files[:30]:
        rel = rel.replace(os.sep, "/")
        if ws_prefix and rel.startswith(ws_prefix):
            rel = rel[len(ws_prefix):]
        elif legacy_prefix and rel.startswith(legacy_prefix):
            rel = rel[len(legacy_prefix):]
        elif rel.startswith("text_output/"):
            rel = rel[len("text_output/"):]
        shown.append(rel)
    if not shown:
        return ""
    lines = "\n".join(f"- {n}" for n in shown)
    more = f"\n（另有 {len(files) - 30} 个文件未列出）" if len(files) > 30 else ""
    return (
        "\n\n本会话已有产出文件（修改时先 read_text 读原文，再用同一个文件名覆盖；"
        "带 / 的是子目录，保存时 subdir 与 filename 分开传）：\n"
        + lines + more
    )


def _collect_new_output_files(user_id, baseline, session_id=None, baseline_state=None):
    """对比基线，返回本轮新增**或被改写**的文件（path 相对项目根，供前端预览/下载）。

    baseline_state 给了就按 mtime/size 判改写：用户「改一下」已有文件时路径不变，
    只看集合会当成没产出，卡片消失、文件看起来“没了”。没有 state 时退回旧的
    “只看新增路径”口径，兼容老调用。
    """
    root = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "document_output", str(user_id),
    )
    from agent.session_files import scoped_snapshot, scoped_state
    if not os.path.isdir(root):
        return []
    if baseline_state is None:
        current = scoped_snapshot(root, session_id)
        changed = sorted(current - baseline)
    else:
        state = scoped_state(root, session_id)
        changed = sorted(
            rel for rel, meta in state.items()
            if rel not in baseline_state or baseline_state[rel] != meta
        )
    files = []
    for rel in changed:
        # vendor/ 是应用的第三方依赖（chart.js/three 等），deps.json 是清单；
        # 它们不是用户产出，不能出现在对话卡片里刷屏。
        normalized = rel.replace(os.sep, "/")
        if "/vendor/" in f"/{normalized}" or normalized.endswith("/deps.json"):
            continue
        # rel 相对用户根目录（workspaces/{sid}/... 或 sessions/{sid}/artifacts/...）
        full = os.path.join(root, rel)
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        prefix = os.path.join("document_output", str(user_id))
        files.append({
            "name": os.path.basename(rel),
            "path": os.path.join(prefix, rel),
            "size": size,
            "ext": os.path.splitext(rel)[1].lower().lstrip("."),
        })
    return files


_OUTPUT_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"}


def _split_output_images(files: list) -> tuple:
    """把本轮产出拆成（普通文件, 图片）。

    图片不放进「产出文件」卡片，而是走 assistant.images，在气泡里直接显示；
    否则同一张截图会同时出现文件卡片和图片两遍。
    """
    normal, images = [], []
    for f in files or []:
        ext = str((f or {}).get("ext") or "").lower().lstrip(".")
        (images if ext in _OUTPUT_IMAGE_EXTS else normal).append(f)
    return normal, images


def _build_image_blocks(images: list) -> list:
    """把图片元信息转成 OpenAI 兼容的 image_url 内容块（base64 data URL）。

    只在发请求前读取磁盘并编码：图片字节**不写入会话历史**，避免 base64 入库
    把 sessions.messages 撑爆；每次请求按磁盘现状实时重建。

    读取失败或文件已被清理的图片静默跳过，不中断整轮对话。
    """
    blocks = []
    for im in images or []:
        path = im.get("path") or ""
        try:
            with open(path, "rb") as _f:
                b64 = base64.b64encode(_f.read()).decode("ascii")
        except Exception as e:
            logger.warning(f"[IMAGE] 读取图片失败，已跳过: {im.get('filename')} ({e})")
            continue
        blocks.append({
            "type": "image_url",
            "image_url": {"url": f"data:{im.get('mime') or 'image/png'};base64,{b64}"},
        })
    return blocks
