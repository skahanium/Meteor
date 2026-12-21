"""会话事件日志接缝（EventLog）与 M1 内存实现（InMemoryLog）。

遵循 ADR-0008（日志是唯一事实来源）：
日志只追加、不改写已有记录；每条事件携带 ``agent_id`` / ``parent_id`` 与单调递增的
全局序号 ``seq``。M2 落地 JSONL 持久化日志时只需提供新的 ``EventLog`` 实现，
上下文投影与主循环一行都不用改。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol, TypeVar

from meteor.types import LogEvent

__all__ = ["EventLog", "InMemoryLog"]

_E = TypeVar("_E", bound=LogEvent)


class EventLog(Protocol):
    """只追加的会话事件日志协议。"""

    def append(self, event: _E) -> _E:
        """追加一条事件，自动分配单调递增序号并返回落账后的事件副本。"""
        ...

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        """按时间顺序返回属于指定智能体的全部事件。"""
        ...

    def all_events(self) -> tuple[LogEvent, ...]:
        """按时间顺序返回整棵智能体树的全部事件。"""
        ...


class InMemoryLog:
    """M1 阶段的内存只追加日志（M2 将由 FileSessionLog 替换）。"""

    def __init__(self) -> None:
        self._events: list[LogEvent] = []
        self._seq: int = 0

    def append(self, event: _E) -> _E:
        self._seq += 1
        stamped = replace(event, seq=self._seq) if event.seq == 0 else event
        if stamped.seq > self._seq:
            self._seq = stamped.seq
        self._events.append(stamped)
        return stamped

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        return tuple(event for event in self._events if event.agent_id == agent_id)

    def all_events(self) -> tuple[LogEvent, ...]:
        return tuple(self._events)

    def __len__(self) -> int:
        return len(self._events)
