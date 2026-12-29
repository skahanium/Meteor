"""恢复时的日志不变量校验（ADR-0008 / 原理 04 第 4 条）。

**恢复不是"读回来就用"，而是一次不变量校验。** 落盘的日志可能被截断、
被手工改过、或者来自一次崩溃的中间状态；带着这样的历史继续对话，
等于让模型看到一份自己没经历过的上下文——而日志校验完全发现不了。

底座四条不变量（与 ADR-0008 / 原理 04 一致，单智能体时代就有）：

1. ``seq`` 从 1 起严格连续——序号是日志的位置属性，断号说明有事件被丢掉或改写；
2. 每个 ``AssistantMessageEvent`` 的 ``tool_calls`` 都有配对的 ``ToolResultEvent``
   ——零悬空 ``tool_call_id``。悬空的调用会让多数厂商直接拒绝整个请求；
3. 每个 ``TurnStartedEvent`` 都有配对的 ``TurnFinishedEvent``——成对的生命周期；
4. ``agent_id`` 血缘自洽：``parent_id`` 指向的事件存在且时间更早。

多智能体加强不变量（M7-9）——整棵树共用一个日志之后，"血缘"不再只是一个指针：

5. **非根智能体必须带 ``parent_id``**：子智能体的事件不能没有父指针，同一智能体的
   父指针必须一致、与 ``agent_spawned`` 的派生关系一致，一棵树只有一个根；
6. **血缘无环**：沿 ``parent_id`` 追溯必须能到达根（底座只查自指）；
7. **深度 ≤ ``max_depth``**：``agent_spawned`` 记录的深度与血缘链一致，父节点剩余
   额度为 0 时不能再派生，子的 ``max_depth`` 只能比父更窄；
8. **子 turn 嵌在父 turn 内**：子智能体的 turn 开始时必须有祖先的 turn 处于打开状态，
   且祖先的 turn 不能在子 turn 结束之前收尾（交叉收尾）。

**旧日志兼容分支**：单智能体日志（没有 ``agent_spawned``、事件不带 ``parent_id``）
没有子智能体，第 5～8 条没有可违反的对象——旧日志继续可恢复，一条规则都不用放宽。

**只报告，不抛异常**：校验器是诊断工具，不是门禁。调用方拿到问题列表后
自己决定是继续、拒绝还是先修日志——把判断权交还给调用方，
而不是让一条警告在深处炸掉整个恢复流程。

本模块只依赖 ``types.py`` 与同层的 ``context/log.py``，**不导入 ``agent/``**：
校验是日志层的事，重建句柄才是循环层的事（见 ``agent/recovery.py``）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from meteor.types import (
    AgentFinishedEvent,
    AgentSpawnedEvent,
    AssistantMessageEvent,
    LogEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

__all__ = ["Lineage", "read_lineage", "validate_log"]


@dataclass(frozen=True)
class Lineage:
    """从日志事件里读出的血缘：每个智能体的父指针、派生记录与首次出现位置。

    纯数据、只在一次 ``validate_log`` 里用：加强不变量都要沿父子关系走，
    先扫一遍把关系收拢，后面的检查就不必各自再扫日志。
    """

    #: agent_id → 首次出现事件的 seq（按日志顺序）。
    first_seen: dict[str, int]
    #: agent_id → 它的事件里出现过的 parent_id 取值 → 该取值首次出现的 seq。
    parents: dict[str, dict[str | None, int]]
    #: child_id → 派生它的那条 ``agent_spawned`` 事件（同名多次派生只记第一条）。
    spawned: dict[str, AgentSpawnedEvent]

    def parent_of(self, agent_id: str) -> str | None:
        """该智能体的父指针：优先取它自己事件里的 ``parent_id``，没有再退回派生记录。

        子智能体刚派生、还没写任何事件时，父关系只存在于父的 ``agent_spawned`` 里。
        """
        declared = {
            parent: seq for parent, seq in self.parents.get(agent_id, {}).items() if parent is not None
        }
        if declared:
            return min(declared, key=lambda parent: declared[parent])
        spawn = self.spawned.get(agent_id)
        return spawn.agent_id if spawn is not None else None

    def exists(self, agent_id: str) -> bool:
        """日志里是否有这个智能体的痕迹（自己的事件，或被派生的记录）。"""
        return agent_id in self.first_seen or agent_id in self.spawned

    def ancestors(self, agent_id: str) -> tuple[str, ...]:
        """从直接父节点到根的祖先链（有环时在重复处停下，环由专门的不变量报告）。"""
        chain: list[str] = []
        seen = {agent_id}
        current = self.parent_of(agent_id)
        while current is not None and current not in seen and self.exists(current):
            chain.append(current)
            seen.add(current)
            current = self.parent_of(current)
        return tuple(chain)

    def depth_of(self, agent_id: str) -> int | None:
        """按血缘链计算深度（根为 0）；父指针成环或指向日志外时无法确定，返回 ``None``。"""
        depth = 0
        seen = {agent_id}
        current = self.parent_of(agent_id)
        while current is not None:
            if current in seen or not self.exists(current):
                return None
            depth += 1
            seen.add(current)
            current = self.parent_of(current)
        return depth


@dataclass(frozen=True)
class _OpenTurn:
    """校验器内部用：一个已开始、尚未收尾的 turn。"""

    agent_id: str
    turn_id: str
    seq: int


def validate_log(events: Iterable[LogEvent], *, max_depth: int | None = None) -> list[str]:
    """逐条检查日志不变量，返回**可读的问题描述列表**。

    Args:
        events: 按**日志顺序**给出的事件（``EventLog.all_events()`` 的结果即可）。
            校验假定输入已按 ``seq`` 升序——它检查的正是"序号是否连续"，
            不能替调用方排序：乱序输入会被如实报成 ``seq`` 不连续。
        max_depth: 可选，树的深度上限（根规格的 ``max_depth``）。给出时任何深度
            超过它的智能体都会被报出来；缺省只用日志自身记录的派生关系判断。

    Returns:
        问题描述列表；健康日志返回空列表。每个元素是一条独立、完整、
        可直接打印给用户看的中文描述，带上事件序号与 ``agent_id`` 以便定位。

    校验只报告不抛异常：脏日志交给调用方处置（拒绝恢复 / 人工修 / 继续），
    校验器不替调用方做这个决定。
    """
    ordered = list(events)
    lineage = read_lineage(ordered)
    problems: list[str] = []

    problems.extend(_check_seq_continuity(ordered))
    problems.extend(_check_tool_call_pairing(ordered))
    problems.extend(_check_turn_pairing(ordered))
    problems.extend(_check_lineage(ordered))
    # M7-9 加强不变量：只对多智能体日志生效。单智能体日志没有子智能体，
    # 下面四条检查找不到可检查的对象，自然一条都不报——旧日志继续可恢复。
    problems.extend(_check_parent_pointers(lineage))
    problems.extend(_check_lineage_cycles(lineage))
    problems.extend(_check_depth_limits(lineage, max_depth))
    problems.extend(_check_turn_nesting(ordered, lineage))
    problems.extend(_check_spawn_and_finish(ordered, lineage))
    return problems


def _check_spawn_and_finish(events: Sequence[LogEvent], lineage: Lineage) -> list[str]:
    """派生 / 结束记录自身的完整性（M7 审查补的加强不变量）。

    * 同一个 ``child_id`` 只能被派生一次（哪怕父不同）——两次派生会让两份血缘
      混进同一个 ``agent_id``，恢复时只认第一份；
    * ``agent_finished`` 必须跟在一次派生之后、只能出现一次、且不能是根；
    子智能体记录的 ``max_depth`` 只与父的记录互相约束；它与**根当前规格**的关系由恢复
    （``agent/recovery.py``）在重建子规格时夹住——根的上限不在日志里，校验器无从比较。

    已知局限：带 ``parent_id`` 却没有 ``agent_spawned`` 的智能体**不报**——``attach_child``
    （恢复时接回未完成的子节点、测试夹具）本来就不记派生事件；这类智能体的用量不进
    树级预算投影（投影只沿派生记录展开）。
    """
    problems: list[str] = []
    spawned_seq: dict[str, int] = {}
    finished: dict[str, int] = {}
    for event in events:
        if isinstance(event, AgentSpawnedEvent):
            previous = spawned_seq.get(event.child_id)
            if previous is not None:
                problems.append(
                    f"重复派生：agent_spawned（seq={event.seq}）再次派生 {event.child_id!r}"
                    + f"（首次在 seq={previous}）——同一个子智能体 id 只能派生一次"
                )
            else:
                spawned_seq[event.child_id] = event.seq
        elif isinstance(event, AgentFinishedEvent):
            spawn_seq = spawned_seq.get(event.agent_id)
            if spawn_seq is None:
                problems.append(
                    f"agent_finished（seq={event.seq}）对应的智能体 {event.agent_id!r} "
                    + "从未被派生——结束记录必须跟在一次派生之后"
                )
            previous = finished.get(event.agent_id)
            if previous is not None:
                problems.append(
                    f"重复结束：agent_finished（seq={event.seq}）再次结束 {event.agent_id!r}"
                    + f"（首次在 seq={previous}）"
                )
            finished[event.agent_id] = event.seq
    return problems


def read_lineage(events: Sequence[LogEvent]) -> Lineage:
    """扫一遍事件，收拢父子关系（每个智能体的父指针取值与派生记录）。"""
    first_seen: dict[str, int] = {}
    parents: dict[str, dict[str | None, int]] = {}
    spawned: dict[str, AgentSpawnedEvent] = {}
    for event in events:
        first_seen.setdefault(event.agent_id, event.seq)
        parents.setdefault(event.agent_id, {}).setdefault(event.parent_id, event.seq)
        if isinstance(event, AgentSpawnedEvent):
            spawned.setdefault(event.child_id, event)
    return Lineage(first_seen=first_seen, parents=parents, spawned=spawned)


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


def _check_parent_pointers(lineage: Lineage) -> list[str]:
    """不变量 5：非根智能体必须带 ``parent_id``，且父指针前后一致、全树只有一个根。

    一个智能体是"非根"的依据有两种：日志里有 ``agent_spawned`` 派生出它，或者它的
    事件自己带了 ``parent_id``。非根智能体的事件缺 ``parent_id``（哪怕只有一条）、
    同一智能体指向不同的父、与 ``agent_spawned`` 记录的派生者不符，都是血缘被破坏的痕迹。
    """
    problems: list[str] = []
    roots: list[str] = []
    for agent_id in lineage.first_seen:
        seen = lineage.parents[agent_id]
        declared = {parent: seq for parent, seq in seen.items() if parent is not None}
        spawn = lineage.spawned.get(agent_id)
        is_child = spawn is not None or bool(declared)
        if len(declared) > 1:
            shown = "、".join(
                f"{parent!r}（seq={seq}）"
                for parent, seq in sorted(declared.items(), key=lambda item: item[1])
            )
            problems.append(
                f"parent_id 不一致：agent={agent_id} 的事件指向了不同的父智能体：{shown}"
                + "——同一智能体的父指针必须始终一致"
            )
        if declared and spawn is not None:
            chosen = min(declared, key=lambda parent: declared[parent])
            if chosen != spawn.agent_id:
                problems.append(
                    f"血缘不一致：agent={agent_id} 由 {spawn.agent_id!r} 派生"
                    + f"（agent_spawned seq={spawn.seq}），但它的事件 parent_id={chosen!r}"
                    + f"（seq={declared[chosen]}）"
                )
        if is_child and None in seen:
            if spawn is not None:
                hint = f"，而 {spawn.agent_id!r} 的 agent_spawned（seq={spawn.seq}）已派生出它"
            else:
                first = min(declared, key=lambda parent: declared[parent])
                hint = f"，而它其余事件的 parent_id={first!r}（如 seq={declared[first]}）"
            problems.append(
                f"非根智能体缺少 parent_id：agent={agent_id} 的事件（seq={seen[None]}）"
                + f"没有 parent_id{hint}——非根智能体必须带 parent_id"
            )
        if not is_child:
            roots.append(agent_id)
    if len(roots) > 1:
        keep = roots[0]
        for extra in roots[1:]:
            problems.append(
                f"非根智能体缺少 parent_id：日志里没有 parent_id 的智能体不止一个"
                + f"（{keep!r} 与 {extra!r}，后者首次出现在 seq={lineage.first_seen[extra]}）"
                + "——一棵树只有一个根，其余智能体必须带 parent_id"
            )
    return problems


def _check_lineage_cycles(lineage: Lineage) -> list[str]:
    """不变量 6：血缘无环——沿 ``parent_id`` 追溯必须能到达根。

    底座只查自指；``a -> b -> a`` 这类互相指向的环要在父子关系图上走一遍才能发现。
    每个环只报一次（从环上不同节点出发会走到同一个环）。
    """
    problems: list[str] = []
    reported: set[frozenset[str]] = set()
    starts = dict.fromkeys((*lineage.first_seen, *lineage.spawned))
    for start in starts:
        path: list[str] = []
        index: dict[str, int] = {}
        current: str | None = start
        while current is not None and current not in index and lineage.exists(current):
            index[current] = len(path)
            path.append(current)
            current = lineage.parent_of(current)
        if current is not None and current in index:
            cycle = path[index[current]:]
            key = frozenset(cycle)
            if key not in reported:
                reported.add(key)
                arrow = " -> ".join((*cycle, current))
                problems.append(
                    f"血缘成环：父子关系形成循环引用 {arrow}"
                    + "——沿 parent_id 追溯必须能到达根"
                )
    for child_id, event in lineage.spawned.items():
        if child_id == event.agent_id:
            problems.append(
                f"派生自指：agent_spawned（seq={event.seq}）的 child_id 与 agent_id "
                + f"都是 {child_id!r}"
            )
    return problems


def _check_depth_limits(lineage: Lineage, max_depth: int | None) -> list[str]:
    """不变量 7：深度 ≤ ``max_depth``。

    ``agent_spawned`` 记录了子的 ``depth``（在树里的深度，根为 0）与生效的
    ``max_depth``（= 子规格的 ``max_depth``，即**还能再往下派生几层**）。三者互相约束：

    * 记录的 ``depth`` 必须与按血缘链算出的深度一致；
    * 父节点的剩余额度为 0 时不能再派生（``spawn_child`` 本就会拒绝，日志里出现即是伪造）；
    * 子的 ``max_depth`` 不能超过"父剩余额度 - 1"——深度上限沿树只能收窄。
    调用方另外给出树的 ``max_depth`` 时，任何更深的出现都直接报出。
    """
    problems: list[str] = []
    for child_id, event in lineage.spawned.items():
        if event.depth < 1:
            problems.append(
                f"深度非法：agent_spawned（seq={event.seq}）记录 agent={child_id} 的 "
                + f"depth={event.depth}，但子智能体的深度至少为 1（根为 0）"
            )
        if event.max_depth < 0:
            problems.append(
                f"max_depth 非法：agent_spawned（seq={event.seq}）记录 agent={child_id} 的 "
                + f"max_depth={event.max_depth}，不能为负"
            )
        computed = lineage.depth_of(child_id)
        if computed is not None and computed != event.depth:
            chain = " -> ".join((child_id, *lineage.ancestors(child_id)))
            problems.append(
                f"深度不一致：agent_spawned（seq={event.seq}）记录 agent={child_id} 的 "
                + f"depth={event.depth}，但按血缘链 {chain} 计算是 {computed}"
            )
        parent_spawn = lineage.spawned.get(event.agent_id)
        if parent_spawn is not None:
            if parent_spawn.max_depth < 1:
                problems.append(
                    f"深度超过 max_depth：agent={child_id}（depth={event.depth}）由 "
                    + f"{event.agent_id!r} 派生，但 {event.agent_id!r} 的 "
                    + f"max_depth={parent_spawn.max_depth} 已到上限，不能再往下派生"
                    + f"（seq={event.seq}）"
                )
            elif event.max_depth > parent_spawn.max_depth - 1:
                problems.append(
                    f"深度超过 max_depth：agent={child_id} 的 max_depth={event.max_depth} "
                    + f"比父 {event.agent_id!r} 的剩余额度（{parent_spawn.max_depth}）减一还大"
                    + "——深度上限只能沿树收窄，不能放宽"
                    + f"（seq={event.seq}）"
                )
        if max_depth is not None:
            depth = computed if computed is not None else event.depth
            if depth > max_depth:
                problems.append(
                    f"深度超过 max_depth：agent={child_id} depth={depth} > "
                    + f"max_depth={max_depth}（seq={event.seq}）"
                )
    if max_depth is not None:
        for agent_id, seq in lineage.first_seen.items():
            if agent_id in lineage.spawned:
                continue
            depth = lineage.depth_of(agent_id)
            if depth is not None and depth > max_depth:
                problems.append(
                    f"深度超过 max_depth：agent={agent_id} depth={depth} > "
                    + f"max_depth={max_depth}（seq={seq}）"
                )
    return problems


def _check_turn_nesting(events: Sequence[LogEvent], lineage: Lineage) -> list[str]:
    """不变量 8：子 turn 必须嵌在父 turn 内。

    子智能体只能由父的循环带着跑（``delegate`` 在父的工具调用里执行子的 ``run_agent``），
    所以子的 turn 开始时一定有祖先的 turn 正开着，祖先的 turn 也一定在子的 turn 收尾
    之后才收尾。两种破坏都要报：

    * 子 turn 开始时没有任何祖先的 turn 处于打开状态（子在外面单独跑过）；
    * 祖先的 turn 在子的 turn 结束之前就收尾了（交叉收尾）。

    用一个"当前打开的 turn"栈按日志顺序扫一遍即可，不必两两比较。
    """
    problems: list[str] = []
    stack: list[_OpenTurn] = []
    for event in events:
        if isinstance(event, TurnStartedEvent):
            owner = event.agent_id
            ancestors = lineage.ancestors(owner)
            if ancestors:
                allowed = set(ancestors)
                enclosing = next(
                    (turn for turn in reversed(stack) if turn.agent_id in allowed), None
                )
                if enclosing is None:
                    problems.append(
                        f"子 turn 没有嵌在父 turn 内：agent={owner} 的 turn "
                        + f"{event.turn_id!r}（seq={event.seq}）开始时，父智能体 "
                        + f"{ancestors[0]!r} 及其祖先没有打开的 turn"
                    )
            stack.append(_OpenTurn(owner, event.turn_id, event.seq))
        elif isinstance(event, TurnFinishedEvent):
            owner = event.agent_id
            idx = next(
                (
                    i
                    for i in range(len(stack) - 1, -1, -1)
                    if stack[i].agent_id == owner and stack[i].turn_id == event.turn_id
                ),
                None,
            )
            if idx is None:
                # 孤立 / turn_id 不匹配的收尾由底座的不变量 3 报告。
                continue
            nested = [
                turn for turn in stack[idx + 1:] if owner in lineage.ancestors(turn.agent_id)
            ]
            if nested:
                inner = nested[0]
                problems.append(
                    f"turn 交叉收尾：agent={owner} 的 turn {event.turn_id!r}（seq={event.seq}）"
                    + f"在子智能体 agent={inner.agent_id} 的 turn {inner.turn_id!r}"
                    + f"（seq={inner.seq} 开始）结束之前就收尾了——子 turn 必须完整嵌在父 turn 内"
                )
            del stack[idx]
    return problems
