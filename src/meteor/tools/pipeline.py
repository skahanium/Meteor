"""统一工具执行管道：查表 → 解析 JSON → 参数校验 → **权限判定** → 执行 → 截断 → 包装。

安全与容错原则：

* **未知工具、残缺 JSON、参数不合规、工具内部普通异常**：一律转为 ``is_error=True`` 的
  可读 ``ToolResultBlock`` 返回给模型，绝不让单个工具失败把整个会话崩掉；
* **协作取消（``CancelError``）与协程取消（``asyncio.CancelledError``）**：必须向上透传，
  由循环层统一收尾并补齐未配对的 ``tool_call_id``；
* **判定失效一律拒绝**（ADR-0006）：判定器抛异常、超时、返回格式错误的结果，
  都按"没有结论"处理——拒绝**这一次操作**、记一条 ``verdict="error"`` 的事件、
  **会话继续**。绝不向上抛异常（那会打断循环、留下悬空 ``tool_call_id``）。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from meteor.cancel import CancelError
from meteor.permission import AccessRequest, Decision
from meteor.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from meteor.tools.truncate import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from meteor.tools.validate import validate_args
from meteor.types import (
    PermissionDecisionEvent,
    PermissionVerdict,
    ToolCallBlock,
    ToolResultBlock,
)

__all__ = ["execute_tool_call", "DEFAULT_DECISION_TIMEOUT", "build_access_request"]

#: 判定超时（秒）。ADR-0006 拍下的数，**待实测调整**。
#: 判定是同步纯计算，5 秒远超需要；超时值是参数，测试用极短值。
DEFAULT_DECISION_TIMEOUT = 5.0

#: 合法的判定结论。判定器只返回这三个；``error`` 只由本模块在失效时写入。
_LEGAL_VERDICTS = ("allow", "deny", "ask")

_FAIL_CLOSED_HINT = "这不是你的错——换一种做法，或把情况告诉用户。"


def build_access_request(tool: Tool, args: dict[str, Any]) -> AccessRequest:
    """由工具声明与已校验参数构造判定请求。

    ``access is None`` 等价于 ``opaque``：不知道要碰什么，就不能默认放行。
    """
    access = tool.access
    if access is None:
        return AccessRequest(tool_name=tool.name, action="unknown", opaque=True)
    paths = tuple(
        str(args[name]) for name in access.path_args if name in args and args[name] is not None
    )
    return AccessRequest(
        tool_name=tool.name,
        action=access.action,
        paths=paths,
        opaque=access.opaque,
    )


async def execute_tool_call(
    call: ToolCallBlock,
    registry: ToolRegistry,
    ctx: ToolContext,
    *,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    decision_timeout: float = DEFAULT_DECISION_TIMEOUT,
) -> ToolResultBlock:
    """按统一管道执行单个工具调用提议。

    Args:
        decision_timeout: 判定超时（秒）。做成参数是为了可测——测试用 0.05 秒
            而不是真睡 5 秒；生产用 ``DEFAULT_DECISION_TIMEOUT``。
    """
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

    # 4. 权限判定与审批（失效即拒绝，会话继续）
    if ctx.engine is not None:
        denied = await _authorize(call, tool, args, ctx, decision_timeout)
        if denied is not None:
            return denied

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


async def _authorize(
    call: ToolCallBlock,
    tool: Tool,
    args: dict[str, Any],
    ctx: ToolContext,
    decision_timeout: float,
) -> ToolResultBlock | None:
    """执行判定与审批；返回 ``None`` 表示放行，返回结果块表示拒绝。

    **绝不向上抛异常**：任何失效都转成"这次操作被拒绝"，循环照常继续。
    """
    engine = ctx.engine
    assert engine is not None, "_authorize 只应在判定已接线时调用"
    request = build_access_request(tool, args)
    started = time.perf_counter()
    try:
        # D7：判定器是同步纯函数，直接 await 时 ``wait_for`` 拦不住纯 CPU 死循环。
        # 放进线程再包超时，超时才真的能触发；顺带不再阻塞事件循环。
        decision = await asyncio.wait_for(
            asyncio.to_thread(engine.decide, request),
            timeout=decision_timeout,
        )
    except asyncio.TimeoutError:
        return _reject(
            call,
            ctx,
            request,
            verdict="error",
            reason=(
                f"权限检查超过 {decision_timeout:g} 秒未给出结论，操作未执行。"
                + _FAIL_CLOSED_HINT
            ),
            decide_ms=int((time.perf_counter() - started) * 1000),
        )
    except (CancelError, asyncio.CancelledError):
        raise
    except Exception as exc:
        return _reject(
            call,
            ctx,
            request,
            verdict="error",
            reason=(
                f"权限检查失败（{type(exc).__name__}：{exc}），操作未执行。" + _FAIL_CLOSED_HINT
            ),
            decide_ms=int((time.perf_counter() - started) * 1000),
        )

    decide_ms = int((time.perf_counter() - started) * 1000)

    # 判定器返回垃圾：按"没有结论"处理，而不是"按默认值"。
    if not isinstance(decision, Decision) or decision.verdict not in _LEGAL_VERDICTS:
        actual = type(decision).__name__
        detail = getattr(decision, "verdict", decision)
        return _reject(
            call,
            ctx,
            request,
            verdict="error",
            reason=(
                f"权限检查返回了无法识别的结果（{actual}：{detail!r}），操作未执行。"
                + _FAIL_CLOSED_HINT
            ),
            decide_ms=decide_ms,
        )

    if decision.verdict == "allow":
        _record_decision(call, ctx, request, decision, decide_ms, approve_ms=0)
        return None

    if decision.verdict == "ask":
        # M3-4 接入审批接缝；此刻没有回答者，一律拒绝（失败即关闭）。
        return _reject(
            call,
            ctx,
            request,
            verdict="ask",
            reason=(
                f"需要一次性批准：{decision.reason}"
                "当前没有可用的审批者，操作未执行。请改用边界内的做法，或把情况告诉用户。"
            ),
            decide_ms=decide_ms,
            targets=decision.targets,
        )

    return _reject(
        call,
        ctx,
        request,
        verdict="deny",
        reason=f"操作被拒绝（仅本次）：{decision.reason}",
        decide_ms=decide_ms,
        targets=decision.targets,
    )


def _reject(
    call: ToolCallBlock,
    ctx: ToolContext,
    request: AccessRequest,
    *,
    verdict: PermissionVerdict,
    reason: str,
    decide_ms: int,
    targets: tuple[str, ...] = (),
) -> ToolResultBlock:
    """把一次拒绝包装成可读的错误结果块，并记账。"""
    _record_decision(call, ctx, request, None, decide_ms, approve_ms=0, verdict=verdict, reason=reason, targets=targets)
    return ToolResultBlock(
        tool_call_id=call.id,
        content=f"错误：{reason}",
        is_error=True,
        metadata={"denied_by": "permission", "verdict": verdict},
    )


def _record_decision(
    call: ToolCallBlock,
    ctx: ToolContext,
    request: AccessRequest,
    decision: Decision | None,
    decide_ms: int,
    *,
    approve_ms: int,
    verdict: PermissionVerdict | None = None,
    reason: str | None = None,
    targets: tuple[str, ...] = (),
) -> None:
    """写一条判定事件。``ctx.record is None`` 时静默跳过（管道单测没有句柄）。"""
    if ctx.record is None:
        return
    ctx.record(
        PermissionDecisionEvent(
            agent_id=ctx.agent_id,
            tool_call_id=call.id,
            tool_name=request.tool_name,
            action=request.action,
            verdict=verdict if verdict is not None else (decision.verdict if decision else "error"),
            reason=reason if reason is not None else (decision.reason if decision else ""),
            targets=targets if targets else (decision.targets if decision else ()),
            decide_ms=decide_ms,
            approve_ms=approve_ms,
        )
    )
