"""轻量事件流与智能体状态快照（ADR-0008 / ADR-0011）。

按解耦地图，Meteor **不做**重型通用事件总线，只提供"核心发、前端收"的极简事件流：
* 同步回调订阅（``add_listener``）与异步队列订阅（``subscribe``）；
* 状态快照（``build_snapshot``）直接从日志累加用量，不引入第二份事实来源。

**故障隔离纪律**：前端是消费者，不能反过来决定核心的死活。
``emit()`` 捕获每个监听器的异常并转成一条 ``ErrorEvent`` 继续广播，
因此一个渲染器崩溃不会打断主循环、也不会让 ``tool_call_id`` 悬空。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from meteor.context.log import EventLog
from meteor.types import (
    AgentEvent,
    ErrorEvent,
    AgentSnapshot,
    AgentStatus,
    AssistantMessageEvent,
    Usage,
)

__all__ = ["EventListener", "ListenerError", "EventStream", "build_snapshot"]

EventListener = Callable[[AgentEvent], None]


@dataclass(frozen=True)
class ListenerError:
    """一次前端监听器异常记录。"""

    source_event_type: str
    error_type: str
    message: str


class EventStream:
    """核心发往前端的单向事件流。"""

    def __init__(self) -> None:
        self._listeners: list[EventListener] = []
        self._queues: list[asyncio.Queue[AgentEvent | None]] = []
        #: 监听器异常历史（只增不减，供测试与排障读取）。
        self.listener_errors: list[ListenerError] = []

    def emit(self, event: AgentEvent) -> None:
        """向所有当前订阅者广播一条事件。

        监听器抛出的异常不会向上传播，也不会改变事件顺序：
        先把原事件投递给全部订阅者，再为每个出错的监听器追加一条 ``ErrorEvent``。
        核心循环因此不受前端质量影响。
        """
        failed: list[Exception] = []
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception as exc:
                failed.append(exc)

        for queue in list(self._queues):
            queue.put_nowait(event)

        for exc in failed:
            self._report_listener_error(event, exc)

    def _report_listener_error(self, source: AgentEvent, exc: Exception) -> None:
        """记录监听器异常，并在原事件之后追加一条 ErrorEvent 通知订阅者。"""
        record = ListenerError(
            source_event_type=source.event_type,
            error_type=type(exc).__name__,
            message=str(exc),
        )
        self.listener_errors.append(record)
        notification = ErrorEvent(
            agent_id=source.agent_id,
            parent_id=source.parent_id,
            seq=source.seq,
            code=f"listener_error:{record.source_event_type}",
            message=f"事件监听器异常（{record.error_type}）：{record.message}",
        )
        for queue in list(self._queues):
            queue.put_nowait(notification)

    def add_listener(self, listener: EventListener) -> Callable[[], None]:
        """注册同步回调监听者，返回反注册函数。"""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return unsubscribe

    @asynccontextmanager
    async def subscribe(self) -> AsyncGenerator[asyncio.Queue[AgentEvent | None], None]:
        """异步队列订阅上下文，退出时自动注销队列。"""
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        self._queues.append(queue)
        try:
            yield queue
        finally:
            try:
                self._queues.remove(queue)
            except ValueError:
                pass

    def close(self) -> None:
        """向所有异步队列订阅者发送结束哨兵（None）。"""
        for queue in list(self._queues):
            queue.put_nowait(None)


def build_snapshot(
    *,
    agent_id: str,
    parent_id: str | None,
    name: str,
    log: EventLog,
    status: AgentStatus,
    step: int,
    active_tool_calls: tuple[str, ...] = (),
) -> AgentSnapshot:
    """从日志投影累计用量，结合当前运行态构造 ``AgentSnapshot``。"""
    total_usage = Usage()
    for event in log.events_for(agent_id):
        if isinstance(event, AssistantMessageEvent):
            total_usage = total_usage + event.usage
    return AgentSnapshot(
        agent_id=agent_id,
        parent_id=parent_id,
        name=name,
        status=status,
        step=step,
        usage=total_usage,
        active_tool_calls=active_tool_calls,
    )
