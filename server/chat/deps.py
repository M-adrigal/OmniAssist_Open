"""运行时依赖获取与线程池桥接。

server.main 里的全局单例只在这里取，其他模块不要自己 import __main__。
"""
import asyncio
from functools import partial


async def _run_sync(func, *args, **kwargs):
    """在线程池中运行同步函数，避免阻塞 asyncio 事件循环"""
    loop = asyncio.get_running_loop()
    if kwargs:
        return await loop.run_in_executor(None, partial(func, *args, **kwargs))
    return await loop.run_in_executor(None, func, *args)


def get_dependencies():
    try:
        from __main__ import get_agent, get_llm_client, get_tool_registry, get_config, get_skill_registry
    except ImportError:
        from server.main import get_agent, get_llm_client, get_tool_registry, get_config, get_skill_registry
    return get_agent(), get_llm_client(), get_tool_registry(), get_config(), get_skill_registry()


def get_session_store():
    try:
        from __main__ import get_session_store as gss
    except ImportError:
        from server.main import get_session_store as gss
    return gss()
