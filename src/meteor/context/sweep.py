"""清扫：租金累积与买断判定（ADR-0014 决定 2）。

**标记廉价、清扫昂贵**——标记只追加事件（M4-2），清扫才在投影时跳过内容。
清扫**不改写日志**：原始事件永远在，只是这一次请求不带上它们。

## 租还是买

死掉的 token 每次调用都要付缓存读取的"**租金**"；清扫要付一次重算的"**买断费**"。
LazySweep：**租金累积到等于买断价时才清扫**（7215 个会话实测离最优最多差 6.8%，
而手调固定阈值最多差 13.5%）。

关键细节：**买断费不是被扫内容自己的 token，而是它之后所有内容的 token**——
改写历史中段，它之后的一切都要重算（ADR-0014 引用的 2612.28038）。
所以越靠前的条目越不该扫，这是正确的行为。

## 两种触发方式（M4-3 实验要对比的）

* ``lazy_sweep``：框架按租金 vs 买断自动决定扫不扫、扫什么；
* ``model_self``：框架只提供能力，模型自己决定何时清、清什么
  （调 ``sweep_context`` 工具点名要清的工具结果）。

实验只决定**默认用哪种**，两种都必须实现。

## 状态从日志重算

租金**不放内存**——恢复会话后必须还在。``project_rent()`` 从日志重算，
这是唯一符合原则 2（日志是唯一事实来源）的做法。

## 三条不能违反的纪律

1. **决策只依赖日志内容**：不依赖当前时间、随机数或调用顺序。同一份日志算两次，
   结论必须相同——否则前缀缓存全废（M2 的往返等价测试会抓到）；
2. **只扫被标记的内容**：清扫只跳过标记指向的**工具结果**；它配对的提议由装配器
   按 ``tool_call_id`` 过滤（见 ``assembler.py``），**不会连带清掉同一批里没被标记的结果**；
3. **暂停必须落日志**：活锁命中后的暂停状态不能只放内存（见 ``livelock.py``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from meteor.context.log import EventLog
from meteor.types import (
    AssistantMessageEvent,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    LogEvent,
    SweepRequestedEvent,
    ToolCallBlock,
    ToolResultEvent,
)

__all__ = [
    "SweepTrigger",
    "DEFAULT_CACHE_READ_RATIO",
    "RentEntry",
    "RentLedger",
    "SweepDecision",
    "project_rent",
    "should_sweep",
    "swept_seqs_from",
    "sweepable_seqs",
    "pending_model_requests",
    "plan_sweep",
    "sweep_context",
]

#: 清扫触发方式（2×2 实验的第一个变量）。
SweepTrigger = Literal["lazy_sweep", "model_self"]

#: 缓存读取单价 : 重算单价 的默认比值（**拍出来的，待实测调整**）。
#: 含义：缓存读取比重新计算便宜 10 倍——所以租金要付满 10 次才抵得上一次买断。
DEFAULT_CACHE_READ_RATIO = 10.0

#: 标记优先级（ADR-0014 决定 3）：已被取代的 > 过期的 > 重复的 > 相似的。
#: ``explicit`` 是模型显式标记（M4-4 的模型自管），排在最后——
#: 模型自己点名的条目只按它的意愿处理，不参与框架的优先级竞争。
_MARK_PRIORITY: dict[str, int] = {
    "superseded": 0,
    "stale": 1,
    "duplicate": 2,
    "similar": 3,
    "explicit": 4,
}


def _estimate_tokens(text: str) -> int:
    """粗略估算 token（4 字符 1 token）。**只是估算**，不用于计费决策。

    **空文本就是 0**，不抬成 1：零租金必须能真的为零——
    ``RentLedger.should_sweep`` 靠 ``tokens <= 0`` 挡住"零成本却被无条件清扫"的目标，
    抬成 1 那道门就形同虚设（实测踩过）。
    """
    return len(text) // 4


@dataclass(frozen=True)
class RentEntry:
    """一条被标记内容的租金账。"""

    target_seq: int
    #: 被标记内容自身的 token 估算（每次调用都要为它付缓存读取）。
    tokens: int
    #: 标记之后发生了多少次模型调用（租金按它累积）。
    calls_since_marked: int
    #: 被标记内容**之后**所有内容的 token 估算——买断要重算的就是这一段。
    tokens_after: int

    def rent(self, cache_read_unit: float = 1.0) -> float:
        """累计租金 = 调用次数 × 自身 token × 缓存读取单价。"""
        return self.calls_since_marked * self.tokens * cache_read_unit

    def buyout(self, recompute_unit: float = 1.0) -> float:
        """买断费 = 之后所有内容的 token × 重算单价。

        **不是自身 token**——改写中段会让它之后的一切失效。
        """
        return self.tokens_after * recompute_unit


@dataclass
class RentLedger:
    """全部被标记内容的租金账（可从日志重算）。"""

    entries: dict[int, RentEntry] = field(default_factory=dict)
    #: 缓存读取单价（相对值）。
    cache_read_unit: float = 1.0
    #: 重算单价（相对值）= ``cache_read_unit * ratio``。
    recompute_unit: float = DEFAULT_CACHE_READ_RATIO

    def should_sweep(self, target_seq: int) -> bool:
        """累计租金 ≥ 买断费才扫。

        **零租金不算"付满"**：目标自身没有内容（``tokens == 0``）时租金恒为 0，
        而它之后若也没有内容，买断费也是 0——``0 >= 0`` 恒真，会让任何指向它的
        标记被**立刻**扫掉。实测踩过这个坑：一条孤儿工具结果（没有配对提议）
        之后什么都没有，于是被无条件清扫。

        真正该扫的东西至少有内容：``tokens > 0``。
        """
        entry = self.entries.get(target_seq)
        if entry is None or entry.tokens <= 0:
            return False
        return entry.rent(self.cache_read_unit) >= entry.buyout(self.recompute_unit)

    def sweepable(self) -> tuple[int, ...]:
        """当前该扫的序号（按 target_seq 升序）。"""
        return tuple(seq for seq in sorted(self.entries) if self.should_sweep(seq))

    def describe(self) -> str:
        parts: list[str] = []
        for seq in sorted(self.entries):
            entry = self.entries[seq]
            state = "该扫" if self.should_sweep(seq) else "不扫"
            parts.append(
                f"seq={seq} 租金={entry.rent(self.cache_read_unit):.0f}"
                + f" 买断={entry.buyout(self.recompute_unit):.0f} {state}"
            )
        return "；".join(parts) or "（无标记）"


@dataclass(frozen=True)
class SweepDecision:
    """一次"现在扫不扫、扫什么"的判定结果（纯数据，不写日志）。"""

    #: 这次真正被扫掉的事件序号（**只含被标记的工具结果**；
    #: 配对的提议由装配器按 ``tool_call_id`` 过滤，不在这里）。
    swept_seqs: tuple[int, ...]
    #: 这次**保留**的标记目标（租金还没付够的）。
    kept_seqs: tuple[int, ...]
    #: 涉及的路径（按首次出现顺序去重）。
    paths: tuple[Path, ...]
    #: 为什么现在扫（写进摘要事件，日志里能回答"为什么"）。
    reason: str
    #: 估算省下的 token（4 字符 1 token，**只是估算**）。
    saved_tokens_estimate: int
    #: 触发者：框架按租金自动扫，还是模型自己要求扫。
    trigger: SweepTrigger = "lazy_sweep"

    @property
    def is_empty(self) -> bool:
        return not self.swept_seqs


def project_rent(
    log: EventLog,
    agent_id: str,
    *,
    cache_read_ratio: float = DEFAULT_CACHE_READ_RATIO,
) -> RentLedger:
    """从日志重算租金账（**不放内存**，恢复会话后一致）。

    Args:
        log: 事件日志（只读）。
        agent_id: 只算这个智能体的。
        cache_read_ratio: 重算单价 / 缓存读取单价 的比值。
    """
    return _project_rent_from_events(
        log.events_for(agent_id), cache_read_ratio=cache_read_ratio
    )


def _project_rent_from_events(
    events: tuple[LogEvent, ...], *, cache_read_ratio: float
) -> RentLedger:
    if cache_read_ratio <= 0:
        raise ValueError(
            "cache_read_ratio 必须大于 0（缓存读取与重算单价的比值），"
            + f"实际为 {cache_read_ratio}"
        )
    ledger = RentLedger(cache_read_unit=1.0, recompute_unit=cache_read_ratio)

    # 已被清扫过的不再算租金——它们已经不进请求了。
    already_swept = swept_seqs_from(events)

    # 同一个目标可能被标多次（规则 + 模型显式）：取**最早**的那条标记事件，
    # 因为内容从那时起就被记为"不再需要"，租金从标记之后开始累积。
    marks: dict[int, ContextMarkedEvent] = {}
    for event in events:
        if not isinstance(event, ContextMarkedEvent):
            continue
        if event.target_seq in already_swept:
            continue
        existing = marks.get(event.target_seq)
        if existing is None or event.seq < existing.seq:
            marks[event.target_seq] = event
    if not marks:
        return ledger

    # 每个 seq 的 token 估算（按事件类型取文本长度）。
    tokens_by_seq: dict[int, int] = {event.seq: _tokens_of(event) for event in events}

    for target_seq, mark in marks.items():
        # **标记之后的调用次数**（不是目标事件之后）：标记之前模型还没被告知
        # "这段内容不再需要"，那些调用不该收租金；标记落账后，每次模型调用
        # 都要为这段死内容付缓存读取成本。
        calls_since = sum(
            1
            for e in events
            if isinstance(e, AssistantMessageEvent) and e.seq > mark.seq
        )
        ledger.entries[target_seq] = RentEntry(
            target_seq=target_seq,
            tokens=tokens_by_seq.get(target_seq, 0),
            calls_since_marked=calls_since,
            tokens_after=sum(
                tokens for seq, tokens in tokens_by_seq.items() if seq > target_seq
            ),
        )
    return ledger


def should_sweep(ledger: RentLedger, target_seq: int) -> bool:
    """累计租金 ≥ 买断费才扫（模块级便捷函数）。"""
    return ledger.should_sweep(target_seq)


def swept_seqs_from(events: tuple[LogEvent, ...]) -> frozenset[int]:
    """从日志里读出"已被清扫"的序号集合。

    **清扫是幂等的**：摘要事件是追加的，投影时读它就知道哪些该跳过。
    """
    swept: set[int] = set()
    for event in events:
        if isinstance(event, CompactionSummaryEvent):
            swept.update(event.swept_seqs)
    return frozenset(swept)


def _marked_targets(events: tuple[LogEvent, ...]) -> dict[int, ContextMarkedEvent]:
    """标记目标 → 标记事件（同一目标被标多次时保留优先级最高的那条）。"""
    chosen: dict[int, ContextMarkedEvent] = {}
    for event in events:
        if not isinstance(event, ContextMarkedEvent):
            continue
        existing = chosen.get(event.target_seq)
        if existing is None or _MARK_PRIORITY.get(event.kind, 9) < _MARK_PRIORITY.get(
            existing.kind, 9
        ):
            chosen[event.target_seq] = event
    return chosen


def sweepable_seqs(
    events: tuple[LogEvent, ...], *, cache_read_ratio: float = DEFAULT_CACHE_READ_RATIO
) -> tuple[int, ...]:
    """按租金判定"现在该扫哪些标记目标"（已扫的不算）。

    返回值按优先级排序（ADR-0014 决定 3）；同一优先级内先扫**靠后**的——
    买断费是"它之后的内容"，越靠后越便宜。

    **只认真实存在的工具结果**：标记指向不存在的事件、或指向非工具结果
    （用户消息、摘要、审计数据……）时一律不扫——投影器只跳工具结果，
    扫别的东西只会让摘要撒谎（写着"已清掉"、请求里却还在）。
    """
    already_swept = swept_seqs_from(events)
    results = _result_seqs(events)
    ledger = _project_rent_from_events(events, cache_read_ratio=cache_read_ratio)
    candidates: list[tuple[int, int, int]] = []
    for target, mark in _marked_targets(events).items():
        if target in already_swept or target not in results:
            continue
        if not ledger.should_sweep(target):
            continue
        candidates.append((_MARK_PRIORITY.get(mark.kind, 9), -target, target))
    candidates.sort()
    return tuple(target for _prio, _neg, target in candidates)


def pending_model_requests(events: tuple[LogEvent, ...]) -> tuple[int, ...]:
    """模型请求清扫、但还没扫的序号（``model_self`` 触发用）。

    两个来源，缺一不可：

    * ``SweepRequestedEvent``——模型用 ``sweep_context`` 工具点名的条目；
    * ``source="model"`` 的标记——模型用 ``mark_context`` 标了"不再需要"，
      但还没点名清扫。

    框架的规则标记**不**参与：``model_self`` 是"模型自己管"，
    把规则标记也算进来就退化成"框架替模型管"了。
    """
    already_swept = swept_seqs_from(events)
    requested: list[int] = []
    for event in events:
        if isinstance(event, SweepRequestedEvent):
            candidates = event.requested_seqs
        elif isinstance(event, ContextMarkedEvent) and event.source == "model":
            candidates = (event.target_seq,)
        else:
            continue
        for seq in candidates:
            if seq not in already_swept and seq not in requested:
                requested.append(seq)
    return tuple(sorted(requested))


def _result_seqs(events: tuple[LogEvent, ...]) -> frozenset[int]:
    """日志里真实存在的工具结果序号（标记不能指向不存在的事件）。"""
    return frozenset(e.seq for e in events if isinstance(e, ToolResultEvent))


def _paths_of(events: tuple[LogEvent, ...], targets: tuple[int, ...]) -> tuple[Path, ...]:
    """被扫内容涉及的路径（按首次出现顺序去重）。

    两个来源都要看：

    * 规则标记会带 ``paths``；
    * **模型显式标记**的 ``paths`` 可能为空（``mark_context`` 工具只解析
      ``tool_call_id``，拿不到路径）；此时从被扫工具结果的 ``metadata["path"]``
      取——否则活锁检测对"模型自管"这一默认路径完全失明。
    """
    wanted = set(targets)
    paths: list[Path] = []
    for event in events:
        if isinstance(event, ContextMarkedEvent) and event.target_seq in wanted:
            candidates = event.paths
        elif isinstance(event, ToolResultEvent) and event.seq in wanted:
            raw = (event.result.metadata or {}).get("path")
            candidates = (raw,) if isinstance(raw, Path) else ()
        else:
            continue
        for path in candidates:
            if path not in paths:
                paths.append(path)
    return tuple(paths)


def _kept_marked_seqs(events: tuple[LogEvent, ...], swept: tuple[int, ...]) -> tuple[int, ...]:
    """仍然被标记但这次**没扫**的目标——摘要里要写明保留了什么。"""
    already = swept_seqs_from(events) | set(swept)
    return tuple(
        sorted(target for target in _marked_targets(events) if target not in already)
    )


def _saved_tokens(
    events: tuple[LogEvent, ...], result_seqs: tuple[int, ...]
) -> int:
    """估算这次清扫让请求少带多少 token（4 字符 1 token，**只是估算**）。

    **必须把配对的提议算进去**：装配器跳过一条工具结果时，会按 ``tool_call_id``
    一起丢掉它的提议（不丢就会悬空）。漏算提议会让 ``saved_tokens_estimate``
    比实际省下的少——摘要里的数字就该和投影的差一致，否则调试时会误导人。
    """
    wanted = set(result_seqs)
    call_ids = {
        event.result.tool_call_id
        for event in events
        if isinstance(event, ToolResultEvent) and event.seq in wanted
    }
    saved = sum(_tokens_of(event) for event in events if event.seq in wanted)
    # 提议可能和**未被扫**的其它调用/正文在同一条助手消息里：只能算被丢掉的
    # 那个调用块的参数；只有整条消息都被清空（没有任何保留块）时才按整条算。
    for event in events:
        if not isinstance(event, AssistantMessageEvent):
            continue
        dropped = [call for call in event.message.tool_calls if call.id in call_ids]
        if not dropped:
            continue
        kept_blocks = [
            block
            for block in event.message.content
            if not (isinstance(block, ToolCallBlock) and block.id in call_ids)
        ]
        if kept_blocks:
            saved += sum(_estimate_tokens(call.arguments_raw) for call in dropped)
        else:
            saved += _tokens_of(event)
    return saved


def plan_sweep(
    events: tuple[LogEvent, ...],
    *,
    trigger: SweepTrigger = "lazy_sweep",
    requested_seqs: tuple[int, ...] = (),
    cache_read_ratio: float = DEFAULT_CACHE_READ_RATIO,
) -> SweepDecision:
    """算出现在该扫什么（**纯函数，不写日志**）。

    Args:
        events: 该智能体的全部事件（按日志顺序）。
        trigger: ``lazy_sweep`` 按租金自动判定；``model_self`` 只扫模型点名的。
        requested_seqs: ``model_self`` 下模型显式要求清扫的序号
            （缺省取 ``pending_model_requests(events)``）。
        cache_read_ratio: 重算单价 / 缓存读取单价。

    Returns:
        ``SweepDecision``。``is_empty`` 为真表示这次不扫。
    """
    already_swept = swept_seqs_from(events)
    existing_results = _result_seqs(events)

    if trigger == "model_self":
        requested = requested_seqs or pending_model_requests(events)
        # 只兑现"真实存在的工具结果"——模型可能记错序号，
        # 扫一个不存在的东西只会让摘要事件撒谎。
        targets = tuple(
            seq
            for seq in requested
            if seq not in already_swept and seq in existing_results
        )
        if not targets:
            return SweepDecision((), (), (), "模型没有点名要清扫的条目", 0, trigger)
        swept = tuple(sorted(targets))
        reasons = _model_reasons(events, swept)
        return SweepDecision(
            swept_seqs=swept,
            kept_seqs=_kept_marked_seqs(events, swept),
            paths=_paths_of(events, swept),
            reason=f"模型显式要求清扫 {len(swept)} 条（model_self）：{reasons}",
            saved_tokens_estimate=_saved_tokens(events, swept),
            trigger=trigger,
        )

    targets = sweepable_seqs(events, cache_read_ratio=cache_read_ratio)
    if not targets:
        return SweepDecision((), (), (), "没有标记达到买断价", 0, trigger)

    swept = tuple(sorted(targets))
    return SweepDecision(
        swept_seqs=swept,
        kept_seqs=_kept_marked_seqs(events, swept),
        paths=_paths_of(events, targets),
        reason=_lazy_reason(events, targets, cache_read_ratio=cache_read_ratio),
        saved_tokens_estimate=_saved_tokens(events, swept),
        trigger=trigger,
    )


def _model_reasons(events: tuple[LogEvent, ...], targets: tuple[int, ...]) -> str:
    """把模型自己写的理由带进摘要（"为什么现在扫"要能回答）。"""
    wanted = set(targets)
    parts: list[str] = []
    for event in events:
        if isinstance(event, SweepRequestedEvent):
            hit = [seq for seq in event.requested_seqs if seq in wanted]
            if hit and event.reason:
                parts.append(f"seq={'、'.join(str(s) for s in hit)}：{event.reason}")
    if parts:
        return "；".join(parts)
    for event in events:
        if (
            isinstance(event, ContextMarkedEvent)
            and event.source == "model"
            and event.target_seq in wanted
        ):
            parts.append(f"seq={event.target_seq}：{event.reason}")
    return "；".join(parts) or "（模型未说明理由）"


def _lazy_reason(
    events: tuple[LogEvent, ...], targets: tuple[int, ...], *, cache_read_ratio: float
) -> str:
    """把"为什么现在扫"写成人能读的理由（带租金与买断的具体数字）。"""
    ledger = _project_rent_from_events(events, cache_read_ratio=cache_read_ratio)
    marked = _marked_targets(events)
    parts: list[str] = []
    for target in targets:
        entry = ledger.entries.get(target)
        kind = marked[target].kind if target in marked else "未知"
        if entry is None:
            parts.append(f"seq={target}（{kind}）")
            continue
        parts.append(
            f"seq={target}（{kind}）租金 {entry.rent(ledger.cache_read_unit):.0f}"
            + f" ≥ 买断 {entry.buyout(ledger.recompute_unit):.0f}"
        )
    joined = "；".join(parts)
    return (
        f"累计租金达到买断价，共 {len(targets)} 条：{joined}"
        f"（缓存读取:重算 = 1:{cache_read_ratio:g}，估价待实测调整）"
    )


def sweep_context(
    log: EventLog,
    agent_id: str,
    *,
    trigger: SweepTrigger = "lazy_sweep",
    requested_seqs: tuple[int, ...] = (),
    cache_read_ratio: float = DEFAULT_CACHE_READ_RATIO,
    parent_id: str | None = None,
) -> tuple[SweepDecision, CompactionSummaryEvent | None]:
    """执行一次清扫：算账 → 追加一条 ``CompactionSummaryEvent``（不改写历史）。

    **清扫只追加事件**：被扫的内容仍在日志里，只是投影时被跳过。

    暂停期间（活锁命中）直接返回空判定——见 ``livelock.is_paused``。

    Returns:
        ``(判定结果, 追加的摘要事件)``；不扫时摘要事件为 ``None``。
    """
    from meteor.context.livelock import is_paused  # 延迟导入：livelock 不需要 sweep

    events = log.events_for(agent_id)
    if is_paused(events):
        return (
            SweepDecision((), (), (), "清扫已暂停（活锁命中，等本轮结束）", 0, trigger),
            None,
        )

    decision = plan_sweep(
        events,
        trigger=trigger,
        requested_seqs=requested_seqs,
        cache_read_ratio=cache_read_ratio,
    )
    if decision.is_empty:
        return decision, None

    summary = log.append(
        CompactionSummaryEvent(
            agent_id=agent_id,
            parent_id=parent_id,
            swept_seqs=decision.swept_seqs,
            kept_seqs=decision.kept_seqs,
            paths=decision.paths,
            reason=decision.reason,
            saved_tokens_estimate=decision.saved_tokens_estimate,
        )
    )
    return decision, summary


def _tokens_of(event: LogEvent) -> int:
    """估算一条事件贡献的 token（用于租金与买断的相对比较）。

    助手消息要把**工具调用参数**算进去：提议的 JSON 原文真实地占着请求的位置，
    漏算会低估买断价——于是清扫会偏早，丢信息的风险变大。
    """
    if isinstance(event, ToolResultEvent):
        return _estimate_tokens(event.result.content)
    if isinstance(event, AssistantMessageEvent):
        message = event.message
        text = message.text + message.reasoning
        for call in message.tool_calls:
            text += call.arguments_raw
        return _estimate_tokens(text)
    return 0
