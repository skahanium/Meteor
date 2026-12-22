"""恢复时的日志不变量校验（ADR-0008 / 原理 04 第 4 条）。

**恢复不是"读回来就用"，而是一次不变量校验。** 落盘的日志可能被截断、
被手工改过、或者来自一次崩溃的中间状态；带着这样的历史继续对话，
等于让模型看到一份自己没经历过的上下文——而日志校验完全发现不了。

四条不变量（与 ``notes/m2/step-04-recovery.md`` 一致）：

1. ``seq`` 从 1 起严格连续——序号是日志的位置属性，断号说明有事件被丢掉或改写；
2. 每个 ``AssistantMessageEvent`` 的 ``tool_calls`` 都有配对的 ``ToolResultEvent``
   ——零悬空 ``tool_call_id``。悬空的调用会让多数厂商直接拒绝整个请求；
3. 每个 ``TurnStartedEvent`` 都有配对的 ``TurnFinishedEvent``——成对的生命周期；
4. ``agent_id`` 血缘自洽：``parent_id`` 指向的事件存在且时间更早。

**只报告，不抛异常**：校验器是诊断工具，不是门禁。调用方拿到问题列表后
自己决定是继续、拒绝还是先修日志——把判断权交还给调用方，
而不是让一条警告在深处炸掉整个恢复流程。

本模块只依赖 ``types.py`` 与同层的 ``context/log.py``，**不导入 ``agent/``**：
校验是日志层的事，重建句柄才是循环层的事（见 ``agent/recovery.py``）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from meteor.types import (
    AssistantMessageEvent,
    LogEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

__all__ = ["validate_log"]


def validate_log(events: Iterable[LogEvent]) -> list[str]:
    """逐条检查日志不变量，返回**可读的问题描述列表**。

    Args:
        events: 按**日志顺序**给出的事件（``EventLog.all_events()`` 的结果即可）。
            校验假定输入已按 ``seq`` 升序——它检查的正是"序号是否连续"，
            不能替调用方排序：乱序输入会被如实报成 ``seq`` 不连续。

    Returns:
        问题描述列表；健康日志返回空列表。每个元素是一条独立、完整、
        可直接打印给用户看的中文描述，带上事件序号与 ``agent_id`` 以便定位。

    校验只报告不抛异常：脏日志交给调用方处置（拒绝恢复 / 人工修 / 继续），
    校验器不替调用方做这个决定。
    """
    ordered = list(events)
    problems: list[str] = []

    problems.extend(_check_seq_continuity(ordered))
    problems.extend(_check_tool_call_pairing(ordered))
    problems.extend(_check_turn_pairing(ordered))
    problems.extend(_check_lineage(ordered))
    return problems


def _check_seq_continuity(events: Sequence[LogEvent]) -> list[str]:
    """不变量 1：``seq`` 从 1 起严格连续。"""
    problems: list[str] = []
    expected = 1
    for event in events:
        if event.seq != expected:
            problems.append(
                f"seq 不连续：期望 {expected}，实际 {event.seq}" +
                f"（事件 {event.event_type}，agent={event.agent_id}）"
            )
        expected = event.seq + 1
    return problems


def _check_tool_call_pairing(events: Sequence[LogEvent]) -> list[str]:
    """不变量 2：每个工具调用提议都有配对的结果（零悬空 ``tool_call_id``）。

    配对在**同一智能体**内进行：``tool_call_id`` 只在发起它的智能体里唯一，
    跨智能体重名不算配对（多智能体的子智能体可能自己生成同名 id）。
    """
    problems: list[str] = []
    # (agent_id, tool_call_id) → 提议所在事件的 seq，用于在报告里指回来源。
    proposed: dict[tuple[str, str], int] = {}
    resolved: set[tuple[str, str]] = set()

    for event in events:
        if isinstance(event, AssistantMessageEvent):
            for call in event.message.tool_calls:
                key = (event.agent_id, call.id)
                if key in proposed:
                    problems.append(
                        f"tool_call_id 重复：{call.id!r} 在 agent={event.agent_id} " +
                        f"里被多次提议（seq={proposed[key]} 与 seq={event.seq}）"
                    )
                proposed.setdefault(key, event.seq)
        elif isinstance(event, ToolResultEvent):
            key = (event.agent_id, event.result.tool_call_id)
            if key not in proposed:
                problems.append(
                    f"孤儿工具结果：tool_call_id={event.result.tool_call_id!r} " +
                    f"没有对应的工具调用提议（seq={event.seq}，agent={event.agent_id}）"
                )
            resolved.add(key)

    for (agent_id, call_id), seq in proposed.items():
        if (agent_id, call_id) not in resolved:
            problems.append(
                f"悬空 tool_call_id：{call_id!r} 有提议但没有配对的工具结果" +
                f"（提议在 seq={seq}，agent={agent_id}）"
            )
    return problems


def _check_turn_pairing(events: Sequence[LogEvent]) -> list[str]:
    """不变量 3：``TurnStarted`` / ``TurnFinished`` 成对出现。"""
    problems: list[str] = []
    # 按 agent 分别配对：多智能体各自有独立的 turn 生命周期。
    open_turns: dict[str, tuple[str, int]] = {}
    for event in events:
        if isinstance(event, TurnStartedEvent):
            if event.agent_id in open_turns:
                prev_turn, prev_seq = open_turns[event.agent_id]
                problems.append(
                    f"turn 未收尾：agent={event.agent_id} 的 turn {prev_turn!r}" +
                    f"（seq={prev_seq}）开始后没有 TurnFinishedEvent，" +
                    f"又开始了新的 turn {event.turn_id!r}（seq={event.seq}）"
                )
            open_turns[event.agent_id] = (event.turn_id, event.seq)
        elif isinstance(event, TurnFinishedEvent):
            opened = open_turns.pop(event.agent_id, None)
            if opened is None:
                problems.append(
                    f"孤立的 TurnFinishedEvent：agent={event.agent_id} 的 " +
                    f"turn {event.turn_id!r}（seq={event.seq}）没有对应的 TurnStartedEvent"
                )
            elif opened[0] != event.turn_id:
                problems.append(
                    f"turn_id 不匹配：agent={event.agent_id} 开始的是 {opened[0]!r}" +
                    f"（seq={opened[1]}），收尾的却是 {event.turn_id!r}（seq={event.seq}）"
                )

    for agent_id, (turn_id, seq) in open_turns.items():
        problems.append(
            f"缺少 TurnFinishedEvent：agent={agent_id} 的 turn {turn_id!r}" +
            f"（seq={seq}）没有收尾事件——崩溃常留下这种半轮"
        )
    return problems


def _check_lineage(events: Sequence[LogEvent]) -> list[str]:
    """不变量 4：血缘自洽——``parent_id`` 指向的智能体存在且出现得更早。

    先扫一遍收集每个智能体**首次出现**的位置，再逐条检查：
    只看首次出现会漏掉"首次没带父指针、之后才带上"的情况，
    而那正是日志被改动过的典型痕迹。
    """
    problems: list[str] = []
    first_seen: dict[str, int] = {}
    for event in events:
        first_seen.setdefault(event.agent_id, event.seq)

    for event in events:
        parent = event.parent_id
        if parent is None:
            continue
        if parent == event.agent_id:
            problems.append(
                f"血缘自指：agent={event.agent_id} 的 parent_id 指向自己（seq={event.seq}）"
            )
            continue
        parent_seq = first_seen.get(parent)
        if parent_seq is None:
            problems.append(
                f"血缘断裂：agent={event.agent_id} 的 parent_id={parent!r} " +
                f"在日志里从未出现（seq={event.seq}）"
            )
        elif parent_seq >= event.seq:
            problems.append(
                f"血缘倒置：agent={event.agent_id}（seq={event.seq}）的 parent_id=" +
                f"{parent!r} 首次出现在 seq={parent_seq}，比子智能体还晚"
            )
    return problems
