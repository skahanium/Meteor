"""核心循环：``run_agent(agent: AgentHandle)``（原则 1：一屏可读，≤ 300 行）。

循环只做编排：检查预算 → 投影上下文 → 流式调模型 → 先记账 → 截断保护 →
无工具调用则结束 → 并行执行工具管道 → 记工具结果 → 下一轮。

不变量：
* **先记账再处理**：模型回复落账后才执行工具；
* **零悬空 tool_call_id**：截断拒执行、协作取消或外部协程取消时，都会按原序补齐配对的
  ``ToolResultEvent``，确保取消后仍可无缝继续下一轮对话；
* **成对生命周期事件**：每次 ``TurnStartedEvent`` 无论成功、取消还是报错，都有对应的
  ``TurnFinishedEvent`` 收尾。
"""

from __future__ import annotations

import asyncio
import time
import uuid

from meteor.agent.budget import check_stop_detail, finish_budget_stop
from meteor.agent.handle import AgentHandle, RunResult
from meteor.cancel import CancelError
from meteor.model.base import ModelError
from meteor.tools.base import ToolContext, ToolRegistry
from meteor.tools.pipeline import execute_tool_call
from meteor.types import (
    AgentCancelledEvent, AssistantMessageEvent, ErrorEvent, Message, MessageDone,
    ModelRequest, ReasoningDelta, ReasoningDeltaEvent, TextDelta, TextDeltaEvent,
    ToolCallBlock, ToolCallDelta, ToolCallStartedEvent, ToolResultBlock, ToolResultEvent,
    TurnFinishedEvent, TurnStartedEvent, Usage,
)

__all__ = ["run_agent"]

_TRUNCATED_MSG = (
    "错误：模型输出因达到长度上限被截断，工具参数可能不完整，"
    "本批所有工具均未执行。请精简输出后重新调用。"
)


async def run_agent(agent: AgentHandle, *, turn_id: str | None = None) -> RunResult:
    """运行单个智能体直到模型不再调用工具、触发预算上限或被取消。"""
    tid = turn_id or f"turn-{uuid.uuid4().hex[:8]}"
    scoped_tools = agent.tools.narrow(agent.spec.allowed_tools)
    tool_specs = scoped_tools.specs()
    turn_usage = Usage()
    turn_steps = 0

    agent.status = "running"
    agent.active_tool_calls = ()
    agent.record(TurnStartedEvent(agent_id=agent.id, parent_id=agent.parent_id, turn_id=tid))

    try:
        while True:
            if agent.cancel.is_cancelled:
                return _finish(
                    agent, tid, "", "cancelled", turn_steps, turn_usage,
                    cancelled_reason=agent.cancel.reason or "cancelled",
                )

            stop = check_stop_detail(agent, turn_steps, turn_usage, agent.log.events_for(agent.id), agent.prices)
            if stop is not None:
                return _finish(agent, tid, finish_budget_stop(agent, stop), stop.limit, turn_steps, turn_usage)

            turn_steps += 1
            agent.step += 1
            request = agent.assembler.assemble(agent.log, agent.id, agent.spec, tool_specs)

            try:
                reply_msg, finish_reason, step_usage = await _stream_reply(agent, request)
            except CancelError as exc:
                return _finish(
                    agent, tid, "", "cancelled", turn_steps, turn_usage, cancelled_reason=exc.reason
                )

            agent.record(
                AssistantMessageEvent(
                    agent_id=agent.id, parent_id=agent.parent_id,
                    message=reply_msg, finish_reason=finish_reason, usage=step_usage,
                )
            )
            turn_usage = turn_usage + step_usage

            tool_calls = reply_msg.tool_calls
            stop = check_stop_detail(agent, turn_steps, turn_usage, agent.log.events_for(agent.id), agent.prices)
            if stop is not None:
                finish_budget_stop(agent, stop, tool_calls=tool_calls)
                return _finish(agent, tid, reply_msg.text, stop.limit, turn_steps, turn_usage)

            if finish_reason == "length" and tool_calls:
                for call in tool_calls:
                    agent.record(
                        ToolResultEvent(
                            agent_id=agent.id, parent_id=agent.parent_id, name=call.name,
                            result=ToolResultBlock(tool_call_id=call.id, content=_TRUNCATED_MSG, is_error=True),
                        )
                    )
                continue

            if not tool_calls:
                return _finish(agent, tid, reply_msg.text, finish_reason, turn_steps, turn_usage)

            cancelled_reason = await _execute_tool_batch(agent, scoped_tools, tool_calls)
            if cancelled_reason is not None:
                return _finish(
                    agent, tid, "", "cancelled", turn_steps, turn_usage,
                    cancelled_reason=cancelled_reason,
                )

    except ModelError as exc:
        agent.status = "error"
        agent.active_tool_calls = ()
        agent.record(
            ErrorEvent(agent_id=agent.id, parent_id=agent.parent_id, code=type(exc).__name__, message=str(exc))
        )
        agent.record(
            TurnFinishedEvent(
                agent_id=agent.id, parent_id=agent.parent_id, turn_id=tid, finish_reason="error", usage=turn_usage
            )
        )
        raise
    except asyncio.CancelledError:
        _finish(agent, tid, "", "cancelled", turn_steps, turn_usage, cancelled_reason="task_cancelled")
        raise


async def _stream_reply(agent: AgentHandle, request: ModelRequest) -> tuple[Message, str, Usage]:
    reasoning_parts: list[str] = []
    reasoning_opaque: str | None = None
    text_parts: list[str] = []
    calls_by_index: dict[int, dict[str, str]] = {}
    finish_reason = "stop"
    usage = Usage()

    async for event in agent.model.stream(request, agent.cancel):
        if isinstance(event, ReasoningDelta):
            reasoning_parts.append(event.text)
            if event.opaque is not None:
                reasoning_opaque = event.opaque
            agent.events.emit(
                ReasoningDeltaEvent(agent_id=agent.id, parent_id=agent.parent_id, text=event.text)
            )
        elif isinstance(event, TextDelta):
            text_parts.append(event.text)
            agent.events.emit(
                TextDeltaEvent(agent_id=agent.id, parent_id=agent.parent_id, text=event.text)
            )
        elif isinstance(event, ToolCallDelta):
            slot = calls_by_index.setdefault(event.index, {"id": "", "name": "", "args": ""})
            if event.id is not None:
                slot["id"] = event.id
            if event.name is not None:
                slot["name"] = event.name
            slot["args"] += event.arguments_delta
        elif isinstance(event, MessageDone):
            finish_reason = event.finish_reason
            usage = event.usage

    tool_calls = tuple(
        ToolCallBlock(
            id=slot["id"] or f"call_{agent.step}_{idx}",
            name=slot["name"],
            arguments_raw=slot["args"],
        )
        for idx, slot in sorted(calls_by_index.items())
    )
    msg = Message.assistant(
        "".join(text_parts),
        reasoning="".join(reasoning_parts),
        reasoning_opaque=reasoning_opaque,
        tool_calls=tool_calls,
    )
    return msg, finish_reason, usage


async def _execute_tool_batch(
    agent: AgentHandle,
    registry: ToolRegistry,
    tool_calls: tuple[ToolCallBlock, ...],
) -> str | None:
    """并行执行一批工具，并按原序为每个 tool_call_id 记账（含协作与外部协程取消）。"""
    for call in tool_calls:
        agent.record(
            ToolCallStartedEvent(
                agent_id=agent.id, parent_id=agent.parent_id,
                tool_call_id=call.id, name=call.name, arguments_raw=call.arguments_raw,
            )
        )

    agent.active_tool_calls = tuple(call.id for call in tool_calls)
    batch_cancel = agent.cancel.child()
    # 同一批并行工具共用一把锁：多个 ask 必须串行，否则终端提示会叠在一起。
    approval_lock = asyncio.Lock()

    async def run_one(call: ToolCallBlock) -> tuple[ToolResultBlock, int]:
        started = time.perf_counter()
        ctx = ToolContext(
            agent_id=agent.id, workspace=agent.spec.boundary.workspace, cancel=batch_cancel,
            boundary=agent.spec.boundary, engine=agent.engine, record=agent.record,
            approver=agent.approver, approval_lock=approval_lock,
            resolve_result_seq=agent.resolve_result_seq,
        )
        result = await execute_tool_call(
            call, registry, ctx,
            max_output_chars=agent.max_output_chars,
            full_output_dir=agent.full_output_dir,
        )
        return result, int((time.perf_counter() - started) * 1000)

    tasks = [asyncio.create_task(run_one(call)) for call in tool_calls]
    try:
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        batch_cancel.cancel("task_cancelled")
        for task in tasks:
            if not task.done():
                task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        _record_tool_outcomes(agent, tool_calls, outcomes)
        raise
    finally:
        agent.active_tool_calls = ()

    _record_tool_outcomes(agent, tool_calls, outcomes)
    return next(
        (o.reason for o in outcomes if isinstance(o, CancelError)),
        (agent.cancel.reason or "cancelled") if agent.cancel.is_cancelled else None,
    )


def _record_tool_outcomes(
    agent: AgentHandle,
    tool_calls: tuple[ToolCallBlock, ...],
    outcomes: list[tuple[ToolResultBlock, int] | BaseException],
) -> None:
    for call, outcome in zip(tool_calls, outcomes):
        if isinstance(outcome, CancelError):
            result = ToolResultBlock(
                tool_call_id=call.id, content=f"错误：工具执行已取消（{outcome.reason}）。", is_error=True
            )
            duration_ms = 0
        elif isinstance(outcome, asyncio.CancelledError):
            result = ToolResultBlock(
                tool_call_id=call.id, content="错误：工具执行已取消（task_cancelled）。", is_error=True
            )
            duration_ms = 0
        elif isinstance(outcome, BaseException):
            result = ToolResultBlock(
                tool_call_id=call.id,
                content=f"错误：工具执行异常中断（{type(outcome).__name__}）：{outcome}",
                is_error=True,
            )
            duration_ms = 0
        else:
            result, duration_ms = outcome

        agent.record(
            ToolResultEvent(
                agent_id=agent.id, parent_id=agent.parent_id, name=call.name, result=result, duration_ms=duration_ms
            )
        )


def _finish(
    agent: AgentHandle,
    turn_id: str,
    text: str,
    finish_reason: str,
    steps: int,
    usage: Usage,
    *,
    cancelled_reason: str | None = None,
) -> RunResult:
    agent.active_tool_calls = ()
    if cancelled_reason is not None:
        agent.status = "cancelled"
        agent.record(AgentCancelledEvent(agent_id=agent.id, parent_id=agent.parent_id, reason=cancelled_reason))
    else:
        agent.status = "completed"
    agent.record(
        TurnFinishedEvent(
            agent_id=agent.id, parent_id=agent.parent_id, turn_id=turn_id, finish_reason=finish_reason, usage=usage
        )
    )
    return RunResult(
        turn_id=turn_id, text=text, finish_reason=finish_reason,
        steps=steps, usage=usage, cancelled=(cancelled_reason is not None),
    )
