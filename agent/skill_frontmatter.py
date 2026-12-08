"""技能 frontmatter 的宽容解析：兼容不同作者、不同客户端的写法。

## 为什么需要它

「Agent Skills」目前没有唯一的强制 schema，社区里同时流通着几种形态：

- Anthropic 规范：`name` + `description`（推荐写法）；
- SkillHub 上的大量技能：`slug` + `displayName` + `summary` + `description`；
- 一些插件/模板：`title` + `desc`，或把信息塞在 `metadata:` / `metadata.name` 里；
- 还有 `description: |` 这种 YAML 块标量，以及带 BOM / CRLF 的文件。

平台作为集成方，不能只认一种。这里把「读 frontmatter」收口成一个函数：
先按 YAML 解析（PyYAML 能正确处理块标量、引号、嵌套），失败再退回逐行解析
（不引入硬依赖，YAML 缺失时也能读个大概）。

## 只做读取，不改写

返回的是**规范化后的字段**（name / description / version）+ 原始键值表
（`raw`，键名小写），安装流程据此决定要不要补写 frontmatter。
"""

import re

_FM_RE = re.compile(r"^\ufeff?---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)

# 同一个语义在不同技能里的写法。顺序即优先级。
_ALIASES = {
    # slug 优先于 displayName：它是唯一标识，displayName 可能是中文/别名
    "name": ("name", "slug", "id", "skill_name", "skill",
             "title", "displayname", "display_name"),
    "description": ("description", "desc", "summary", "description_zh",
                    "descriptionzh", "brief", "intro", "about"),
    "version": ("version", "ver", "latestversion", "latest_version"),
}

_LIST_KEYS = {"tags", "keywords", "allowed-tools", "allowed_tools", "permissions"}


def _clean(text: str) -> str:
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return s.lstrip("\ufeff")


def _scalar(value: str) -> str:
    """去掉 YAML 里常见的引号/注释，压缩多余空白（只用于单行值）。"""
    s = str(value or "").strip()
    if s[:1] in ("'", '"') and s[-1:] == s[:1] and len(s) >= 2:
        s = s[1:-1]
    if " #" in s:
        s = s.split(" #", 1)[0].rstrip()
    return s


def _line_parse(block: str) -> dict:
    """YAML 不可用时的兜底：逐行解析，支持 `key: |` / `key: >` 块标量。"""
    out = {}
    key = ""
    buf = []
    mode = ""      # "" | "|" | ">"

    def _flush():
        nonlocal buf, mode, key
        if key and mode:
            text = "\n".join(buf)
            out[key] = text if mode == "|" else " ".join(x.strip() for x in buf if x.strip())
        buf, mode, key = [], "", ""

    for raw_line in block.splitlines():
        line = raw_line.rstrip()
        if mode and (line.startswith("  ") or line.startswith("\t") or not line.strip()):
            buf.append(line.strip())
            continue
        if mode:
            _flush()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip().lower()
        v = v.strip()
        if v in ("|", ">", "|-", ">-", "|+", ">+"):
            mode = "|" if v.startswith("|") else ">"
            key = k
            continue
        if v.startswith("[") and v.endswith("]"):
            out[k] = [x.strip().strip("'\"") for x in v[1:-1].split(",") if x.strip()]
        else:
            out[k] = _scalar(v)
    if mode:
        _flush()
    return out


def _yaml_parse(block: str):
    try:
        import yaml
    except Exception:
        return None
    try:
        data = yaml.safe_load(block)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _flatten(data: dict) -> dict:
    """顶层键小写化；`metadata:` 里的同义键并入（不覆盖顶层）。"""
    out = {}
    for k, v in (data or {}).items():
        if isinstance(v, (dict, list)):
            if k.lower() == "metadata" and isinstance(v, dict):
                for mk, mv in v.items():
                    out.setdefault(str(mk).lower(), mv)
            continue
        out[str(k).lower()] = v
    return out


def _pick(raw: dict, field: str) -> str:
    for key in _ALIASES[field]:
        v = raw.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def parse(text: str) -> dict:
    """解析技能文本的 frontmatter。

    返回 {'has_frontmatter', 'name', 'description', 'version', 'raw'}。
    没有 frontmatter、或 frontmatter 里没有任何已知字段时返回空字典，
    由调用方决定「补写」还是「报错」。
    """
    src = _clean(text or "")
    m = _FM_RE.match(src)
    if not m:
        return {}

    block = m.group(1)
    data = _yaml_parse(block)
    if data is None:
        raw = _line_parse(block)
    else:
        raw = _flatten(data)

    # 块标量解析后可能仍带首尾空白；统一收一下
    if not isinstance(raw.get("description"), str):
        raw.pop("description", None)

    return {
        "has_frontmatter": True,
        "name": _pick(raw, "name"),
        "description": _pick(raw, "description"),
        "version": _pick(raw, "version"),
        "raw": raw,
    }


def frontmatter_span(text: str):
    """返回 frontmatter 的 (start, end) 下标；没有返回 None。"""
    src = _clean(text or "")
    m = _FM_RE.search(src)
    if not m:
        return None
    # 归一化可能改变了长度（CRLF → LF），调用方应使用归一化后的文本
    return m.start(), m.end()
