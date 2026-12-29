"""预算账本与价目表：轮数、token、成本三维度，**状态从日志重算**（M5-5 / ADR-0019）。

循环里不再放预算判定——``check_stop()`` 统一从日志投影账本再对照 ``Budget``：

* ``max_steps``：**每轮**步数上限（既有契约，由调用方传入本轮 ``turn_steps``）；
* ``max_tokens`` / ``max_cost``：**会话累计**（从本智能体的 ``AssistantMessageEvent`` 重算）；
* ``consecutive_truncations``：连续 ``finish_reason == "length"`` 达到阈值即熔断
  （阈值 3 **是拍的，待实测调整**）。

三条纪律：

1. **纯函数、不看时间/随机数**：同一份日志重放出的账本逐项相同（与 M4 租金同源）；
2. **不放内存**：恢复会话、分叉之后账本依然算得出来；
3. **无价目表不硬算钱**：``PriceTable`` 缺任一项时 ``cost_of`` 返回 ``None``，
   ``max_cost`` 自然不触发——单价由用户配置（每百万 token），不是内置价目表。

成本四档互不重叠（**口径核实，见 ``cost_of``**）：
普通未缓存输入 / 缓存读取 / 缓存创建 / 输出。
``Usage.uncached_tokens`` 是 ``prompt_tokens - cached_tokens``，**包含**
``cache_creation_tokens``；计价时把缓存创建从它里面扣出来，否则同一批 token 会被算两遍。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, cast

from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Budget,
    BudgetExhaustedEvent,
    BudgetLimit,
    LogEvent,
    PriceTable,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    TurnStartedEvent,
    Usage,
)

__all__ = [
    "DEFAULT_TRUNCATION_THRESHOLD",
    "BUDGET_STOP_TOOL_MESSAGE",
    "PriceTable",
    "BudgetLedger",
    "BudgetStop",
    "cost_of",
    "project_budget",
    "project_tree_budget",
    "tree_stop_detail",
    "count_consecutive_truncations",
    "last_assistant_text",
    "stop_reason",
    "check_stop",
    "check_stop_detail",
    "tree_budget_of",
    "finish_budget_stop",
    "record_budget_exhausted",
]

#: 连续截断熔断阈值（**拍的，待实测调整**）。
DEFAULT_TRUNCATION_THRESHOLD = 3

_MILLION = 1_000_000.0


class _BudgetLog(Protocol):
    """``project_budget`` 只需要日志的读接口（不导入 ``context/``，保持只依赖 ``types.py``）。

    ``all_events`` 供树级投影（M7-4）用：子树成员要从整份日志里的
    ``AgentSpawnedEvent`` 认出来。
    """

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]: ...

    def all_events(self) -> tuple[LogEvent, ...]: ...


def _agent_events(
    agent: _BudgetAgent, events: Iterable[LogEvent] | _BudgetLog
) -> tuple[LogEvent, ...]:
    """取该智能体的事件；``events`` 既可以是事件序列，也可以是整个日志对象。"""
    events_for = getattr(events, "events_for", None)
    if callable(events_for):
        raw = cast("_BudgetLog", events).events_for(agent.id)
        return tuple(event for event in raw if event.agent_id == agent.id)
    sequence = cast("Iterable[LogEvent]", events)
    return tuple(event for event in sequence if event.agent_id == agent.id)


class _BudgetAgent(Protocol):
    """``check_stop`` 只读智能体的身份、规格、日志与记账能力，避免循环层循环依赖。"""

    id: str
    parent_id: str | None
    spec: AgentSpec

    @property
    def log(self) -> _BudgetLog: ...

    def record(self, event: LogEvent) -> object: ...


def cost_of(usage: Usage, prices: PriceTable | None) -> float | None:
    """按缓存拆分分别计价（元）。

    **口径**：``Usage.uncached_tokens`` = ``prompt_tokens - cached_tokens``，
    其中**包含** ``cache_creation_tokens``（新写入缓存的 token 同样未命中）。
    四档分别计价时把缓存创建扣出来，避免同一批 token 同时按普通输入与缓存写入计费：

    * 普通未缓存输入 = ``max(0, uncached_tokens - cache_creation_tokens)``
    * 缓存读取 = ``cached_tokens``
    * 缓存创建 = ``cache_creation_tokens``
    * 输出 = ``completion_tokens``

    无价目表或缺任一价项返回 ``None``（不硬算钱）。
    """
    if prices is None:
        return None
    p_input = prices.input_per_million
    p_cached = prices.cached_per_million
    p_creation = prices.cache_creation_per_million
    p_output = prices.output_per_million
    if p_input is None or p_cached is None or p_creation is None or p_output is None:
        return None

    creation = max(0, usage.cache_creation_tokens)
    cached = max(0, usage.cached_tokens)
    plain_uncached = max(0, usage.uncached_tokens - creation)
    output = max(0, usage.completion_tokens)
    total = (
        plain_uncached * p_input
        + cached * p_cached
        + creation * p_creation
        + output * p_output
    ) / _MILLION
    return float(total)


@dataclass(frozen=True)
class BudgetLedger:
    """从日志重算出的预算账本（纯数据，不放内存）。"""

    steps: int = 0
    usage: Usage = field(default_factory=Usage)
    cost: float | None = None

    @property
    def tokens(self) -> int:
        """累计 token 总数（``usage.total_tokens`` 的简写）。"""
        return self.usage.total_tokens


def _sum_usage(events: Iterable[LogEvent]) -> Usage:
    """累计一段事件里所有 ``AssistantMessageEvent.usage``。"""
    usage = Usage()
    for event in events:
        if isinstance(event, AssistantMessageEvent):
            usage = usage + event.usage
    return usage


def _usage_delta(new: Usage, old: Usage) -> Usage:
    """两个累计用量的差（逐字段不小于 0）。"""
    return Usage(
        prompt_tokens=max(0, new.prompt_tokens - old.prompt_tokens),
        completion_tokens=max(0, new.completion_tokens - old.completion_tokens),
        total_tokens=max(0, new.total_tokens - old.total_tokens),
        cached_tokens=max(0, new.cached_tokens - old.cached_tokens),
        cache_creation_tokens=max(0, new.cache_creation_tokens - old.cache_creation_tokens),
    )


def _project_from_events(
    events: Iterable[LogEvent], *, prices: PriceTable | None
) -> BudgetLedger:
    steps = 0
    usage = Usage()
    for event in events:
        if isinstance(event, AssistantMessageEvent):
            steps += 1
            usage = usage + event.usage
    return BudgetLedger(steps=steps, usage=usage, cost=cost_of(usage, prices))


def project_budget(
    log: _BudgetLog,
    agent_id: str,
    *,
    prices: PriceTable | None = None,
) -> BudgetLedger:
    """从日志重算已用账本：步数（``AssistantMessageEvent`` 计数）、token、成本。

    纯函数：只依赖该智能体的日志事件，不看时间、不看随机数。
    """
    return _project_from_events(log.events_for(agent_id), prices=prices)


# --------------------------------------------------------------------------- #
# 树级预算投影（M7-4 / ADR-0023）
# --------------------------------------------------------------------------- #


def _agent_child_ids(events: Iterable[LogEvent], agent_id: str) -> tuple[str, ...]:
    """该智能体派生的全部直接子节点（从日志里的 ``AgentSpawnedEvent`` 读）。"""
    from meteor.types import AgentSpawnedEvent

    children: list[str] = []
    for event in events:
        if (
            isinstance(event, AgentSpawnedEvent)
            and event.agent_id == agent_id
            and event.child_id not in children
        ):
            children.append(event.child_id)
    return tuple(children)


def project_tree_budget(
    log: _BudgetLog,
    agent_id: str,
    *,
    prices: PriceTable | None = None,
) -> BudgetLedger:
    """树级累计账本：``agent_id`` 自己 + **全部后代**的用量合计（M7-4）。

    子树怎么认出来的：从日志里的 ``AgentSpawnedEvent``（记在父的事件流上，
    ``agent_id``=父、``child_id``=子）逐层往下展开。**纯函数、只看日志**——
    不依赖句柄树（恢复 / 分叉后的日志一样能算）。

    树级总量 = 根（或任一节点）的子树累计；每节点上限仍是各节点自己的
    ``spec.budget``（由 ``check_stop_detail`` 判定）。
    """
    all_events = log.all_events()
    members = [agent_id]
    index = 0
    while index < len(members):
        current = members[index]
        for child_id in _agent_child_ids(all_events, current):
            if child_id not in members:
                members.append(child_id)
        index += 1
    members_set = set(members)
    scoped: list[LogEvent] = []
    for event in all_events:
        if event.agent_id in members_set:
            scoped.append(event)
    return _project_from_events(scoped, prices=prices)


def tree_stop_detail(
    log: _BudgetLog,
    agent_id: str,
    *,
    tree_budget: Budget,
    prices: PriceTable | None = None,
) -> BudgetStop | None:
    """树级预算判定（M7-4）：``tree_budget`` 的 ``max_tokens`` / ``max_cost`` 与
    该节点的**子树累计**（``project_tree_budget``）比较。

    **不看 ``max_steps``**——那永远是每节点、每轮的上限（子树累计步数没有意义）。
    返回 ``BudgetStop(limit="tree_max_tokens" / "tree_max_cost", ...)``，或 ``None``。
    """
    ledger = project_tree_budget(log, agent_id, prices=prices)
    max_tokens = tree_budget.max_tokens
    if max_tokens is not None and ledger.usage.total_tokens >= max_tokens:
        return BudgetStop(
            limit="tree_max_tokens",
            used=ledger.usage.total_tokens,
            limit_value=max_tokens,
        )
    max_cost = tree_budget.max_cost
    if max_cost is not None and ledger.cost is not None and ledger.cost >= max_cost:
        return BudgetStop(
            limit="tree_max_cost",
            used=_cost_fen(ledger.cost),
            limit_value=_cost_fen(max_cost),
        )
    return None


def count_consecutive_truncations(events: Iterable[LogEvent]) -> int:
    """从事件序列算**本轮末尾连续** ``finish_reason == "length"`` 的助手回复数。

    计数只从**最后一条 ``TurnStartedEvent`` 之后**算起（新的一轮重新计数，
    否则上一轮熔断后新轮永远起不来）；中间任意一次非 ``length`` 的助手回复都会把
    计数清零（``ToolResultEvent`` 等非助手事件不打断连续）。
    """
    count = 0
    for event in _turn_events(events):
        if isinstance(event, AssistantMessageEvent):
            count = count + 1 if event.finish_reason == "length" else 0
    return count


@dataclass(frozen=True)
class BudgetStop:
    """一次预算触顶的判定结果（供写 ``BudgetExhaustedEvent`` 与收尾）。"""

    limit: BudgetLimit
    used: int
    #: 成本维度按「分」（元 × 100 取整）记整数，其余维度为实际计数。
    limit_value: int


def _cost_fen(cost: float) -> int:
    """元 → 分（整数），避免浮点日志难看。"""
    return int(round(max(0.0, cost) * 100))


def _stop_detail(
    ledger: BudgetLedger,
    budget: Budget,
    *,
    turn_steps: int | None = None,
    consecutive_truncations: int = 0,
    truncation_threshold: int = DEFAULT_TRUNCATION_THRESHOLD,
    allow_max_steps: bool = True,
) -> BudgetStop | None:
    if truncation_threshold < 1:
        raise ValueError(f"truncation_threshold 必须 >= 1，实际为 {truncation_threshold}")

    steps = ledger.steps if turn_steps is None else turn_steps
    if allow_max_steps and steps >= budget.max_steps:
        return BudgetStop(limit="max_steps", used=steps, limit_value=budget.max_steps)

    max_tokens = budget.max_tokens
    if max_tokens is not None and ledger.usage.total_tokens >= max_tokens:
        return BudgetStop(
            limit="max_tokens",
            used=ledger.usage.total_tokens,
            limit_value=max_tokens,
        )

    max_cost = budget.max_cost
    if max_cost is not None and ledger.cost is not None and ledger.cost >= max_cost:
        return BudgetStop(
            limit="max_cost",
            used=_cost_fen(ledger.cost),
            limit_value=_cost_fen(max_cost),
        )

    if consecutive_truncations >= truncation_threshold:
        return BudgetStop(
            limit="consecutive_truncations",
            used=consecutive_truncations,
            limit_value=truncation_threshold,
        )
    return None


def stop_reason(
    ledger: BudgetLedger,
    budget: Budget,
    *,
    turn_steps: int | None = None,
    consecutive_truncations: int = 0,
    truncation_threshold: int = DEFAULT_TRUNCATION_THRESHOLD,
) -> BudgetLimit | None:
    """判定是否触顶：返回 ``max_steps`` / ``max_tokens`` / ``max_cost`` /
    ``consecutive_truncations`` 或 ``None``（纯函数、确定性）。

    ``turn_steps`` 缺省用 ``ledger.steps``；``max_steps`` 是**每轮**上限，
    循环里应传入本轮已走步数，而 ``max_tokens`` / ``max_cost`` 始终看会话累计账本。
    """
    stop = _stop_detail(
        ledger,
        budget,
        turn_steps=turn_steps,
        consecutive_truncations=consecutive_truncations,
        truncation_threshold=truncation_threshold,
    )
    return None if stop is None else stop.limit


def _last_assistant(events: Iterable[LogEvent]) -> AssistantMessageEvent | None:
    found: AssistantMessageEvent | None = None
    for event in events:
        if isinstance(event, AssistantMessageEvent):
            found = event
    return found


def _turn_events(events: Iterable[LogEvent]) -> list[LogEvent]:
    """只保留**最后一条 ``TurnStartedEvent`` 之后**的事件（本轮）。"""
    ordered = list(events)
    start = 0
    for index, event in enumerate(ordered):
        if isinstance(event, TurnStartedEvent):
            start = index + 1
    return ordered[start:]


def last_assistant_text(events: Iterable[LogEvent]) -> str:
    """**本轮**最后一条助手回复的正文（预算触顶时用来保留已产出文本）。

    纯函数：预算停止时 ``RunResult.text`` 不再一律为空串，而是模型本轮最后说出的内容；
    本轮还没产出助手回复时返回空串（不把上一轮的文本张冠李戴）。
    """
    for event in reversed(_turn_events(events)):
        if isinstance(event, AssistantMessageEvent):
            return event.message.text
    return ""


def _has_pending_tool_calls(
    events: tuple[LogEvent, ...], assistant: AssistantMessageEvent | None
) -> bool:
    """最后一条助手回复里的工具调用是否还有未配对的 ``ToolResultEvent``。"""
    if assistant is None or not assistant.message.tool_calls:
        return False
    resolved = {
        event.result.tool_call_id
        for event in events
        if isinstance(event, ToolResultEvent) and event.seq > assistant.seq
    }
    return any(call.id not in resolved for call in assistant.message.tool_calls)


def check_stop_detail(
    agent: _BudgetAgent,
    turn_steps: int,
    turn_usage: Usage,
    events: Iterable[LogEvent] | _BudgetLog,
    prices: PriceTable | None,
    pending: bool = False,
) -> BudgetStop | None:
    """循环用的统一预算判定（含用于写事件的 ``used`` / ``limit_value``）。

    ``pending``：inbox 里还有待处理消息（转向 / 子智能体返回）——循环会因此再跑一步，
    这一步同样受 ``max_steps`` 约束（否则一条迟到的转向消息就能绕过步数上限）。

    * ``max_steps``：每轮（``turn_steps``）——只在**还需要继续下一步**时触发
      （最后一条助手回复带工具调用或被截断）；模型恰好用满最后一步并正常答完，
      不算 ``max_steps``；
    * ``max_tokens`` / ``max_cost``：会话累计（本智能体的 ``events`` 投影）；
    * ``consecutive_truncations``：连续截断计数（纯函数从日志算，不存循环状态）。

    ``events`` 可传整个日志或该智能体的事件（内部按 ``agent.id`` 过滤）；
    ``turn_usage`` 用于在调用方传入的事件快照还没包含当前步时兜底。
    """
    agent_events = _agent_events(agent, events)
    turn_events = _turn_events(agent_events)
    ledger = _project_from_events(agent_events, prices=prices)
    recorded_turn_usage = _sum_usage(turn_events)
    delta = _usage_delta(turn_usage, recorded_turn_usage)
    if any(
        (
            delta.prompt_tokens,
            delta.completion_tokens,
            delta.total_tokens,
            delta.cached_tokens,
            delta.cache_creation_tokens,
        )
    ):
        # 调用方传入的事件快照还没包含当前步时，只把"本轮尚未落账的差额"补进会话账本；
        # 正常循环里当前助手事件已先记账，差额为 0，不会改动账本。
        usage = ledger.usage + delta
        ledger = replace(ledger, usage=usage, cost=cost_of(usage, prices))

    last_assistant = _last_assistant(turn_events)
    pending_tools = _has_pending_tool_calls(agent_events, last_assistant)
    # max_steps 保持既有契约（每轮）：
    # * 本轮还没有助手回复（循环开头）→ 检查；
    # * 最后一条助手回复带工具调用且已配对（工具已执行完，回到循环开头）→ 检查；
    # * 工具调用尚未配对（刚落账、待执行）→ 不在这里停（工具先执行完）；
    # * 最后一条助手回复是普通文本且正常结束 → 让循环按原逻辑收尾；
    # * 最后一条助手回复被截断（finish_reason == "length"）→ 还需要下一步（纯文本截断
    #   也会继续，由连续截断熔断兜底；M5-7）。
    needs_next_step = (
        last_assistant is None
        or bool(last_assistant.message.tool_calls)
        or last_assistant.finish_reason == "length"
    )
    stop = _stop_detail(
        ledger,
        agent.spec.budget,
        turn_steps=turn_steps,
        consecutive_truncations=count_consecutive_truncations(agent_events),
        allow_max_steps=(needs_next_step and not pending_tools) or pending,
    )
    if stop is not None:
        return stop
    # M7-4 树级预算：整棵子树（本节点 + 全部后代）的累计用量与树级上限比较。
    # 每节点上限已在上面判定；这里只在**节点没超**时才看树级——节点级原因更具体。
    tree_budget = _tree_budget_of(agent)
    if tree_budget is not None:
        # 树级总量看**整棵树**（从根数），不是当前节点的子树——否则兄弟的用量
        # 和父的用量会漏算，树级上限形同虚设。
        root = _root_agent(agent)
        return tree_stop_detail(
            agent.log, root.id, tree_budget=tree_budget, prices=prices
        )
    return None


def _root_agent(agent: Any) -> Any:
    """沿 ``parent`` 指针走到根（没有父指针时就是自己；带环保护）。"""
    current = agent
    seen: set[int] = set()
    while True:
        parent = getattr(current, "parent", None)
        if parent is None or id(current) in seen:
            return current
        seen.add(id(current))
        current = parent


def _tree_budget_of(agent: _BudgetAgent) -> Budget | None:
    """该智能体的树级预算（M7-4）：**沿 ``parent`` 指针走到根**再取——根的显式
    ``tree_budget`` 优先；根未显式给时用根自己的 ``spec.budget`` 当树级总量
    （根 = 树的会话累计账本）。

    非根节点上的 ``tree_budget`` 只是派生时继承的副本；真正权威是根的那一份
    （否则某一子节点的预算会被误当成整棵树的上限——子比父窄时整棵树提前停）。
    """
    root = _root_agent(agent)
    explicit = getattr(root, "tree_budget", None)
    if isinstance(explicit, Budget):
        return explicit
    if root is agent and getattr(agent, "parent_id", None) is not None:
        # 孤立的非根句柄（恢复 / 分叉出的单句柄、父指针没接上）：没有树，
        # 只用节点自己的 spec.budget 判——不能把自己的预算当成整棵树的上限。
        return None
    # 根没显式给 → 根自己的 spec.budget 就是树级总量（根 = 树的会话累计账本）。
    spec = getattr(root, "spec", None)
    if spec is not None:
        return spec.budget
    return None


def tree_budget_of(agent: _BudgetAgent) -> Budget | None:
    """公开入口：该智能体的树级预算——与 ``check_stop`` 判定用**同一份口径**
    （前端预算仪表用它显示上限，免得显示一个判定端并不强制的数）。

    孤立句柄（``parent_id`` 有值但 ``parent`` 没接上）没有树，返回 ``None``。
    """
    return _tree_budget_of(agent)


def check_stop(
    agent: _BudgetAgent,
    turn_steps: int,
    turn_usage: Usage,
    events: Iterable[LogEvent] | _BudgetLog,
    prices: PriceTable | None,
) -> BudgetLimit | None:
    """统一预算判定，只返回停止原因（``max_steps`` / ``max_tokens`` / ``max_cost`` /
    ``consecutive_truncations`` / ``None``）；需要 ``used`` / ``limit_value`` 用
    ``check_stop_detail``。"""
    stop = check_stop_detail(agent, turn_steps, turn_usage, events, prices)
    return None if stop is None else stop.limit


#: 预算耗尽时尚未执行的一批工具的结果文本（零悬空 ``tool_call_id``）。
BUDGET_STOP_TOOL_MESSAGE = "错误：预算耗尽（{limit}），本批所有工具均未执行。"


def record_budget_exhausted(
    agent: _BudgetAgent,
    stop: BudgetStop,
    *,
    tool_calls: tuple[ToolCallBlock, ...] = (),
) -> None:
    """把一次预算触顶写成 ``BudgetExhaustedEvent``（只追加，不改写历史）。

    若超限发生在模型给出工具调用的那一步，这批工具不会执行；这里先按原序为
    每个 ``tool_call_id`` 补一条错误 ``ToolResultEvent``，保持"零悬空配对"不变量。
    """
    for call in tool_calls:
        agent.record(
            ToolResultEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                name=call.name,
                result=ToolResultBlock(
                    tool_call_id=call.id,
                    content=BUDGET_STOP_TOOL_MESSAGE.format(limit=stop.limit),
                    is_error=True,
                ),
            )
        )
    agent.record(
        BudgetExhaustedEvent(
            agent_id=agent.id,
            parent_id=agent.parent_id,
            limit=stop.limit,
            used=stop.used,
            limit_value=stop.limit_value,
        )
    )


def finish_budget_stop(
    agent: _BudgetAgent,
    stop: BudgetStop,
    *,
    tool_calls: tuple[ToolCallBlock, ...] = (),
) -> str:
    """收尾一次预算触顶：配对未执行工具的结果、写 ``BudgetExhaustedEvent``，
    并返回日志里最后一条助手回复的正文（保留已产出文本）。

    **树级触顶要整棵树停下**（M7-4）：``tree_max_tokens`` / ``tree_max_cost`` 时
    取消整棵树的根令牌（级联到全部后代），这样兄弟节点 / 子节点也会在下一个检查点停下。
    """
    record_budget_exhausted(agent, stop, tool_calls=tool_calls)
    if stop.limit in ("tree_max_tokens", "tree_max_cost"):
        _cancel_whole_tree(agent, stop.limit)
    return last_assistant_text(agent.log.events_for(agent.id))


def _cancel_whole_tree(agent: _BudgetAgent, reason: str) -> None:
    """取消该节点所在树的根令牌（级联到整棵树）。没有树结构时只取消自己。"""
    current: Any = agent
    seen: set[int] = set()
    while True:
        parent = getattr(current, "parent", None)
        if parent is None or id(current) in seen:
            break
        seen.add(id(current))
        current = parent
    cancel = getattr(current, "cancel", None)
    if cancel is not None and hasattr(cancel, "cancel"):
        cancel.cancel(reason)
    else:
        own = getattr(agent, "cancel", None)
        if own is not None and hasattr(own, "cancel"):
            own.cancel(reason)
