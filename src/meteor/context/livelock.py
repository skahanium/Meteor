"""活锁检测：压缩 → 重读 → 再压缩（M4-5 / ADR-0014 决定 4）。

要堵的坑（[2612.29384](https://arxiv.org/abs/2612.29384) 实测）：
**压缩丢掉模型需要的文件 → 模型重读 → 又触发压缩 → 丢掉另一个文件 → 无限循环**。
六个已发布 harness 里四个转到超时、两个撞步数上限，有一次发了 1.32 亿输入 token
却没有结果。

## 怎么认

只认这一条，别的都不认：

    某条路径**刚被清扫掉**（出现在某条 ``CompactionSummaryEvent.paths`` 里），
    之后**同一路径**又被 ``read_file`` 读了一次，且重读发生在清扫之后的
    ``within_turns`` 个用户轮次之内。

三条边界必须守住，否则误报会淹没真信号：

* **必须先有清扫**——正常"改了文件再读一遍"（没有任何压缩事件）**不**触发；
* **只认精确路径**——``read_file`` 的 ``metadata["path"]`` 精确匹配（``Path`` 对象比较，
  不是字符串）；``bash`` 绕道读（``sed`` / ``python -c``）追踪不到，这是**诚实的盲区**，
  不假装能覆盖（ADR-0016 的立场）；
* **按用户轮次算**（Q5）——不按 step。一次任务可能连跑十几步，按 step 算"2 轮"
  会退化成"两步"，误报和漏报都失控。

## 命中之后

1. 追加一条 ``HarnessMessageEvent``——"你刚重读了被清理掉的文件 X"
   （原理 02 规律 4 的"第三个声音"）。**追加在末尾，不改已有消息**（原则 4），
   所以不会打掉前缀缓存；
2. 追加一条 ``CompactionPausedEvent``——暂停清扫。**暂停必须落日志**：
   放内存会在恢复会话后丢失，而"恢复后接着烧同一个活锁"正是要防的事；
3. 暂停**到本轮结束**（``until_turn``）：下一条用户消息到来即自动失效，
   所以**不会永久卡死**。

## 状态从日志重算

检测器没有任何内存状态——``detect_livelock()`` 与 ``is_paused()`` 都是
从日志算出来的纯函数。恢复会话、重放日志、分叉，结论都一样。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from meteor.context.log import EventLog
from meteor.types import (
    CompactionPausedEvent,
    CompactionSummaryEvent,
    HarnessMessageEvent,
    LogEvent,
    Message,
    ToolResultEvent,
    UserMessageEvent,
)

__all__ = [
    "DEFAULT_WITHIN_TURNS",
    "LivelockHit",
    "detect_livelock",
    "is_paused",
    "active_pauses",
    "check_livelock",
]

#: 清扫后多少个用户轮次内的重读算活锁（**拍出来的，待实测调整**）。
DEFAULT_WITHIN_TURNS = 2


@dataclass(frozen=True)
class LivelockHit:
    """一次活锁命中（纯数据，不写日志）。"""

    #: 诱发这次重读的那次清扫（摘要事件的序号）。
    summary_seq: int
    #: 被重读的路径。
    path: Path
    #: 重读发生在哪条工具结果上。
    result_seq: int
    #: 清扫发生在第几个用户轮次。
    swept_turn: int
    #: 重读发生在第几个用户轮次。
    reread_turn: int

    @property
    def turns_after(self) -> int:
        """重读比清扫晚了几个用户轮次（0 表示同一轮内）。"""
        return self.reread_turn - self.swept_turn

    def notice(self) -> str:
        """给模型看的提示文本（以 harness 身份追加在末尾）。"""
        return (
            f"[harness] 你刚重读了被清理掉的文件 {self.path}"
            f"（它在第 {self.swept_turn} 轮的压缩里被清掉，现在是第 {self.reread_turn} 轮）。"
            "这通常说明那次压缩丢掉了你还需要的内容——"
            "本轮清扫已暂停，历史不会再被继续清掉。"
            "需要的话直接基于现在上下文里的内容继续，不必反复重读同一个文件。"
        )


def _path_tuple(raw: object) -> tuple[Path, ...]:
    """把 ``paths`` 字段安全地收成路径元组；不是路径元组就返回空。

    畸形值（字符串、列表、``None``、含非 ``Path`` 元素的元组）一律当"没有路径"——
    **不崩、不猜**：猜一个路径会让活锁检测指向错的东西。
    """
    if not isinstance(raw, (tuple, list)):
        return ()
    items = tuple(item for item in raw if isinstance(item, Path))
    return items if len(items) == len(raw) else ()


def _turn_of_seq(events: tuple[LogEvent, ...], seq: int) -> int:
    """``seq`` 所在的用户轮次序号（从 1 起）。"""
    turn = 0
    for event in events:
        if isinstance(event, UserMessageEvent):
            turn += 1
        if event.seq >= seq:
            break
    return turn


def _current_turn(events: tuple[LogEvent, ...]) -> int:
    """当前是第几个用户轮次（没有用户消息时为 0）。"""
    return sum(1 for event in events if isinstance(event, UserMessageEvent))


def detect_livelock(
    events: tuple[LogEvent, ...], *, within_turns: int = DEFAULT_WITHIN_TURNS
) -> tuple[LivelockHit, ...]:
    """从日志里找出所有活锁命中（**纯函数，不写日志、不改写历史**）。

    同一个（清扫, 路径）只报一次：已经就此发过 ``CompactionPausedEvent`` 的不再重复，
    否则模型每轮都会被同一条提示刷屏。

    Args:
        events: 该智能体的全部事件（按日志顺序）。
        within_turns: 清扫后多少个用户轮次内的重读算命中。

    Returns:
        命中的列表（按重读发生的顺序）。空元组表示没有活锁。
    """
    if within_turns < 0:
        raise ValueError(f"within_turns 不能为负：{within_turns}")

    summaries = [e for e in events if isinstance(e, CompactionSummaryEvent)]
    if not summaries:
        return ()  # 没有压缩事件 → 任何重读都是正常行为

    already_reported = {
        (event.summary_seq, path)
        for event in events
        if isinstance(event, CompactionPausedEvent)
        and isinstance(event.paths, tuple)
        for path in event.paths
    }

    hits: list[LivelockHit] = []
    for summary in summaries:
        # **不假设类型**：日志来自外部数据，``paths`` 可能被改坏（字符串、列表、None）。
        # 崩掉整轮对话比漏报一次活锁更糟——所以只认"真的是路径元组"的那几条。
        paths = _path_tuple(summary.paths)
        if not paths:
            continue
        swept_turn = _turn_of_seq(events, summary.seq)
        for event in events:
            if not isinstance(event, ToolResultEvent) or event.seq <= summary.seq:
                continue
            if event.name != "read_file" or event.result.is_error:
                # 只认 read_file 的成功结果——失败的重读（文件不存在等）不是活锁
                continue
            metadata = event.result.metadata or {}
            path = metadata.get("path")
            if not isinstance(path, Path) or path not in paths:
                continue
            if (summary.seq, path) in already_reported:
                continue
            reread_turn = _turn_of_seq(events, event.seq)
            if reread_turn - swept_turn > within_turns:
                continue
            already_reported.add((summary.seq, path))
            hits.append(
                LivelockHit(
                    summary_seq=summary.seq,
                    path=path,
                    result_seq=event.seq,
                    swept_turn=swept_turn,
                    reread_turn=reread_turn,
                )
            )
    return tuple(hits)


def active_pauses(events: tuple[LogEvent, ...]) -> tuple[CompactionPausedEvent, ...]:
    """仍然生效的暂停标记（``until_turn`` 未过期）。"""
    current = _current_turn(events)
    return tuple(
        event
        for event in events
        if isinstance(event, CompactionPausedEvent) and event.until_turn >= current
    )


def is_paused(events: tuple[LogEvent, ...]) -> bool:
    """清扫当前是否处于暂停状态（从日志算出来，不放内存）。

    暂停到**本轮结束**：``until_turn >= 当前轮次`` 期间有效；
    下一条用户消息到来后自动失效——所以不会永久卡死。
    """
    return bool(active_pauses(events))


def check_livelock(
    log: EventLog,
    agent_id: str,
    *,
    within_turns: int = DEFAULT_WITHIN_TURNS,
    parent_id: str | None = None,
) -> tuple[tuple[LivelockHit, ...], tuple[HarnessMessageEvent, ...]]:
    """检测活锁；命中时追加提示与暂停标记（**只追加，不改写历史**）。

    Returns:
        ``(命中列表, 追加的提示事件列表)``。没有命中时两者都是空元组。
    """
    events = log.events_for(agent_id)
    hits = detect_livelock(events, within_turns=within_turns)
    if not hits:
        return (), ()

    current = max(_current_turn(events), 1)
    notices: list[HarnessMessageEvent] = []
    for hit in hits:
        # 提示走 HarnessMessageEvent（原理 02 规律 4 的"第三个声音"）：
        # 追加在末尾、不改已有消息（原则 4），所以不会打掉前缀缓存。
        notice = log.append(
            HarnessMessageEvent(
                agent_id=agent_id,
                parent_id=parent_id,
                message=Message.harness(hit.notice()),
            )
        )
        notices.append(notice)
        # 暂停标记是给清扫器看的内部信号，不进模型上下文。
        log.append(
            CompactionPausedEvent(
                agent_id=agent_id,
                parent_id=parent_id,
                summary_seq=hit.summary_seq,
                paths=(hit.path,),
                reason=(
                    f"路径 {hit.path} 在清扫（seq={hit.summary_seq}）后 "
                    f"{hit.turns_after} 个用户轮次内被 read_file 重读"
                ),
                until_turn=current,
            )
        )
    return hits, tuple(notices)
