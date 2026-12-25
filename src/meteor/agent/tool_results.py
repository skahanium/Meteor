"""把一批工具的执行结果按原序落账（M1 的取消配对不变量，M5-7 外提保持循环精简）。"""

from __future__ import annotations

import asyncio

from meteor.agent.handle import AgentHandle
from meteor.cancel import CancelError
from meteor.types import ToolCallBlock, ToolResultBlock, ToolResultEvent

__all__ = ["record_tool_outcomes"]


def record_tool_outcomes(
    agent: AgentHandle,
    tool_calls: tuple[ToolCallBlock, ...],
    outcomes: list[tuple[ToolResultBlock, int] | BaseException],
) -> None:
    """按原序为每个 ``tool_call_id`` 写一条 ``ToolResultEvent``（含取消/异常的中断结果）。"""
    for call, outcome in zip(tool_calls, outcomes):
        if isinstance(outcome, CancelError):
            result = ToolResultBlock(
                tool_call_id=call.id,
                content=f"错误：工具执行已取消（{outcome.reason}）。",
                is_error=True,
            )
            duration_ms = 0
        elif isinstance(outcome, asyncio.CancelledError):
            # 二次 Ctrl-C 的强制中断会让任务收到 CancelledError；有取消原因就如实写，
            # 只有外部直接取消任务（令牌未取消）时才退回 task_cancelled。
            reason = (
                agent.cancel.reason
                if agent.cancel.is_cancelled and agent.cancel.reason
                else "task_cancelled"
            )
            result = ToolResultBlock(
                tool_call_id=call.id,
                content=f"错误：工具执行已取消（{reason}）。",
                is_error=True,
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
                agent_id=agent.id,
                parent_id=agent.parent_id,
                name=call.name,
                result=result,
                duration_ms=duration_ms,
            )
        )
