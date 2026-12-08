"""会话后台任务与全局任务注册表。

从 server/routes/chat.py 拆出：SessionTask 负责事件缓冲/多订阅者/
断连宽限，模块级的 _running_tasks 是进程内唯一注册表。
"""
import asyncio
import os
import time

from agent.logger import get_logger

logger = get_logger("chat")


# 客户端断开后，后台任务再运行多少秒就自动取消（宽限期内重连则取消倒计时）。
# 默认 0：任务与 SSE 连接彻底解耦，预览文件/看用量/改设置/切会话都不会
# 因为连接短暂断开而杀掉正在生成的回答；只有显式 /stop、进程退出或任务
# 自身异常才结束。需要回收孤儿任务时可用 env 设为 300 等值。
_STREAM_STOP_GRACE = max(0, int(os.environ.get("AGENT_STREAM_STOP_GRACE", "0")))


# ===== SessionTask: 后台任务管理（解耦客户端连接） =====

class SessionTask:
    """跟踪一个会话的后台聊天任务，缓冲 SSE 事件，支持多订阅者"""

    def __init__(self, session_id: str, user_message: str, user_id: int):
        self.session_id = session_id
        self.user_message = user_message
        self.user_id = user_id
        self.status = "running"          # running / waiting_human / completed / failed
        self.waiting_human = False
        self.hidden_user_message = False
        self.events: list[str] = []      # 全量 SSE 事件缓冲
        self.subscribers: list[asyncio.Queue] = []
        self.started_at = time.time()
        self.completed_at: float | None = None
        self.answer = ""
        self._bg_task: asyncio.Task | None = None
        # 断连宽限期计时器（见 _schedule_grace_stop）
        self._grace_task: asyncio.Task | None = None

    def add_event(self, event_str: str):
        """添加一个 SSE 事件到缓冲区，并推送给所有活跃订阅者"""
        self.events.append(event_str)
        if '\"type\": \"human_action\"' in event_str or '"type": "human_action"' in event_str:
            self.waiting_human = True
        # 解析 done 事件，提取 answer
        try:
            if '"type": "done"' in event_str or '"type":"done"' in event_str:
                pass  # done 事件仅标记结束
        except Exception:
            pass
        for q in self.subscribers:
            try:
                q.put_nowait(event_str)
            except asyncio.QueueFull:
                pass

    def mark_waiting_approval(self):
        if self.status == "running":
            self.status = "waiting_approval"

    def mark_running(self):
        if self.status == "waiting_approval":
            self.status = "running"

    def can_stop(self) -> bool:
        """当前还能不能停：以后台 asyncio.Task 是否还活着为准，不看 status。

        等审批时 status 是 waiting_approval，等人类操作时是 waiting_human；
        旧实现只放行 "running"，把「卡在审批上」这种最该停的情况判成
        「任务已结束」并返回 400（前端又静默忽略），用户点停止毫无反应。
        """
        if self._bg_task is not None:
            return not self._bg_task.done()
        return self.status in ("running", "waiting_approval", "waiting_human")

    def mark_completed(self):
        """标记任务完成；本轮若有 human_action，则停在 waiting_human。"""
        if self.status not in ("running", "waiting_human", "waiting_approval"):
            return
        self.status = "waiting_human" if self.waiting_human else "completed"
        self.completed_at = time.time()
        self._cancel_grace_timer()
        for q in self.subscribers:
            try:
                q.put_nowait(None)  # None = 流结束信号
            except asyncio.QueueFull:
                pass

    def mark_failed(self, error: str):
        """标记任务失败"""
        if self.status not in ("running", "waiting_approval"):
            return
        self.status = "failed"
        self.completed_at = time.time()
        self._cancel_grace_timer()
        for q in self.subscribers:
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> asyncio.Queue:
        """订阅任务事件：先回放历史事件，再等待新事件"""
        # 有人（重新）连上来 → 撤掉断连自动停的倒计时（刷新页面就是这条路径）
        self._cancel_grace_timer()
        # 不能用有界队列：订阅者消费慢（预览/设置占满主线程）时，
        # 第 10001 个事件会被静默丢弃；如果丢的是 done/error，前端就永远停在
        # 「正在处理」。events 本身已经全量缓冲，这里再设上限只会制造丢控制事件。
        q: asyncio.Queue = asyncio.Queue()
        # 回放已有事件
        for evt in self.events:
            q.put_nowait(evt)
        # 如果任务已结束，立即发送结束信号
        if self.status in ("completed", "failed"):
            q.put_nowait(None)
        else:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        """取消订阅"""
        if q in self.subscribers:
            self.subscribers.remove(q)
        self._schedule_grace_stop()

    def _cancel_grace_timer(self):
        if self._grace_task and not self._grace_task.done():
            self._grace_task.cancel()
        self._grace_task = None

    def _schedule_grace_stop(self):
        """最后一个订阅者也断开后，启动「宽限期后自动停」倒计时。

        为什么有宽限期：浏览器刷新会先断开再重连（/subscribe 重放事件），
        没有宽限期的「一断就停」会把刷新误杀成停止。宽限期内重连则取消倒计时。
        环境变量 AGENT_STREAM_STOP_GRACE 控制秒数（默认 0 = 关闭自动停止，
        回到「断连后任务跑完为止」的旧行为）。
        """
        if _STREAM_STOP_GRACE <= 0 or self.status != "running" or self.subscribers:
            return
        if self._grace_task and not self._grace_task.done():
            return
        self._grace_task = asyncio.create_task(self._grace_stop())

    async def _grace_stop(self):
        try:
            await asyncio.sleep(_STREAM_STOP_GRACE)
        except asyncio.CancelledError:
            return  # 宽限期内有人重连（或任务已结束），正常取消
        if self.status == "running" and not self.subscribers \
                and self._bg_task and not self._bg_task.done():
            logger.info(
                f"客户端断开超过 {_STREAM_STOP_GRACE}s 且无重连，自动停止后台任务 "
                f"(session={self.session_id})")
            # cancel 触发 _run_chat_background 的 CancelledError 分支：
            # 取消挂起的审批、按「中断」落库已生成内容、标记 failed —— 与手动 /stop 同一路径
            self._bg_task.cancel()


# 全局任务注册表：进程内唯一。多 worker 下这些接口会打到没有该任务的进程，
# 所以 deploy.md 明确禁止多 worker。
_running_tasks: dict[str, SessionTask] = {}


def get_running_task(session_id: str) -> SessionTask | None:
    return _running_tasks.get(session_id)


def set_running_task(session_id: str, task: SessionTask):
    old = _running_tasks.get(session_id)
    if old is not None and old is not task and old._bg_task and not old._bg_task.done():
        # 同一会话绝不允许两个后台任务并行：旧任务即使状态字段失真，
        # 只要 asyncio task 还活着就拒绝覆盖，避免出现两条回复互相踩。
        raise RuntimeError("该会话已有未结束的后台任务")
    _running_tasks[session_id] = task


def remove_running_task(session_id: str, task=None):
    """从注册表移除一个会话的任务。

    `task` 传了就做**身份比对**：任务完成后 300 秒的延迟清理必须只能删掉
    自己那一个。否则「上一轮完成后第 5 分钟」正好落在下一轮中间时，会把
    新任务从注册表里删掉 —— 前端 `/task-status/all` 拿到空结果，把正在
    等待审批的卡片当成陈旧卡片清掉，而后端仍在等审批，界面就彻底没有输出
    （2026-12-08 事故：15:37:29 上一轮完成 → 15:42:29 延迟清理删掉了
    15:37:46 新任务的注册，而 15:42:10 刚好弹了审批）。
    """
    current = _running_tasks.get(session_id)
    if task is not None and current is not None and current is not task:
        return
    _running_tasks.pop(session_id, None)


def get_all_task_statuses(user_id: int) -> dict:
    """获取指定用户的所有任务状态"""
    cleanup_old_tasks()
    result = {}
    for sid, task in _running_tasks.items():
        if task.user_id != user_id:
            continue
        result[sid] = {
            "status": task.status,
            "user_message": task.user_message[:100],
            "started_at": task.started_at,
            "completed_at": task.completed_at,
            "hidden": bool(task.hidden_user_message),
        }
    return result


def cancel_user_tasks(user_id: int):
    """退出登录/管理员清理时取消该用户所有后台任务。"""
    from server.stores.approval import approval_store
    n = 0
    for sid, task in list(_running_tasks.items()):
        if task.user_id != user_id:
            continue
        approval_store.cancel_session(sid)
        if task._bg_task and not task._bg_task.done():
            task._bg_task.cancel()
            n += 1
    return n


def cleanup_old_tasks():
    """清理超过 5 分钟的已完成任务"""
    now = time.time()
    to_remove = [
        sid for sid, t in _running_tasks.items()
        if t.status in ("completed", "failed")
        and t.completed_at
        and now - t.completed_at > 300
    ]
    for sid in to_remove:
        _running_tasks.pop(sid, None)
