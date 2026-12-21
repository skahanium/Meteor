"""统一工具执行管道：查表 → 解析 JSON → 参数校验 → [M3 权限] → 执行 → 截断 → 包装。

安全与容错原则：

* **未知工具、残缺 JSON、参数不合规、工具内部普通异常**：一律转为 ``is_error=True`` 的
  可读 ``ToolResultBlock`` 返回给模型，绝不让单个工具失败把整个会话崩掉；
* **协作取消（``CancelError``）与协程取消（``asyncio.CancelledError``）**：必须向上透传，
  由循环层统一收尾并补齐未配对的 ``tool_call_id``。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from meteor.cancel import CancelError
from meteor.tools.base import ToolContext, ToolRegistry, ToolResult
from meteor.tools.truncate import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from meteor.tools.validate import validate_args
from meteor.types import ToolCallBlock, ToolResultBlock

__all__ = ["execute_tool_call"]


async def execute_tool_call(
    call: ToolCallBlock,
    registry: ToolRegistry,
    ctx: ToolContext,
    *,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> ToolResultBlock:
    """按统一管道执行单个工具调用提议。"""
    ctx.cancel.raise_if_cancelled()

    # 1. 查工具表
    tool = registry.get(call.name)
    if tool is None:
        available = "、".join(registry.names()) or "（无）"
        return ToolResultBlock(
            tool_call_id=call.id,
            content=f"错误：未知工具 {call.name!r}。当前可用工具：{available}。",
            is_error=True,
        )

    # 2. 解析原始 JSON 参数
    args, parse_error = _parse_arguments(call.arguments_raw)
    if parse_error is not None:
        return ToolResultBlock(
            tool_call_id=call.id,
            content=parse_error,
            is_error=True,
        )
    assert args is not None

    # 3. 手写 JSON Schema 参数校验
    validation_errors = validate_args(args, tool.parameters)
    if validation_errors:
        lines = "\n".join(f"- {item}" for item in validation_errors)
        return ToolResultBlock(
            tool_call_id=call.id,
            content=f"错误：工具 {call.name!r} 参数校验失败：\n{lines}",
            is_error=True,
        )

    # 4. 权限判定与审批（M3 在此处接入进程内判定与审批接缝，失效即拒绝）

    # 5. 执行工具
    try:
        result = await tool.execute(args, ctx)
    except (CancelError, asyncio.CancelledError):
        raise
    except Exception as exc:
        return ToolResultBlock(
            tool_call_id=call.id,
            content=f"错误：执行工具 {call.name!r} 时发生异常（{type(exc).__name__}）：{exc}",
            is_error=True,
        )

    # 5b. 校验工具返回契约：工具必须返回 ToolResult，否则管道无从截断与包装。
    if not isinstance(result, ToolResult):
        return ToolResultBlock(
            tool_call_id=call.id,
            content=(
                f"错误：工具 {call.name!r} 违反返回契约——必须返回 ToolResult，"
                f"实际返回 {type(result).__name__}。"
            ),
            is_error=True,
        )

    # 6. 截断超长输出，并保留截断元信息
    original_chars = len(result.content)
    content = truncate_output(result.content, max_chars=max_output_chars)
    metadata: dict[str, Any] | None = (
        dict(result.metadata) if result.metadata is not None else None
    )
    if original_chars > max_output_chars:
        metadata = metadata or {}
        metadata["truncated"] = True
        metadata["original_chars"] = original_chars

    # 7. 包装为带 tool_call_id 配对的结果块
    return ToolResultBlock(
        tool_call_id=call.id,
        content=content,
        is_error=result.is_error,
        metadata=metadata,
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"不允许非标准 JSON 常量 {token!r}")


def _parse_arguments(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    stripped = raw.strip()
    if not stripped:
        return {}, None
    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        return None, f"错误：工具参数不是合法 JSON（位置 {exc.pos}）：{exc.msg}。"
    except ValueError as exc:
        return None, f"错误：工具参数不是合法 JSON：{exc}。"
    if not isinstance(parsed, dict):
        return (
            None,
            f"错误：工具参数必须是 JSON 对象，实际为 {type(parsed).__name__}。",
        )
    return parsed, None
