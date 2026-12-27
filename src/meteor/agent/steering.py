"""收件箱与转向：``drain_steering`` 与压缩检查的外提入口（M7-6 / ADR-0023）。

inbox 里的两类消息都在循环的**同一个节点**（装配前）进入当前这一轮：

* **用户的转向（steering）** → 一条 ``UserMessageEvent``（``agent_id`` = 本智能体）；
  插在上一批工具结果之后、下一次请求之前，**不打断 ``tool_call_id`` 配对**；
* **子智能体的返回（child_return）** → 一条 ``HarnessMessageEvent``（``agent_id`` = 本智能体）——
  只有父的上下文投影会看到它，**不会进子智能体的上下文**（子只投影自己的事件）。

三条纪律：

* **取消优先**：令牌已取消时 ``drain_steering`` 立即返回空、不取走 inbox 里的消息——
  一次取消不会被"刚好有转向消息"改写成继续执行；
* **投影确定性**：插入点固定（每次循环的装配前），按 inbox 的 FIFO 顺序落账，
  不依赖时间与随机数；
* **压缩检查外提**：``maybe_compact(agent)`` 是压缩检查的显式入口；真正的压缩决策
  仍在 ``CompactingAssembler``（M4 的唯一触发点，循环不出现压缩逻辑）。转向 / 子返回
  插入后调它一次，把刚变长的历史交给装配器的幂等检查。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from meteor.types import (
    HarnessMessageEvent,
    InboxMessage,
    LogEvent,
    Message,
    ToolResultEvent,
    UserMessageEvent,
)

if TYPE_CHECKING:  # pragma: no cover - 类型检查用
    from meteor.agent.handle import AgentHandle

__all__ = ["drain_steering", "has_pending", "maybe_compact"]


def _record_inbox_message(agent: AgentHandle, message: InboxMessage) -> LogEvent:
    """把一条 inbox 消息落成日志事件（只追加，不改写历史）。"""
    if message.kind == "steering":
        return agent.record(
            UserMessageEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                message=Message.user(message.text),
            )
        )
    source = message.source_id or "子智能体"
    return agent.record(
        HarnessMessageEvent(
            agent_id=agent.id,
            parent_id=agent.parent_id,
            message=Message.harness(
                f"[子智能体 {source} 返回]\n{message.text}"
            ),
        )
    )


def _already_in_delegate_result(agent: AgentHandle, message: InboxMessage) -> bool:
    """子返回是否已经作为 ``delegate`` 工具结果进入本智能体的日志（M7-6）。

    阻塞委派的子返回同时走两条路：工具结果（模型直接看到）与父的 inbox
    （统一交接通道 / 非阻塞路径）。若同一份返回已经是某条 ``delegate`` 工具结果，
    inbox 里的这条不再重复插成 ``HarnessMessageEvent``——否则父上下文为同一份返回
    付两次 token。

    匹配优先看 ``child_id``：子 id 在共享日志里唯一，用 raw 文本比会因工具结果
    被截断而失配（inbox 存的是完整回传，日志里的工具结果可能带截断标记）。
    没有 ``child_id`` 的旧/手工消息退回文本精确比较。
    """
    for event in agent.log.events_for(agent.id):
        if not isinstance(event, ToolResultEvent) or event.name != "delegate":
            continue
        metadata = event.result.metadata or {}
        child_id = metadata.get("child_id")
        if message.source_id is not None and isinstance(child_id, str):
            # 两边都有 child_id：只认同一个子智能体的返回（避免不同子同文误去重）。
            if child_id == message.source_id:
                return True
            continue
        if event.result.content == message.text:
            return True
    return False


def has_pending(agent: AgentHandle) -> bool:
    """收件箱里是否还有**会被插入当前轮**的消息（循环只在判断是否结束时用）。

    已经重复成 ``delegate`` 工具结果的子返回不算——否则模型已说完但 inbox 里只剩
    重复回传时，循环会白再请求一次模型。
    """
    return any(
        message.kind == "steering" or not _already_in_delegate_result(agent, message)
        for message in agent.inbox
    )


def drain_steering(agent: AgentHandle) -> tuple[LogEvent, ...]:
    """把 inbox 里的转向与子返回按 FIFO 顺序插入**当前这一轮**。

    在循环的装配节点之前调用（每轮一次）。**取消优先**：令牌已取消时不消费 inbox，
    返回空元组——取消的原因不会被转向消息覆盖。

    子返回有两种落账方式：

    * 还没有作为 ``delegate`` 工具结果出现在日志里 → 追加一条 ``HarnessMessageEvent``
      （``agent_id`` = 本智能体，只进父的上下文）；
    * 已经作为 ``delegate`` 工具结果进入日志 → 只消费 inbox，不重复插入消息
      （工具结果已经让父看到它了）。

    Returns:
        本次追加到日志的事件（按 FIFO 顺序）；没有消息或已取消时为空元组。
    """
    if agent.cancel.is_cancelled:
        return ()
    if not agent.inbox:
        return ()

    inserted: list[LogEvent] = []
    while agent.inbox:
        message = agent.inbox.popleft()
        if message.kind == "child_return" and _already_in_delegate_result(
            agent, message
        ):
            continue
        inserted.append(_record_inbox_message(agent, message))
    if inserted:
        maybe_compact(agent)
    return tuple(inserted)


def maybe_compact(agent: AgentHandle) -> bool:
    """压缩检查的外提入口（M7-6）。

    压缩决策留在 ``context/assembler.py``（``CompactingAssembler``，M4 的唯一触发点；
    架构守卫禁止循环里出现压缩逻辑）。本函数在转向 / 子返回落账后调用装配器的
    幂等检查（标记 → 活锁 → 清扫）；没有压缩装配器的句柄直接跳过。

    Returns:
        是否执行了压缩检查（装配器带 ``compact_if_needed`` 时为真）。
    """
    compact = getattr(agent.assembler, "compact_if_needed", None)
    if not callable(compact):
        return False
    compact(agent.log, agent.id, parent_id=agent.parent_id)
    return True
