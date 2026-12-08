"""
并行工具执行器 — 将独立的工具调用在线程池中并行执行

设计原则：
- 三阶段输出：先发所有 tool_call → 并行执行 → 按序发 tool_result
- 线程安全：ToolRegistry/SandboxPool 均已保证线程安全
- 可降级：max_workers=0 时退化为串行

三层约束（由外到内，都可环境变量覆盖）：

  | 层 | 作用范围 | 默认 | 环境变量 |
  |---|---|---|---|
  | 单批线程数 | 一次 execute_batch 内起几个线程 | 4 | PARALLEL_TOOL_MAX_WORKERS |
  | 单用户额度 | 一个用户同时能跑几个（分三个池） | 见下 | PARALLEL_USER_* |
  | 全局额度 | 整个服务同时能跑几个 | 见下 | PARALLEL_GLOBAL_* |

为什么必须另设「全局」这一层：每个 execute_batch 都新建一个线程池，所以
「4 个线程」只是**这一批**的上限，不是**整个服务**的上限。10 个用户同时各跑
4 个，就是 40 个并发线程和最多 40 份沙箱解释器进程 —— 2C2G 的机器直接 OOM。
单用户额度管隔离（一个人不能吃掉全服），全局额度管总闸。

为什么分三个池 —— 三种工具消耗的资源完全不同，混在一个额度里必然错配：

  | 池 | 装什么 | 真实成本 | 全局 / 单用户 |
  |---|---|---|---|
  | 快 (fast) | 纯本地计算 | 微秒级，不占资源 | 16 / 4 |
  | 网络 (net) | 联网抓取 | 只占连接和外部服务配额，不吃内存 | 8 / 4 |
  | 重 (heavy) | 沙箱执行、生成文档、未知工具 | 一份独立 Python 进程的真实内存 | 3 / 2 |

如果只有「快 / 慢」两层，web_search 会和 save_word 抢同一个名额：一个用户
并发查 4 个网页（很常见，也很轻）会被卡到 2 个、凭空慢一倍，而真正该压住的
沙箱进程反而没被单独限制。

**未登记的工具一律进重池** —— 默认最保守。用户上传的技能（任意名字）也落在
这里，因为它们实际就是沙箱执行。漏登记某个网络工具的后果只是「限得更紧」，
不会失控。

为什么满额是「排队」而不是「绕过」：额度一旦能被绕过就等于没有上限。
排队带超时（PARALLEL_ACQUIRE_TIMEOUT，默认 120s），超时返回错误让模型知道
「这次没跑」，既不永久占住线程，也不静默超发。

⚠️ 令牌只包住「执行工具」这一刻，**绝不包住审批等待**。
   审批在 chat.py 里、调用本模块之前完成，天然满足；改代码时不要在审批外面
   套一层 acquire —— 用户不点确认、令牌不释放，会把整个服务堵死。

用法：
    executor = ParallelToolExecutor()
    results = executor.execute_batch(tool_calls, registry, user_id=user_id)

    # 单个工具（chat.py 的单工具分支走这里，否则它能绕过所有额度）
    result_str, error = execute_gated(registry, name, args, user_id=user_id)
"""

import concurrent.futures
import json
import os
import threading
import time

# ---------- 配置 ----------

# 单批线程数。<=0 表示整批退化为串行执行（降级开关）。
MAX_WORKERS = int(os.environ.get("PARALLEL_TOOL_MAX_WORKERS", "4"))

# 快池：纯本地计算，毫秒级返回，不碰网络、不起子进程、不写盘。
FAST_TOOLS = frozenset({
    "calculate",       # 数学运算
    "get_datetime",    # 读系统时间
    "count_chinese",   # 字符统计
    "convert_lunar",   # 历法换算（纯查表）
})

# 网络池：发 HTTP 请求。成本是带宽、连接数和外部服务的限流，不吃本机内存。
NET_TOOLS = frozenset({
    "web_search",
    "fetch_url",
    "web_fetch",
})

# 其余全部进重池（含沙箱执行、文档生成、用户上传技能、任何未登记的工具）

GLOBAL_FAST = int(os.environ.get("PARALLEL_GLOBAL_FAST", "16"))
GLOBAL_NET = int(os.environ.get("PARALLEL_GLOBAL_NET", "8"))
GLOBAL_HEAVY = int(os.environ.get("PARALLEL_GLOBAL_HEAVY", "3"))
USER_FAST = int(os.environ.get("PARALLEL_USER_FAST", "4"))
USER_NET = int(os.environ.get("PARALLEL_USER_NET", "4"))
USER_HEAVY = int(os.environ.get("PARALLEL_USER_HEAVY", "2"))

# 等额度的上限。超时即放弃本次执行并返回错误，不阻塞到天荒地老。
ACQUIRE_TIMEOUT = float(os.environ.get("PARALLEL_ACQUIRE_TIMEOUT", "120"))


class Gate:
    """两层额度闸门：全局一份 + 每用户一份。

    获取顺序固定为「先全局，后用户级」。两层都按同一顺序拿，就不会出现
    A 拿着用户级等全局、B 拿着全局等用户级的循环等待（死锁）。

    release() 必须与 acquire() 严格配对：BoundedSemaphore 在释放次数超过
    初始额度时会抛 ValueError，这是有意的 —— 多释放是 bug，要炸在测试里，
    而不是悄悄把额度放大。
    """

    def __init__(self, global_n: int, user_n: int, name: str = ""):
        self._name = name
        self._user_n = user_n
        self._global_n = global_n
        self._global = threading.BoundedSemaphore(global_n) if global_n > 0 else None
        self._users: dict = {}
        self._lock = threading.Lock()

    # ---- 内部 ----

    def _user_sem(self, uid):
        """取（或建）该用户的信号量。不做回收：用户数量有限，一个信号量几十字节。"""
        if self._user_n <= 0:
            return None
        with self._lock:
            sem = self._users.get(uid)
            if sem is None:
                sem = threading.BoundedSemaphore(self._user_n)
                self._users[uid] = sem
            return sem

    # ---- 对外 ----

    def acquire(self, uid, timeout: float = None) -> bool:
        """申请一个执行名额。拿到返回 True，超时返回 False（且已回滚）。"""
        if timeout is None:
            timeout = ACQUIRE_TIMEOUT
        deadline = time.monotonic() + timeout

        if self._global is not None:
            if not self._global.acquire(timeout=timeout):
                return False

        sem = self._user_sem(uid)
        if sem is not None:
            rest = deadline - time.monotonic()
            if rest <= 0 or not sem.acquire(timeout=rest):
                # 用户级没拿到 → 把已经拿到的全局额度还回去，不许漏
                if self._global is not None:
                    self._global.release()
                return False

        return True

    def release(self, uid):
        """归还名额。只归还确实拿到过的那种：用户级存在才还。"""
        with self._lock:
            sem = self._users.get(uid)
        if sem is not None:
            sem.release()
        if self._global is not None:
            self._global.release()

    def stats(self) -> dict:
        """当前占用情况（诊断 / 测试用）。"""
        with self._lock:
            users = len(self._users)
        return {
            "name": self._name,
            "global_limit": self._global_n if self._global_n > 0 else None,
            "user_limit": self._user_n if self._user_n > 0 else None,
            "user_count": users,
        }


# 模块级单例 —— 必须在模块级，不能挂在实例上：
# chat.py 每次调用都新建 ParallelToolExecutor()，挂在实例上等于没有全局限制。
GATE_FAST = Gate(GLOBAL_FAST, USER_FAST, "fast")
GATE_NET = Gate(GLOBAL_NET, USER_NET, "net")
GATE_HEAVY = Gate(GLOBAL_HEAVY, USER_HEAVY, "heavy")


def gate_for(tool_name: str) -> Gate:
    """按工具名选池。两个名单都没命中的一律进重池（保守方向）。"""
    if tool_name in FAST_TOOLS:
        return GATE_FAST
    if tool_name in NET_TOOLS:
        return GATE_NET
    return GATE_HEAVY


def pool_stats() -> dict:
    """三个池子的当前限额，供诊断接口 / 测试读取。"""
    return {"fast": GATE_FAST.stats(), "net": GATE_NET.stats(), "heavy": GATE_HEAVY.stats()}


class ParallelToolExecutor:
    """并行工具执行器，用于批量执行独立的工具调用"""

    def __init__(self, max_workers: int = None):
        """初始化并行执行器

        Args:
            max_workers: 单批最大线程数，默认读取环境变量 PARALLEL_TOOL_MAX_WORKERS（默认 4）
                         设为 0 或 1 时退化为串行执行
        """
        self._max_workers = max_workers if max_workers is not None else MAX_WORKERS

    def execute_batch(self, tool_calls: list, registry, user_id: int = None,
                      public_id: str = None, usage_sink=None, session_id: str = None) -> list:
        """并行执行一批工具调用

        Args:
            tool_calls: LLM 返回的 tool_calls 列表
            registry: ToolRegistry 实例
            user_id: 当前用户内部整数 ID（权限判定 / DB 关联 / 额度归属）
            public_id: 当前用户对外不透明 ID（沙箱文件输出隔离）
            usage_sink: 本次请求的 token 用量回传钩子（工具内部若间接调模型时用）

        Returns:
            list: 按原始顺序排列的结果列表，每项为
                  {"name", "arguments", "result", "error", "tool_call_id"}
        """
        if self._max_workers <= 0 or len(tool_calls) <= 1:
            return self._execute_sequential(tool_calls, registry, user_id, public_id, usage_sink, session_id)

        return self._execute_parallel(tool_calls, registry, user_id, public_id, usage_sink, session_id)

    def _execute_parallel(self, tool_calls, registry, user_id, public_id=None, usage_sink=None,
                          session_id=None):
        """并行执行（ThreadPoolExecutor + 双层额度）"""
        results = [None] * len(tool_calls)

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(self._max_workers, len(tool_calls))
        ) as executor:
            futures = []
            for i, tc in enumerate(tool_calls):
                name = tc["function"]["name"]
                args = json.loads(tc["function"]["arguments"])
                f = executor.submit(self._execute_one_gated, registry, name, args, user_id,
                                    public_id, usage_sink, session_id)
                futures.append((i, tc, f))

            for i, tc, f in futures:
                try:
                    result_str, error = f.result()
                except Exception as e:
                    result_str = f"工具执行错误: {str(e)}"
                    error = True

                results[i] = {
                    "name": tc["function"]["name"],
                    "arguments": json.loads(tc["function"]["arguments"]),
                    "result": result_str,
                    "error": error,
                    "tool_call_id": tc.get("id", ""),
                }

        return results

    @classmethod
    def _execute_one_gated(cls, registry, name, args, user_id, public_id=None, usage_sink=None,
                           session_id=None):
        """带额度控制地执行单个工具。

        额度在 finally 里归还 —— 工具抛异常、超时、返回错误串都不影响归还。
        漏归还的后果是「额度永久少一个」，表现为服务越跑越慢，很难定位，
        所以 test_parallel_executor.py 专门测异常路径的归还。
        """
        gate = gate_for(name)
        if not gate.acquire(user_id):
            return (
                f"并发额度等待超时（{ACQUIRE_TIMEOUT:g} 秒），本次未执行。"
                f"可以稍后重试，或减少同时发起的工具数量。",
                True,
            )
        try:
            return cls._execute_one(registry, name, args, user_id, public_id, usage_sink, session_id)
        finally:
            gate.release(user_id)

    @staticmethod
    def _execute_one(registry, name, args, user_id, public_id=None, usage_sink=None,
                     session_id=None):
        """执行单个工具调用（线程安全）

        Args:
            registry: ToolRegistry 实例
            name: 工具名称
            args: 参数字典
            user_id: 用户内部整数 ID
            public_id: 用户对外不透明 ID（文件输出隔离）
            usage_sink: 本次请求的 token 用量回传钩子

        Returns:
            tuple: (result_str, error_flag)
        """
        try:
            result = registry.execute(name, args, user_id=user_id, public_id=public_id,
                                      usage_sink=usage_sink, session_id=session_id)
            if isinstance(result, dict):
                result_str = json.dumps(result, ensure_ascii=False)
            else:
                result_str = str(result)
            error = (
                result_str.startswith("Error")
                or result_str.startswith("[沙箱执行失败]")
                or result_str.startswith("[沙箱执行超时]")
                or result_str.startswith("[沙箱异常]")
                or result_str.startswith("[工具执行异常]")
            )
            return result_str, error
        except Exception as e:
            return f"工具执行错误: {str(e)}", True

    def _execute_sequential(self, tool_calls, registry, user_id, public_id=None, usage_sink=None,
                            session_id=None):
        """串行执行（降级模式，当 max_workers <= 0 或仅 1 个工具调用时使用）

        仍然逐个过额度：串行不等于免限流，否则「一次只发一个工具」就能绕过
        全部上限。
        """
        results = []
        for tc in tool_calls:
            result_str, error = self._execute_one_gated(
                registry,
                tc["function"]["name"],
                json.loads(tc["function"]["arguments"]),
                user_id,
                public_id,
                usage_sink,
                session_id,
            )
            results.append({
                "name": tc["function"]["name"],
                "arguments": json.loads(tc["function"]["arguments"]),
                "result": result_str,
                "error": error,
                "tool_call_id": tc.get("id", ""),
            })
        return results


def execute_gated(registry, name, args, user_id=None, public_id=None, usage_sink=None,
                  session_id=None):
    """执行单个工具并过额度闸门。

    chat.py 里「只有一个待执行工具」的分支会直接调 registry.execute()，
    那条路径不经过本模块，等于完全不受限流约束 —— 这里是给它用的入口。

    Returns:
        tuple: (result_str, error_flag)
    """
    return ParallelToolExecutor._execute_one_gated(
        registry, name, args, user_id, public_id, usage_sink, session_id
    )
