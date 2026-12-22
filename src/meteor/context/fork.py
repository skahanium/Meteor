"""分叉的只读视图与分叉点解析（ADR-0008 / ADR-0017）。

**分叉 = 换一种投影方式**（ADR-0008）：日志只追加、不改写，
所以"从第 3 轮换个方向试"不需要复制数组、不需要分支标记——
只需要一个"只看前 N 条事件"的视图。

本模块提供两样东西：

* ``ForkPoint``：把"按 ``seq``"或"按第 N 条用户消息"解析成**事件前缀**；
* ``ForkView``：只读视图，实现 ``EventLog`` 协议的读侧。

**为什么 ``ForkView.append()`` 抛 ``NotImplementedError`` 而不是静默接受**：
分叉视图代表"到这里为止的历史"，写进去就等于改写历史。
静默接受会让调用方以为自己的分支被记下了，实际却丢在内存里——
所以宁可大声报错。

复制前缀到新会话目录的动作在 ``agent/fork.py``（``fork_agent``）：
那里要构造 ``AgentHandle``，而 ``context/`` 按分层纪律不得导入 ``agent/``。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import NoReturn

from meteor.types import LogEvent, TurnStartedEvent, UserMessageEvent

__all__ = ["ForkError", "ForkPoint", "ForkView"]


class ForkError(ValueError):
    """分叉点越界或无法解析（错误信息带上实际范围，便于定位）。"""


@dataclass(frozen=True)
class ForkPoint:
    """一个分叉点：**到此为止**的事件前缀。

    两种定位方式（互斥）：

    * ``up_to_seq``：保留 ``seq <= up_to_seq`` 的事件（按序号截断）；
    * ``user_message_index``：保留"第 N 条用户消息**所在 turn 之前**"的事件
      （N 从 1 起；``--fork-at 1`` 表示从第一次提问之前分叉，
      新会话不含第一次任务之后的任何事件）。
      切点回退到该 turn 的 ``TurnStartedEvent``——只按用户消息的 ``seq`` 截断
      会留下一个没有收尾的半轮。

    两者都为空表示"从空历史开始"（等价于全新会话）。
    """

    up_to_seq: int | None = None
    user_message_index: int | None = None

    def __post_init__(self) -> None:
        if self.up_to_seq is not None and self.user_message_index is not None:
            raise ForkError(
                "分叉点只能二选一：up_to_seq（按序号）或 user_message_index（按第几条用户消息）"
            )
        if self.up_to_seq is not None and self.up_to_seq < 0:
            raise ForkError(f"up_to_seq 不能为负：{self.up_to_seq}")
        if self.user_message_index is not None and self.user_message_index < 1:
            raise ForkError(
                f"user_message_index 从 1 起，不能为 {self.user_message_index}"
            )

    @classmethod
    def at_seq(cls, seq: int) -> ForkPoint:
        """按序号定位：保留 ``seq <= seq`` 的全部事件。"""
        return cls(up_to_seq=seq)

    @classmethod
    def before_user_message(cls, index: int) -> ForkPoint:
        """按"第 N 条用户消息"定位：保留它**之前**的事件（N 从 1 起）。"""
        return cls(user_message_index=index)

    def resolve(self, events: Iterable[LogEvent]) -> tuple[LogEvent, ...]:
        """把分叉点解析成事件前缀。

        Args:
            events: 按日志顺序给出的事件（``EventLog.all_events()``）。

        Returns:
            属于前缀的事件，按原顺序。

        Raises:
            ForkError: 分叉点越界（``seq`` 超过最大事件，或 N 超过用户消息数）。
        """
        ordered = list(events)
        if self.up_to_seq is not None:
            return self._resolve_by_seq(ordered)
        if self.user_message_index is not None:
            return self._resolve_by_user_message(ordered)
        return ()

    def _resolve_by_seq(self, events: Sequence[LogEvent]) -> tuple[LogEvent, ...]:
        max_seq = events[-1].seq if events else 0
        if self.up_to_seq is not None and self.up_to_seq > max_seq:
            raise ForkError(
                f"分叉点越界：up_to_seq={self.up_to_seq} 超过日志最大 seq={max_seq}"
                + ("（日志为空）" if not events else "")
            )
        return tuple(event for event in events if event.seq <= (self.up_to_seq or 0))

    def _resolve_by_user_message(self, events: Sequence[LogEvent]) -> tuple[LogEvent, ...]:
        """保留"第 N 条用户消息所在 turn 之前"的完整历史。

        一个 turn 从 ``TurnStartedEvent`` 开始，用户消息在它之后。
        只按 ``seq < user_seq`` 截断会把这一轮的 ``turn_started`` 留下，
        恢复时就是一个没有收尾的半轮——所以切点要**回退到该 turn 的起点**。
        """
        assert self.user_message_index is not None
        user_seqs = [event.seq for event in events if isinstance(event, UserMessageEvent)]
        if self.user_message_index > len(user_seqs):
            raise ForkError(
                f"分叉点越界：日志里只有 {len(user_seqs)} 条用户消息，"
                + f"无法定位第 {self.user_message_index} 条"
            )
        cut = user_seqs[self.user_message_index - 1]
        # 回退到该用户消息所属 turn 的起点（含起点，不含这一轮的任何事件）。
        start = cut
        for index in range(len(events) - 1, -1, -1):
            event = events[index]
            if event.seq > cut:
                continue
            if isinstance(event, TurnStartedEvent) and event.seq <= cut:
                start = event.seq
                break
        return tuple(event for event in events if event.seq < start)

    def describe(self) -> str:
        """人可读的分叉点描述（写进日志与前端事件，便于排障）。"""
        if self.up_to_seq is not None:
            return f"seq<={self.up_to_seq}"
        if self.user_message_index is not None:
            return f"第 {self.user_message_index} 条用户消息之前"
        return "空历史"


class ForkView:
    """只读日志视图：只看某一段前缀，实现 ``EventLog`` 协议的读侧。

    典型用法是"先在视图上试，再决定要不要落盘"::

        view = ForkView(log.all_events(), up_to_seq=12)
        handle = AgentHandle(..., log=view)   # 投影只看前 12 条

    ``append()`` 抛 ``NotImplementedError``：视图代表"到这里为止的历史"，
    写进去等于改写历史。宁可大声报错，也不要静默丢数据。
    """

    def __init__(self, events: Iterable[LogEvent], *, up_to_seq: int | None = None) -> None:
        ordered = list(events)
        if up_to_seq is not None:
            max_seq = ordered[-1].seq if ordered else 0
            if up_to_seq > max_seq:
                raise ForkError(
                    f"分叉点越界：up_to_seq={up_to_seq} 超过日志最大 seq={max_seq}"
                )
            if up_to_seq < 0:
                raise ForkError(f"up_to_seq 不能为负：{up_to_seq}")
            ordered = [event for event in ordered if event.seq <= up_to_seq]
        self._events = tuple(ordered)

    def all_events(self) -> tuple[LogEvent, ...]:
        return self._events

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        return tuple(event for event in self._events if event.agent_id == agent_id)

    def append(self, event: LogEvent) -> NoReturn:
        """永远抛 ``NotImplementedError``：分叉视图不能写。

        入参用 ``LogEvent`` 而非泛型：这条路径永远不会返回，
        返回类型标成 ``NoReturn``，调用方写 ``stamped = view.append(e)``
        之后的事不会发生。运行时一律抛错，不静默丢数据。
        """
        raise NotImplementedError(
            "ForkView 是只读视图，不能追加事件——写进去等于改写历史。"
            + "要继续对话请用 fork_agent() 把前缀复制成新会话。"
        )

    def __len__(self) -> int:
        return len(self._events)
