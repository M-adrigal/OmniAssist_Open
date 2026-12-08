"""形象（欢迎页头像 / 执行态悬浮头像）的读写与「描述生成」。

生成走的是**用户当前模型**，不是某个写死的服务商：没有可用模型时直接告诉他
去配置，而不是让按钮转半天再报一句看不懂的错。
"""

import concurrent.futures
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from agent.logger import get_logger
from server.stores import avatar as avatar_store
from server.avatar_spec import design_prompt, extract_json, validate_definition
from server.routes.auth import require_login

logger = get_logger(__name__)

router = APIRouter(prefix="/api/avatar", tags=["avatar"])

# 生成最多试两次：第一次吐的形状不合规，把错误回喂给它改一次。
# 再不行就是模型能力问题，继续试只会烧 token。
_MAX_ATTEMPTS = 2
_MAX_PROMPT_CHARS = 200
# 整体预算：底层 OpenAI 客户端的超时是 180s/次，两次就是 6 分钟 —— 面板上
# 一直转「生成中…」，用户只会以为坏了。这里给整段生成一个硬上限。
_GENERATE_TIMEOUT_S = 100
# 不能每次请求新建池再 with：with 退出会等线程跑完，超时就白设了
_AVATAR_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="avatar-gen"
)


class AvatarBody(BaseModel):
    definition: dict
    color: Optional[str] = ""
    # 空串 = 用引擎默认的深色眼睛（#151515）。只接受十六进制，其它值在
    # avatar_store.save_avatar 里被 sanitize_color 吞成空串，不会写进库。
    eye_color: Optional[str] = ""
    # 固定表情：'' = 随姿态（待命/完成笑眼，其余圆眼），否则 neutral / happy。
    # 不合法的值由 sanitize_mood 吞成空串，不报错。
    mood: Optional[str] = ""
    # 外观：材质（flat / glass / fluffy）、大小倍率、背景形状（'' = 无）、背景色。
    # 四项都由 store 的 sanitize_* 兜底，前端传脏值不会让整个保存失败。
    material: Optional[str] = "fluffy"
    scale: Optional[float] = 1.0
    bg_shape: Optional[str] = ""
    bg_color: Optional[str] = ""


class AvatarResponse(BaseModel):
    definition: Optional[dict] = None
    color: str = ""
    eye_color: str = ""
    mood: str = ""
    material: str = "fluffy"
    scale: float = 1.0
    bg_shape: str = ""
    bg_color: str = ""
    updated_at: str = ""


class AvatarGenerateBody(BaseModel):
    prompt: str = Field(default="", max_length=_MAX_PROMPT_CHARS)
    # 上一次被引擎拒掉的原因（前端 validateAvatar 给的）。服务端只查结构与越界，
    # 看不出「眼睛压在挖空的孔洞里」这类几何问题 —— 由前端把错误回喂，再改一次。
    fix: List[str] = Field(default_factory=list)


class AvatarGenerateResponse(BaseModel):
    definition: dict
    name: str = ""
    attempts: int = 1
    errors: List[str] = []


@router.get("", response_model=AvatarResponse)
def read_avatar(request: Request):
    """当前用户的形象。没设过时 definition 为 null，前端用默认形象。"""
    user = require_login(request)
    return AvatarResponse(**avatar_store.get_avatar(user["db_id"]))


@router.put("", response_model=AvatarResponse)
def write_avatar(body: AvatarBody, request: Request):
    user = require_login(request)
    try:
        saved = avatar_store.save_avatar(
            user["db_id"], body.definition, body.color or "", body.eye_color or "",
            body.mood or "", body.material or "fluffy", body.scale if body.scale is not None else 1.0,
            body.bg_shape or "", body.bg_color or "",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"形状不合规：{e}")
    return AvatarResponse(**saved)


@router.delete("", response_model=AvatarResponse)
def reset_avatar(request: Request):
    user = require_login(request)
    avatar_store.clear_avatar(user["db_id"])
    return AvatarResponse(definition=None, color="", eye_color="", mood="", updated_at="")


@router.post("/generate", response_model=AvatarGenerateResponse)
def generate_avatar(body: AvatarGenerateBody, request: Request):
    """按一句描述生成形状（只生成，不落库 —— 用户看中了再点应用）。"""
    user = require_login(request)
    prompt = (body.prompt or "").strip()
    if len(prompt) < 2:
        raise HTTPException(status_code=400, detail="描述太短，至少写两个字，比如「一只抱着键盘的小熊」")

    try:
        from server.routes.chat import _resolve_llm_client
        llm, cfg = _resolve_llm_client(user["db_id"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"解析可用模型失败：{e}")
    if llm is None:
        raise HTTPException(
            status_code=400,
            detail="当前没有可用的模型：请先在设置里配置模型，生成形象需要调用模型",
        )

    # 用量埋点：不传 source 的话这条记录会混进 chat 的账里
    try:
        from server.stores.usage import make_sink as _make_sink
        import uuid as _uuid
        llm.usage_sink = _make_sink(
            user_id=user["db_id"], session_id=None, run_id=_uuid.uuid4().hex[:12],
            provider_name=cfg.get("provider_name", ""),
            entry_owner=cfg.get("entry_owner", ""),
        )
    except Exception as e:
        logger.warning(f"形象生成用量埋点初始化失败（不影响生成）: {e}")

    messages = [
        {"role": "system", "content": design_prompt()},
        {"role": "user", "content": prompt},
    ]
    if body.fix:
        # 前端引擎拒了上一版（眼睛压在孔洞里、轮廓自交……）。这些判定只在浏览器里
        # 有，服务端复刻会漂，所以由前端把原因带回来，让模型照着改。
        messages.append({
            "role": "user",
            "content": (
                "The renderer rejected your previous answer for: "
                + "; ".join(str(x)[:120] for x in body.fix[:4])
                + ". Keep the same subject; change only what those points require."
            ),
        })

    # 关掉思考再生成。设计一个形状是确定性任务，不需要推理链；而思考型模型
    # 会为它烧掉整段输出预算（实测 deepseek-flash：开思考 100 秒不返回、
    # 700 token 全花在推理上、content 为空；关掉 2.3 秒出合法 JSON）。
    # 参数怎么关由网关按模型翻译：deepseek 走 extra_body，GPT-5 走 reasoning_effort。
    call_kwargs = {"tools": None, "temperature": 0.4, "source": "avatar"}
    try:
        from agent.model_gateway import ModelGateway
        gw = ModelGateway(cfg.get("model_name", "")).build_params(False, temperature=0.4)
        api = gw.get("api_params") or {}
        if api.get("extra_body"):
            call_kwargs["extra_body"] = api["extra_body"]
        if api.get("reasoning_effort"):
            call_kwargs["reasoning_effort"] = api["reasoning_effort"]
    except Exception as e:
        # 网关翻译失败不该让整个功能不可用：不关思考也能出结果，只是慢
        logger.warning(f"形象生成关闭思考失败（继续按默认参数生成）: {e}")

    try:
        return _AVATAR_POOL.submit(
            _generate_with_retry, llm, messages, call_kwargs
        ).result(timeout=_GENERATE_TIMEOUT_S)
    except concurrent.futures.TimeoutError:
        # 线程还在跑，但用户不该陪它等到底：底层客户端自己会超时收尾
        raise HTTPException(
            status_code=504,
            detail=f"模型 {_GENERATE_TIMEOUT_S} 秒内没有返回，可能是网络或上游拥堵，稍后再试一次",
        )


def _generate_with_retry(llm, messages: List[dict], call_kwargs: dict) -> AvatarGenerateResponse:
    """跑最多两次，把不合规的具体原因回喂给模型让它自己改。"""
    last_errors: List[str] = []
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            resp = llm.chat(messages, **call_kwargs)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"模型调用失败（{e}）")

        raw = (resp.get("content") or "").strip()
        obj, err = extract_json(raw)
        errors = [err] if err else validate_definition(obj)
        if not errors:
            return AvatarGenerateResponse(
                definition=obj,
                name=str(obj.get("name") or ""),
                attempts=attempt,
            )

        last_errors = errors
        logger.info(f"形象生成第 {attempt} 次不合规: {errors[:3]}")
        # 把错误回喂：比原样重发一遍更有机会改对
        messages = messages + [
            {"role": "assistant", "content": raw or "(empty)"},
            {
                "role": "user",
                "content": (
                    "That output is rejected: " + "; ".join(errors) +
                    ". Fix exactly those points and reply with only the JSON object on one line."
                ),
            },
        ]

    raise HTTPException(
        status_code=502,
        detail="生成的形状不合规（越界或字段不对），换个描述再试一次。" + " ".join(last_errors[:2]),
    )
