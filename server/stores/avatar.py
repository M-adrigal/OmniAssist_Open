"""用户头像（形象）存储。

为什么单独一张表，而不塞进 `model_configs`：那张表的语义是「模型与凭据 +
影响模型行为的偏好」，`resolve_model_config` 里还有一套「平台默认 → 个人覆盖」
的合并逻辑。形象跟模型没有关系，塞进去会跟着一起被合并、被整体迁移，
以后想给它做「按会话覆盖」也改不动。项目里 `user_memory` 也是同样的取舍。

**一律用 db_id（`users.id`）**，不是对外 `public_id` —— 外键指向 users(id)。
传 public_id 不会报错，只会永远查不到 / 存不进去。
"""

import json
from datetime import datetime

from agent.logger import get_logger
from server.avatar_spec import sanitize_color, validate_definition

logger = get_logger(__name__)

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS user_avatar (
    user_id    INTEGER PRIMARY KEY,
    definition TEXT NOT NULL DEFAULT '',
    color      TEXT NOT NULL DEFAULT '',
    eye_color  TEXT NOT NULL DEFAULT '',
    mood       TEXT NOT NULL DEFAULT '',
    material   TEXT NOT NULL DEFAULT 'fluffy',
    scale      REAL NOT NULL DEFAULT 1.0,
    bg_shape   TEXT NOT NULL DEFAULT '',
    bg_color   TEXT NOT NULL DEFAULT '',
    updated_at TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
)
"""

# 存量库升级：老表里没有这两列。空串都是有意义的默认值（引擎默认色 / 表情随姿态），
# 所以补列不用回填。
_ADDED_COLUMNS = (
    ("eye_color", "TEXT NOT NULL DEFAULT ''"),
    ("mood", "TEXT NOT NULL DEFAULT ''"),
    # 第二批（材质 / 大小 / 背景）默认值必须等于「升级前的行为」：
    # 老用户没选过这三项，升级后看到的仍要是原来的毛绒形象、原始大小、无背景。
    ("material", "TEXT NOT NULL DEFAULT 'fluffy'"),
    ("scale", "REAL NOT NULL DEFAULT 1.0"),
    ("bg_shape", "TEXT NOT NULL DEFAULT ''"),
    ("bg_color", "TEXT NOT NULL DEFAULT ''"),
)

# 引擎只有这两种表情。空串不是第三种，是「不固定，随姿态走」。
_VALID_MOODS = ("neutral", "happy")
# 引擎原生只认 fluffy；flat / glass 都走引擎的默认平面绘制，玻璃是本平台的
# CSS 叠层。三个值以外的（前端版本不一致、手改请求）一律退回毛绒。
_VALID_MATERIALS = ("flat", "glass", "fluffy")
_VALID_BG_SHAPES = ("", "circle", "rounded")
_SCALE_MIN, _SCALE_MAX = 0.6, 1.5


def sanitize_mood(value) -> str:
    """只放行引擎认识的两个值，其余一律当「随姿态」。

    静默吞掉而不是报 400：表情是可选项，前端传了个新版本才有的值（或拼错）
    时，退化成默认行为比让整个保存失败合理。
    """
    v = (value or "").strip().lower()
    return v if v in _VALID_MOODS else ""


def sanitize_material(value) -> str:
    """材质白名单。非法值退回 fluffy，而不是退回 flat —— 退回平面会让用户
    升级后「毛绒忽然没了」，比多一层毛发更像是坏了。"""
    v = (value or "").strip().lower()
    return v if v in _VALID_MATERIALS else "fluffy"


def sanitize_scale(value) -> float:
    """大小倍率。前端是整数百分比，这里统一收成 0.6~1.5 的浮点数。

    不合法的（None / 字符串 / 越界）退回 1.0：这是装饰性设置，不该因为一个
    脏值让整个保存 400。越界要夹而不是拒绝 —— 滑块两端本来就是边界值。
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 1.0
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
        return 1.0
    return max(_SCALE_MIN, min(_SCALE_MAX, v))


def sanitize_bg_shape(value) -> str:
    """背景形状。空串 = 无背景（纯透明），不是第三种形状。"""
    v = (value or "").strip().lower()
    return v if v in _VALID_BG_SHAPES else ""


def _conn():
    """取本线程共享连接。只取不关 —— 关掉会让这条线程上后续所有库操作失败。"""
    from server.database import _get_connection
    return _get_connection()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_table(conn=None) -> None:
    """建表 + 补列。幂等，启动时调用。

    补列必须有：`CREATE TABLE IF NOT EXISTS` 对已存在的表什么都不做，
    只改 DDL 不会让老库多出新列 —— 那样 `SELECT eye_color` 会直接报
    no such column，整个形象接口 500。
    """
    conn = conn or _conn()
    conn.execute(_TABLE_DDL)
    have = {r[1] for r in conn.execute("PRAGMA table_info(user_avatar)")}
    for name, decl in _ADDED_COLUMNS:
        if name not in have:
            conn.execute(f"ALTER TABLE user_avatar ADD COLUMN {name} {decl}")
            logger.info(f"user_avatar 补列：{name}")
    conn.commit()


def get_avatar(user_id: int) -> dict:
    """读取某个用户的形象。没设过时 definition 为 None（前端用默认形象）。"""
    row = _conn().execute(
        "SELECT definition, color, eye_color, mood, material, scale, bg_shape, bg_color, "
        "updated_at FROM user_avatar WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        return {"definition": None, "color": "", "eye_color": "", "mood": "",
                "material": "fluffy", "scale": 1.0, "bg_shape": "", "bg_color": "",
                "updated_at": ""}

    definition = None
    raw = row[0] or ""
    if raw:
        try:
            definition = json.loads(raw)
        except (ValueError, TypeError):
            # 存坏了当没设过：界面回退默认形象，比抛错让人打不开面板好
            logger.warning(f"形象定义解析失败（用户 {user_id}），按未设置处理")
            definition = None
    return {
        "definition": definition,
        "color": row[1] or "",
        "eye_color": row[2] or "",
        "mood": row[3] or "",
        "material": sanitize_material(row[4]),
        "scale": sanitize_scale(row[5]),
        "bg_shape": sanitize_bg_shape(row[6]),
        "bg_color": sanitize_color(row[7] or ""),
        "updated_at": row[8] or "",
    }


def save_avatar(user_id: int, definition: dict, color: str = "",
                eye_color: str = "", mood: str = "", material: str = "fluffy",
                scale: float = 1.0, bg_shape: str = "", bg_color: str = "") -> dict:
    """保存形象。definition 先校验，不合法直接抛 ValueError（由路由转 400）。

    外观四项与形状一样是「形象的一部分」，一次写完整行 —— 分开存会出现
    「形状保存了、材质没保存」这种半截状态，而且前端无从察觉。
    """
    errors = validate_definition(definition)
    if errors:
        raise ValueError("; ".join(errors))

    payload = json.dumps(definition, ensure_ascii=False, separators=(",", ":"))
    color = sanitize_color(color)
    eye_color = sanitize_color(eye_color)
    mood = sanitize_mood(mood)
    material = sanitize_material(material)
    scale = sanitize_scale(scale)
    bg_shape = sanitize_bg_shape(bg_shape)
    bg_color = sanitize_color(bg_color)
    now = _now()
    conn = _conn()

    exists = conn.execute(
        "SELECT user_id FROM user_avatar WHERE user_id = ?", (user_id,)
    ).fetchone()
    if exists:
        conn.execute(
            "UPDATE user_avatar SET definition = ?, color = ?, eye_color = ?, mood = ?, "
            "material = ?, scale = ?, bg_shape = ?, bg_color = ?, updated_at = ? "
            "WHERE user_id = ?",
            (payload, color, eye_color, mood, material, scale, bg_shape, bg_color,
             now, user_id),
        )
    else:
        conn.execute(
            "INSERT INTO user_avatar (user_id, definition, color, eye_color, mood, "
            "material, scale, bg_shape, bg_color, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, payload, color, eye_color, mood, material, scale, bg_shape,
             bg_color, now),
        )
    conn.commit()
    return {
        "definition": definition,
        "color": color,
        "eye_color": eye_color,
        "mood": mood,
        "material": material,
        "scale": scale,
        "bg_shape": bg_shape,
        "bg_color": bg_color,
        "updated_at": now,
    }


def clear_avatar(user_id: int) -> None:
    """恢复默认形象。"""
    conn = _conn()
    conn.execute("DELETE FROM user_avatar WHERE user_id = ?", (user_id,))
    conn.commit()
