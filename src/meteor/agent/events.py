"""轻量事件流与智能体状态快照（ADR-0008 / ADR-0011）。

按解耦地图，Meteor **不做**重型通用事件总线，只提供"核心发、前端收"的极简事件流：
* 同步回调订阅（``add_listener``）与异步队列订阅（``subscribe``）；
* 状态快照（``build_snapshot``）直接从日志累加用量，不引入第二份事实来源。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

from meteor.context.log import EventLog
from meteor.types import (
    AgentEvent,
    AgentSnapshot,
    AgentStatus,
    AssistantMessageEvent,
    Usage,
)

__all__ = ["EventListener", "EventStream", "build_snapshot"]

EventListener = Callable[[AgentEvent], None]


class EventStream:
    """核心发往前端的单向事件流。"""

    def __init__(self) -> None:
        self._listeners: list[EventListener] = []
        self._queues: list[asyncio.Queue[AgentEvent | None]] = []

    def emit(self, event: AgentEvent) -> None:
        """向所有当前订阅者广播一条事件。"""
        for listener in list(self._listeners):
            listener(event)
        for queue in list(self._queues):
            queue.put_nowait(event)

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
