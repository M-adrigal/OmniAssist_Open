"""头像定义（open-bot-avatar 的 JSON 形状）的校验与生成提示词。

形状定义只有五个字段：`version / id / name / body.path / eyes`。
真正的几何合法性由引擎自己判定（前端 `OpenBotAvatar.validateAvatar`，含
眼睛是否落在实心区域、孔洞朝向、填充面积），**这里不复刻那套判定** ——
复刻一份必然漂移。这里只做三件事：

1. 结构：字段齐不齐、有没有多余字段、path 只用允许的绘图指令；
2. 规模：字符数、子路径数、段数上限（防止模型吐一坨把渲染器拖死）；
3. 越界：所有**落在路径上的点**必须落在 6..94（引擎硬规则，越界会被拒渲染）。

第 3 条只查端点、不查控制点：控制点跑出画布外仍然能画出合规曲线，
拿它当错误会误杀。所以这套校验会放过一部分几何问题，由前端引擎兜住。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Tuple

from agent.logger import get_logger

logger = get_logger(__name__)

_PROMPT_PATH = os.path.join(os.path.dirname(__file__), "prompts", "avatar_design.md")

# 引擎硬规则：几何落在 6..94，取整到 0.05 容差，避免 5.999 这种浮点误差被误判
BODY_MIN = 6.0
BODY_MAX = 94.0
_BOUND_TOL = 0.05

MAX_PATH_CHARS = 6000
MAX_SUBPATHS = 16
MAX_SEGMENTS = 400

_ALLOWED_KEYS = {"version", "id", "name", "body", "eyes"}
_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# 一条路径里的全部合法 token：绘图指令或数字（含负号与小数）
_TOKEN_RE = re.compile(r"[A-Za-z]|-?(?:\d+\.?\d*|\.\d+)")
_COMMANDS = set("MLHVCSQTAZ")
_PARAMS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}

_prompt_cache = None

# 本地渲染限制，追加在官方提示词之后（原文不动，升级时只比对 vendor 那份）。
# 官方提示词假设「孔洞用来做把手」，但这个引擎是单色平涂、无描边：
# 模型会把「白肚皮 / 屏幕 / 窗」这类内部区域也画成孔洞 → 眼睛落在挖空的洞里，
# 引擎直接拒渲染（实测：「一只胖企鹅」就这么被拒，前端回退成默认气泡）。
# 同时这个引擎会把所有顺时针子路径合并成一个实心体，所以「抱着键盘」必然糊成一坨。
_LOCAL_RULES = """

## Renderer limits in this deployment (read before designing)

This deployment paints the definition with one flat fill: no second colour, no stroke, no shading.
Every clockwise subpath merges into one solid shape; every counter-clockwise subpath is a
**see-through hole** that shows the page background behind the avatar.

- Never use a hole for an interior marking (belly, face patch, screen, window, label). It is a
  cut-out, not a colour, and it punches a hole through the object.
- The eyes must sit on solid fill: no subpath may pass through or surround the eye area.
- Draw one object only. A second object that is held, worn or carried merges into the body and the
  silhouette reads as one lump — drop it instead.
- Write `name` in the language of the description.
"""


def design_prompt() -> str:
    """官方「头像几何设计师」提示词 + 本地渲染限制（见 _LOCAL_RULES）。"""
    global _prompt_cache
    if _prompt_cache is None:
        with open(_PROMPT_PATH, "r", encoding="utf-8") as f:
            _prompt_cache = f.read().rstrip() + "\n" + _LOCAL_RULES
    return _prompt_cache


def sanitize_color(value: Any) -> str:
    """颜色只接受十六进制；空串表示「跟主题强调色走」。"""
    if not isinstance(value, str):
        return ""
    v = value.strip()
    if not v:
        return ""
    return v.lower() if _HEX_RE.match(v) else ""


def _fmt(n: float) -> str:
    return f"{n:.2f}".rstrip("0").rstrip(".")


def _on_path_points(path: str) -> Tuple[List[Tuple[float, float]], List[str]]:
    """取出所有落在路径上的点（不含控制点）以及解析错误。

    只认端点，是因为控制点越界不一定让曲线越界 —— 拿它当错误会误杀。
    """
    tokens = _TOKEN_RE.findall(path)
    if len(_TOKEN_RE.sub("", path).strip()):
        return [], ["path contains characters other than drawing commands and numbers"]

    points: List[Tuple[float, float]] = []
    errors: List[str] = []
    cur = [0.0, 0.0]
    start = [0.0, 0.0]
    cmd = None
    i = 0

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            c = tok.upper()
            if c not in _COMMANDS:
                errors.append(f"unsupported drawing command '{tok}'")
                return points, errors
            cmd = c
            i += 1
            if c == "Z":
                cur = list(start)
                continue
            # 一个指令后面必须跟着足够的数字；不足由下面的长度检查兜住
            if i + _PARAMS[c] > len(tokens):
                errors.append(f"command '{c}' has too few numbers")
                return points, errors
        elif cmd is None:
            errors.append("path must start with a drawing command")
            return points, errors

        n = _PARAMS[cmd]
        args = []
        for t in tokens[i:i + n]:
            if t.isalpha():
                errors.append(f"command '{cmd}' has too few numbers")
                return points, errors
            args.append(float(t))
        i += n

        if cmd == "H":
            cur[0] = args[0]
        elif cmd == "V":
            cur[1] = args[0]
        elif n >= 2:
            cur = [args[-2], args[-1]]
        points.append((cur[0], cur[1]))

        if cmd == "M":
            # M 之后的坐标对按 L 处理（SVG 语义），否则后续点会被当成新的 M，
            # 子路径计数与段数都会算错
            start = list(cur)
            cmd = "L"

    return points, errors


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_definition(obj: Any) -> List[str]:
    """校验一份形状定义，返回错误列表（空列表 = 通过）。

    错误信息用英文：它们会被原样回喂给模型做自我修正，中英混排会让模型
    更容易跑偏。界面上的中文提示在路由层拼。
    """
    if not isinstance(obj, dict):
        return ["definition must be a JSON object"]

    errors: List[str] = []
    extra = set(obj) - _ALLOWED_KEYS
    if extra:
        errors.append(f"unexpected keys: {', '.join(sorted(extra))}")
    missing = _ALLOWED_KEYS - set(obj)
    if missing:
        errors.append(f"missing keys: {', '.join(sorted(missing))}")
    if errors:
        return errors

    if obj.get("version") != 1:
        errors.append("version must be 1")

    aid = obj.get("id")
    if not isinstance(aid, str) or not (1 <= len(aid) <= 40) or not _ID_RE.match(aid):
        errors.append("id must be a 1-40 char lowercase slug (a-z, 0-9, inner '-')")

    name = obj.get("name")
    if not isinstance(name, str) or not (1 <= len(name) <= 40):
        errors.append("name must be a 1-40 char string")

    body = obj.get("body")
    path = body.get("path") if isinstance(body, dict) else None
    if not isinstance(path, str) or not path.strip():
        errors.append("body.path must be a non-empty string")
        path = ""

    if path:
        if len(path) > MAX_PATH_CHARS:
            errors.append(f"body.path longer than {MAX_PATH_CHARS} chars")
        subpaths = len(re.findall(r"[Mm]", path))
        if subpaths > MAX_SUBPATHS:
            errors.append(f"body.path has more than {MAX_SUBPATHS} subpaths")
        if not path.rstrip().upper().endswith("Z"):
            errors.append("body.path must end with Z")

        points, perr = _on_path_points(path)
        errors.extend(perr)
        if not perr:
            if len(points) > MAX_SEGMENTS:
                errors.append(f"body.path has more than {MAX_SEGMENTS} segments")
            bad = [
                (x, y) for x, y in points
                if x < BODY_MIN - _BOUND_TOL or x > BODY_MAX + _BOUND_TOL
                or y < BODY_MIN - _BOUND_TOL or y > BODY_MAX + _BOUND_TOL
            ]
            if bad:
                x, y = bad[0]
                errors.append(
                    f"body.path leaves the 6..94 safe area at ({_fmt(x)}, {_fmt(y)})"
                )

    eyes = obj.get("eyes")
    if not isinstance(eyes, dict):
        errors.append("eyes must be an object with x, y, spacing, scale")
    else:
        ex, ey = eyes.get("x"), eyes.get("y")
        spacing, scale = eyes.get("spacing"), eyes.get("scale")
        if not _num(ex) or not (0 <= ex <= 100):
            errors.append("eyes.x must be a number in 0..100")
        if not _num(ey) or not (0 <= ey <= 100):
            errors.append("eyes.y must be a number in 0..100")
        if not _num(spacing) or not (7 <= spacing <= 45):
            errors.append("eyes.spacing must be a number in 7..45")
        if not _num(scale) or not (0.6 <= scale <= 1.8):
            errors.append("eyes.scale must be a number in 0.6..1.8")
        if _num(spacing) and _num(scale) and spacing < 7 * scale:
            errors.append("eyes.spacing must be at least 7 * eyes.scale")

    return errors


def extract_json(raw: str) -> Tuple[Dict[str, Any] | None, str]:
    """从模型回复里取出那一个 JSON 对象。

    模型常带 ``` 围栏或一句「Here is the avatar:」。这里截取第一个 `{` 到
    最后一个 `}` 再解析 —— 比正则去围栏稳，也不用管它加了多少前缀。
    """
    if not raw or not raw.strip():
        return None, "empty response"
    text = raw.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None, "no JSON object found in the response"
    chunk = text[start:end + 1]
    try:
        obj = json.loads(chunk)
    except json.JSONDecodeError as e:
        return None, f"invalid JSON: {e}"
    if not isinstance(obj, dict):
        return None, "the JSON is not an object"
    return obj, ""
