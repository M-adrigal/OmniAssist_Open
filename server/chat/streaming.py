"""流式输出辅助：thinking 切分、MCP 规则注入、缓存工具上下文、线程池流。

这里不碰会话状态，输入输出都是纯数据；真正的循环仍在 routes/chat.py。
"""
import asyncio
import os
import re
import threading


def _split_thinking(content: str):
    """从内容中分离 <thinking> 标签内的思考过程和标签外的正式回答

    Args:
        content: 模型原始输出

    Returns:
        (thinking, answer): 思考内容（可为空）和正式回答
    """
    pattern = r'<thinking>\s*(.*?)\s*</thinking>'
    match = re.search(pattern, content, re.DOTALL)
    if not match:
        return '', content.strip()

    thinking = match.group(1).strip()
    before = content[:match.start()].strip()
    after = content[match.end():].strip()
    answer = (before + '\n\n' + after).strip() if before and after else (before or after)
    return thinking, answer


def _build_mcp_prompt() -> str:
    """MCP 使用规则（按需注入，见 _stream_chat 的挂载点）。

    模型默认会用别家客户端的常识回答，那些常识在这里是错的。只写会改变
    行为的部分：配置在哪、要不要重启、有没有现成工具可用。
    """
    return (
        "\n\nMCP 服务（重要）：\n"
        "1. 本平台的 MCP 服务配在界面里的「MCP 服务」：逐条改用列表，整批改用里面的「配置清单」"
        "（那是一份 JSON 视图，能整段复制出去）。它不在磁盘上的配置文件里，"
        "改完下一句话就生效，**不需要重启服务，也不需要重启客户端**。"
        "不要照搬别家客户端「改完重启」的说法。\n"
        "2. 用户问「我接了哪些服务」「某个服务为什么用不了」时，用 mcp_list 工具查现状，不要凭印象回答。\n"
        "3. 用户给了一个 MCP 地址或一行命令、想知道能提供什么时，用 mcp_probe 工具先探一次，"
        "按真实返回回答（有哪些工具、要不要密钥）。探不通就如实说卡在哪一步。\n"
        "4. 要替用户建一条记录时用 mcp_add 工具：它建完会直接启用并当场探测一次，"
        "但密钥只能用户本人在界面里填，你不要索取密钥、也不要代替用户填写。\n"
        "5. 读到「本地命令型 / stdio」的服务说明时：这类服务本平台直接支持，把那一行命令填进去就行，"
        "不需要装桥接层、不需要另外起一个 HTTP 服务。\n"
        "6. 用户想「导出配置」「搬到别的客户端」「一次改好几个服务」时，告诉他用「配置清单」："
        "点「复制」拿到的那份是标准格式，粘到 Claude Desktop / Cursor 就能用。"
        "但那份里不含密钥，换个地方要各自重新填一次 —— 这是有意的，别建议他在清单里放密钥。\n"
    )


def _extract_cached_tool_context(messages: list) -> str:
    """从历史消息中提取最近工具调用信息，生成可复用提示

    Args:
        messages: 会话历史消息列表

    Returns:
        str: 缓存工具提示文本，无缓存则返回空字符串
    """
    tool_names = []
    seen = set()
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            for t in msg.get("tools", []):
                name = t.get("name", "")
                if name and name not in seen:
                    seen.add(name)
                    tool_names.append(name)
        if len(tool_names) >= 5:
            break

    if not tool_names:
        return ""

    return (
        f"以下工具已在本次对话中执行过：{', '.join(tool_names)}\n"
        "如果用户的新问题可以用这些工具的历史结果直接回答，请引用历史数据，不要重复调用工具。\n"
        "只有当用户明确要求重新查询、或数据范围超出已有结果时，才需要重新调用。"
    )


# 上游「僵死」判定：连续多少秒没有任何数据块就认定这条流废了。
#
# 2026-12-03 一次真实事故：迭代 24 的流式请求 11:24:48 发出去，之后 30 分钟
# 一条日志都没有，任务既不结束也不报错，用户点「停止」也看不到任何反应。
# 有些网关/代理会持续发 SSE 注释（心跳）但永远不出 data，httpx 的 read
# 超时被心跳不断重置，于是 `next(stream)` 永久阻塞 —— 单次请求超时挡不住。
# 这里按「多久没收到数据」兜底，超时后关闭流并把错误抛给主循环收尾。
# 0 或负数 = 关闭这个兜底（回到旧行为）。
_IDLE_TIMEOUT_ENV = "AGENT_LLM_IDLE_TIMEOUT"


class LLMIdleTimeout(RuntimeError):
    """上游长时间没有返回任何数据，判定为连接僵死（不是普通网络抖动）。"""


def _idle_timeout() -> float | None:
    """读环境变量，返回秒数；<=0 返回 None（不启用）。每次调用现读，便于排障时调。"""
    try:
        v = float(os.environ.get(_IDLE_TIMEOUT_ENV, "300"))
    except (TypeError, ValueError):
        v = 300.0
    return v if v > 0 else None


def _close_stream_bg(stream):
    """在守护线程里关流，**不要 await**。

    `next(stream)` 本身还堵在线程池里等网络，如果这里再用 run_in_executor
    等 stream.close() 返回，取消信号就永远走不到 except CancelledError：
    表现正是「点停止没反应，日志里连『已取消』都没有」。
    close 自己也可能卡在网络 IO 上，所以也不能同步调用。
    """
    if stream is None or not hasattr(stream, "close"):
        return

    def _run():
        try:
            stream.close()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True, name="llm-stream-close").start()
    except Exception:
        pass


async def _stream_llm_async(llm, chat_messages, tools, api_params):
    """在线程池中运行 LLM 流式调用，避免阻塞事件循环

    每次 next(iterator) 在独立线程中执行，让出事件循环给其他请求。
    连续 `_idle_timeout()` 秒拿不到任何数据时抛 LLMIdleTimeout。
    """
    loop = asyncio.get_running_loop()
    stream = await loop.run_in_executor(
        None,
        lambda: llm.chat_stream(chat_messages, tools=tools, **api_params)
    )
    idle = _idle_timeout()
    try:
        it = iter(stream)
        _SENTINEL = object()
        while True:
            try:
                chunk = await asyncio.wait_for(
                    loop.run_in_executor(None, next, it, _SENTINEL), timeout=idle)
            except asyncio.TimeoutError:
                _close_stream_bg(stream)
                raise LLMIdleTimeout(
                    f"上游 {int(idle or 0)} 秒没有返回任何数据，已判定连接僵死") from None
            if chunk is _SENTINEL:
                break
            yield chunk
    finally:
        _close_stream_bg(stream)
