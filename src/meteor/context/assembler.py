"""确定性上下文装配器：从会话日志投影出模型请求（ADR-0002 / ADR-0008 / 原则 4）。

关键纪律：

* **确定性**：同一份日志、智能体规格与工具清单，投影两次必须得到逐字段完全相同的
  ``ModelRequest``，保证前缀稳定以命中前缀缓存；
* **只追加，不改写**：历史消息按日志顺序线性投影；
* **DeepSeek 推理块规则**（ADR-0002）：同一 turn 内多步工具调用之间保留
  ``ReasoningBlock``，跨 turn（早于最近一条 ``UserMessageEvent``）默认剥离推理块，
  兼顾推理连续性与 token 成本；
* **边界内信任**（ADR-0006）：默认系统提示只声明身份、工作区与基础原语习惯，
  不强加预设工作流或计划模式。

## 压缩在装配器里，循环只调 ``assemble()``（原则 1）

清扫决策（租金 vs 买断）与活锁检测都是**装配前的记账动作**，由
``CompactingAssembler`` 在 ``assemble()`` 里完成；``loop.py`` 一行都不用改，
也不用知道压缩存在。不想让装配器写日志时用 ``DefaultContextAssembler``（只投影）。

压缩开启后投影出的请求仍然确定：清扫只依赖日志内容（不看时间、不看随机数），
而且追加的摘要事件本身进了日志——同一份日志投影两次结果相同。

## ``cache_breakpoints``：稳定前缀的末尾（M4-7）

``ModelRequest.cache_breakpoints`` 从 M1 起就定义了、一直**无人使用**。
装配器现在在**稳定前缀的末尾**填一个断点（下标含义见 ``_stable_prefix_length``）。
断点由装配器填，循环与适配器都不感知——``loop.py`` 行数不变。

**诚实说明**：当前唯一的适配器（Chat Completions / DeepSeek）**不支持显式断点**，
读到它会静默忽略（见 ``model/chat_completions.py``）。这个字段是为将来接入
Anthropic 等显式断点厂商留的位，今天传了也没用——不假装生效。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from meteor.context.livelock import DEFAULT_WITHIN_TURNS, check_livelock
from meteor.context.log import EventLog
from meteor.context.sweep import (
    DEFAULT_CACHE_READ_RATIO,
    SweepTrigger,
    swept_seqs_from,
    sweep_context,
)
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    CompactionSummaryEvent,
    HarnessMessageEvent,
    LogEvent,
    Message,
    ModelRequest,
    SystemSection,
    ToolResultEvent,
    ToolSpec,
    UserMessageEvent,
)

__all__ = [
    "DEFAULT_IDENTITY_PROMPT",
    "ContextAssembler",
    "DefaultContextAssembler",
    "CompactingAssembler",
]

DEFAULT_IDENTITY_PROMPT = (
    "你是 Meteor，一个运行在用户本机工作区里的智能体。\n"
    "工具使用习惯：常规读取代码或文档请优先使用 read_file；"
    "运行测试、搜索、命令或自造脚本请使用 bash。"
)


class ContextAssembler(Protocol):
    """日志 → 模型请求的投影接口（解耦地图 #5）。"""

    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest: ...


class DefaultContextAssembler:
    """标准上下文投影器。

    **只投影，不写日志**：清扫与活锁检测都在 ``CompactingAssembler`` 里。
    直接用它等于"压缩机制没接线"——投影出的请求与清扫前逐字相同。
    """

    def __init__(
        self,
        *,
        base_prompt: str = DEFAULT_IDENTITY_PROMPT,
        strip_past_turn_reasoning: bool = True,
        apply_compaction: bool = True,
    ) -> None:
        self._base_prompt = base_prompt
        self._strip_past_turn_reasoning = strip_past_turn_reasoning
        self._apply_compaction = apply_compaction

    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest:
        events = log.events_for(agent_id)
        system = _build_system_sections(self._base_prompt, spec)
        entries = _project_entries(
            events,
            strip_past_turn_reasoning=self._strip_past_turn_reasoning,
            apply_compaction=self._apply_compaction,
        )
        return ModelRequest(
            system=system,
            messages=tuple(message for message, _event in entries),
            tools=tools,
            model=spec.model,
            cache_key=agent_id,
            cache_breakpoints=_cache_breakpoints(events, entries, self._apply_compaction),
        )


@dataclass
class CompactingAssembler:
    """带压缩的装配器：每次投影前先记账（标记 → 活锁检测 → 清扫），再投影。

    三步的顺序不能换：

    1. **标记**（M4-2）：``mark_context`` 只追加事件，零模型调用；
    2. **活锁检测**（M4-5）：先看模型有没有重读刚被清掉的文件——命中就发提示并暂停清扫；
    3. **清扫**（M4-4）：没暂停才扫，追加一条摘要事件。

    装配器是**唯一**的触发点，循环只调 ``assemble()``（原则 1）。
    ``log`` 是只读视图（``ForkView``）时全部记账静默跳过——分叉视图上不该写任何东西。

    **默认触发方式是 ``model_self``**（[ADR-0014](../20-design/decisions/0014-context-edit-scheduling.md)
    定稿）：框架**不替模型决定**何时清、清什么，只兑现模型自己点名的请求。
    ``lazy_sweep`` 保留为"模型忘了管时的兜底"——**不作为默认**。

    **但默认触发方式要配上上下文工具才有效**（``create_builtin_registry(context_control=True)``）：
    模型手里没有 ``mark_context`` / ``sweep_context`` 时，它想清也清不了，
    这时 ``model_self`` 等于"永不压缩"。M3 的教训是"实现超出 ADR 范围"，
    这里的教训是反过来的——**只改默认值不接线，ADR 写的结论在产品路径上就不存在**。
    """

    inner: ContextAssembler
    #: 清扫触发方式（2×2 实验的第一个变量；**ADR-0014 定稿默认"交给模型"**）。
    trigger: SweepTrigger = "model_self"
    #: 缓存读取单价 : 重算单价（M4-4 的可配置估价；**待实测调整**）。
    cache_read_ratio: float = DEFAULT_CACHE_READ_RATIO
    #: 清扫后多少个用户轮次内的重读算活锁（**拍出来的，待实测调整**）。
    within_turns: int = DEFAULT_WITHIN_TURNS
    #: 是否跑确定性标记器（关掉它就只剩模型显式标记）。
    rule_marks: bool = True

    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest:
        self.compact_if_needed(log, agent_id)
        return self.inner.assemble(log, agent_id, spec, tools)

    def compact_if_needed(
        self, log: EventLog, agent_id: str, *, parent_id: str | None = None
    ) -> None:
        """压缩检查的外提入口（M7-6）：标记 → 活锁检测 → 清扫（幂等）。

        装配器仍是**唯一**触发点（``assemble()`` 会调它）；``agent/steering.py``
        的 ``maybe_compact(agent)`` 在转向 / 子返回插入后也调它一次——同一份日志
        重复跑是幂等的，不会重复记账。``parent_id`` 缺省从该智能体的事件血缘里取
        （根为 ``None``），命令所有派生的标记 / 清扫 / 活锁事件都带正确的父指针。
        """
        if not _writable(log):
            return
        events = log.events_for(agent_id)
        lineage = parent_id if parent_id is not None else _lineage_parent_id(events)
        if self.rule_marks:
            _mark(log, agent_id, parent_id=lineage)
        check_livelock(
            log, agent_id, within_turns=self.within_turns, parent_id=lineage
        )
        sweep_context(
            log,
            agent_id,
            trigger=self.trigger,
            cache_read_ratio=self.cache_read_ratio,
            parent_id=lineage,
        )


def _lineage_parent_id(events: tuple[LogEvent, ...]) -> str | None:
    """从该智能体的事件里取父指针（M7-6 血缘补齐）。"""
    for event in events:
        if event.parent_id is not None:
            return event.parent_id
    return None


def _mark(log: EventLog, agent_id: str, *, parent_id: str | None = None) -> None:
    """跑确定性标记器（延迟导入：标记器不依赖装配器）。"""
    from meteor.context.marks import mark_context

    mark_context(log, agent_id, parent_id=parent_id)


def _writable(log: EventLog) -> bool:
    """日志能不能追加。

    ``ForkView`` 也实现了 ``append``（协议要求），但它**永远抛
    ``NotImplementedError``**——分叉视图代表"到这里为止的历史"，写进去等于改写历史。
    所以不能靠"有没有 append 方法"判断，必须认类型：
    靠 ``callable`` 判断会让装配器在只读视图上炸掉整轮对话。
    """
    from meteor.context.fork import ForkView

    return not isinstance(log, ForkView)


def _cache_breakpoints(
    events: tuple[LogEvent, ...],
    entries: tuple[tuple[Message, LogEvent], ...],
    apply_compaction: bool,
) -> tuple[int, ...]:
    """稳定前缀的末尾 —— 建议厂商在这里落一个缓存断点（M4-7）。

    **下标的含义**：``ModelRequest.cache_breakpoints`` 里的数字是
    ``ModelRequest.messages`` 的**下标**（不是 token 数、不是事件 ``seq``），
    表示"这个下标之前的内容是稳定前缀，值得缓存"。

    **必须数在投影结果上，不能数事件**：投影不是"一事件一消息"——
    摘要事件会产生一条提示消息，被扫空的提议会被整条跳过，标记/暂停/审计事件
    不进上下文。按事件数会算错下标，而**断点位置错了比不填更糟**：
    厂商会缓存一段马上要失效的内容。

    **什么算稳定**（两条同时满足）：

    * **早于最近一条用户输入**：之后的历史属于当前 turn——下一条用户消息到来时
      它的推理块会被剥离（ADR-0002），所以现在断在这里等于缓存马上要变的内容；
    * **没有被清扫过**：被扫的条目下次就不在请求里了，它之后的内容要重算。

    没有可缓存的稳定前缀（首轮、清扫把前面清空了）时返回空元组——
    **不填比填错好**。
    """
    if not apply_compaction:
        # 关掉压缩开关只是调试对比用：此时没有"清扫边界"可谈，不填断点。
        return ()

    limit = _stability_limit(events)
    stable = sum(1 for _message, event in entries if event.seq < limit)
    return (stable,) if stable > 0 else ()


def _stability_limit(events: tuple[LogEvent, ...]) -> int:
    """稳定区域的结束位置（事件 ``seq``，不含）：早于它的事件才算稳定。"""
    last_user_seq: int | None = None
    for event in events:
        if isinstance(event, UserMessageEvent):
            last_user_seq = event.seq

    limit = last_user_seq if last_user_seq is not None else 0
    swept = swept_seqs_from(events)
    first_swept = min(
        (event.seq for event in events if event.seq in swept), default=None
    )
    if first_swept is not None:
        limit = min(limit, first_swept)
    return limit


def _build_system_sections(base_prompt: str, spec: AgentSpec) -> tuple[SystemSection, ...]:
    sections: list[SystemSection] = []
    if base_prompt:
        sections.append(SystemSection(name="identity", content=base_prompt))
    environment = f"工作区目录：{spec.boundary.workspace}"
    if spec.boundary.write_root is not None:
        if spec.boundary.write_isolation == "git-worktree":
            environment += (
                f"\n可写目录：{spec.boundary.write_root}"
                "（工程档写隔离：这是基于 HEAD 的独立 worktree，可在其中改代码并自跑测试；"
                "不要 git commit——只改文件，由父智能体用 merge_worktree 显式合并）"
            )
        else:
            environment += (
                f"\n可写目录：{spec.boundary.write_root}"
                "（写隔离：只能写这个目录，工作区与其余路径只读；"
                "产物由父智能体审查后合并）"
            )
    sections.append(SystemSection(name="environment", content=environment))
    sections.extend(spec.system_sections)
    return tuple(sections)


def _project_entries(
    events: tuple[LogEvent, ...],
    *,
    strip_past_turn_reasoning: bool,
    apply_compaction: bool = True,
) -> tuple[tuple[Message, LogEvent], ...]:
    """从日志线性投影出"消息 + 来源事件"配对。

    带上来源事件是为了让 ``_cache_breakpoints`` 能在**同一份投影结果**上算
    稳定前缀长度——两个函数各算一遍必然对不齐（投影会跳事件、也会为摘要事件
    额外产出提示消息）。

    Args:
        apply_compaction: 是否应用清扫（跳过被扫的条目）。
            关掉它就能对比"压缩前后"的请求差异（调试用）。

    **成对跳过**（关键）：跳过工具结果时必须同时跳过它的提议——
    只跳结果会让 ``tool_call_id`` 悬空，厂商直接拒绝整个请求。

    **只跳被标记的那一个 ``tool_call_id``**：一条助手消息可能同时提议了多个调用
    （一批并行工具），其中只有部分结果被扫。整条跳过会连带丢掉同批里没被扫的结果，
    模型就看不到它刚跑出来的东西了——所以这里按 ``tool_call_id`` 过滤内容块。
    """
    # 最近一条用户输入划定"当前 turn"的起点：
    # 之前的助手消息属于已完成的旧 turn，按 DeepSeek 规则默认剥离推理块。
    last_user_idx = -1
    for index, event in enumerate(events):
        if isinstance(event, UserMessageEvent):
            last_user_idx = index

    swept = swept_seqs_from(events) if apply_compaction else frozenset()

    # **投影只跳工具结果**：它的另一半（提议）按 ``tool_call_id`` 过滤。
    # 摘要若声称清掉了别的东西（用户消息、摘要自身、审计数据……），投影器跳不了它——
    # 这种情况来自被改过的日志或手工构造的样例。这里**不抛异常**：投影是每轮都要走的
    # 热路径，为一条自相矛盾的摘要让整轮对话炸掉，代价过重。
    # 改为**不撒谎**：提示里报的是"实际跳过了几条"，不是摘要声称的条数。
    result_seqs = {event.seq for event in events if isinstance(event, ToolResultEvent)}

    # 被扫掉的 tool_call_id：它的提议与结果必须一起跳。
    swept_call_ids: set[str] = set()
    for event in events:
        if isinstance(event, ToolResultEvent) and event.seq in swept:
            swept_call_ids.add(event.result.tool_call_id)

    entries: list[tuple[Message, LogEvent]] = []
    for index, event in enumerate(events):
        if isinstance(event, UserMessageEvent):
            entries.append((event.message, event))
        elif isinstance(event, AssistantMessageEvent):
            msg = event.message
            if strip_past_turn_reasoning and index < last_user_idx:
                msg = msg.without_reasoning()
            if swept_call_ids:
                msg = _drop_swept_calls(msg, swept_call_ids)
            if event.seq in swept:
                continue
            # 提议被扫空了就整条跳过：一条没有任何内容块的助手消息没有意义，
            # 留着只会让厂商看到一条空消息。
            if not msg.content:
                continue
            entries.append((msg, event))
        elif isinstance(event, ToolResultEvent):
            if event.seq in swept:
                continue
            r = event.result
            entries.append(
                (
                    Message.tool_result(
                        r.tool_call_id,
                        r.content,
                        is_error=r.is_error,
                        metadata=r.metadata,
                    ),
                    event,
                )
            )
        elif isinstance(event, HarnessMessageEvent):
            entries.append((event.message, event))
        elif isinstance(event, CompactionSummaryEvent):
            # ADR-0014 的共同原则：**让模型知道**自己的历史被清掉了。
            # 模型不知道的话就会重读被清掉的文件——那正是活锁的起点。
            # 关掉压缩开关时一并跳过，否则无法对比"压缩前后"的请求差异。
            if apply_compaction:
                actually_skipped = sum(
                    1 for seq in event.swept_seqs if seq in result_seqs
                )
                entries.append(
                    (Message.harness(_compaction_notice(event, actually_skipped)), event)
                )
        # ContextMarkedEvent / CompactionPausedEvent / SweepRequestedEvent / 审计事件：
        # **不进上下文**。标记是给清扫器用的内部信号，
        # 模型看到"某条历史被标记为无用了"只会被误导。
    return tuple(entries)


def _drop_swept_calls(message: Message, swept_call_ids: set[str]) -> Message:
    """去掉一条助手消息里被扫掉的工具调用提议（保留其余内容块）。"""
    from meteor.types import ToolCallBlock

    if not any(call.id in swept_call_ids for call in message.tool_calls):
        return message
    kept = tuple(
        block
        for block in message.content
        if not (isinstance(block, ToolCallBlock) and block.id in swept_call_ids)
    )
    return Message(role=message.role, content=kept)


def _compaction_notice(event: CompactionSummaryEvent, actually_skipped: int) -> str:
    """把清扫摘要转成给模型看的提示。

    ``actually_skipped`` 是**投影器真的跳过了几条**（工具结果），不是摘要声称的条数：
    两者不一致时（被改过的日志）按实际报——提示宁可少说，不能骗模型"某段历史没了"
    而它其实还在，那会让模型基于错误的前提做决定。
    """
    paths = "、".join(str(p) for p in event.paths) or "（无具体路径）"
    return (
        f"[harness] 上下文已压缩：清掉了 {actually_skipped} 条历史记录"
        + f"（涉及路径：{paths}），保留了 {len(event.kept_seqs)} 条。"
        + f"原因：{event.reason or '未说明'}。"
        + f"约省下 {event.saved_tokens_estimate} token（估算）。"
        + "被清掉的内容仍在会话日志里，必要时可以重新读取相关文件。"
    )
