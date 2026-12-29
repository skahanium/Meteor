"""统一工具执行管道：查表 → 解析 JSON → 参数校验 → **权限判定** → **沙箱策略** →
**闸门型钩子** → 执行 → 截断 → 包装。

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
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from meteor.cancel import CancelError, CancelToken
from meteor.hooks.base import fire_and_record
from meteor.permission import AccessRequest, Decision
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox.policy import policy_for
from meteor.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from meteor.tools.snapshot import SnapshotError, SnapshotStore
from meteor.tools.truncate import OutputKind, max_chars_for, truncate_output
from meteor.tools.validate import validate_args
from meteor.types import (
    HookPayload,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    PermissionDecisionEvent,
    PermissionVerdict,
    SandboxPolicy,
    SideEffectEvent,
    SnapshotEvent,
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
    # 二段式显式授权（ADR-0016）：opaque 工具用结构化字段申请**具体值**。
    # 这里把申请值**原样**交给判定器——不解析命令、不猜它会碰什么。
    grant_paths, grant_hosts = _extract_grants(args)
    return AccessRequest(
        # 自造工具（L2）是 ``bash`` 的孪生：规则文件里针对 ``bash`` 的 allow / deny 必须同样
        # 约束它，否则一条"禁止 bash 写某目录"的规则对自造工具就失效了。
        tool_name="bash" if tool.runtime_registered else tool.name,
        action=access.action,
        paths=paths + grant_paths,
        hosts=grant_hosts,
        opaque=access.opaque,
    )


def _extract_grants(args: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """取出 ``grant_paths`` / ``grant_hosts``（只在参数里存在时）。"""
    raw_paths = args.get("grant_paths")
    raw_hosts = args.get("grant_hosts")
    paths = tuple(str(item) for item in raw_paths) if isinstance(raw_paths, list) else ()
    hosts = tuple(str(item) for item in raw_hosts) if isinstance(raw_hosts, list) else ()
    return paths, hosts


async def execute_tool_call(
    call: ToolCallBlock,
    registry: ToolRegistry,
    ctx: ToolContext,
    *,
    max_output_chars: int | None = None,
    decision_timeout: float = DEFAULT_DECISION_TIMEOUT,
    output_kind: OutputKind | None = None,
    full_output_dir: Any | None = None,
) -> ToolResultBlock:
    """按统一管道执行单个工具调用提议。

    Args:
        max_output_chars: 输出上限；``None`` 时按 ``output_kind`` 自动分档（M4-6）。
            显式传入时优先——保留 M1 的调用方式不变。
        decision_timeout: 判定超时（秒）。做成参数是为了可测——测试用 0.05 秒
            而不是真睡 5 秒；生产用 ``DEFAULT_DECISION_TIMEOUT``。
        output_kind: 输出类型（file / command / error），决定分档上限。
            ``None`` 时按工具与结果自动推断。
        full_output_dir: 完整输出的落盘目录；截断时把原文写进去并告知模型位置。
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
    granted: tuple[str, ...] = ()
    resolved_paths: tuple[str, ...] = ()
    if ctx.engine is not None:
        denied, granted, resolved_paths = await _authorize(
            call, tool, args, ctx, decision_timeout
        )
        if denied is not None:
            return denied
        if granted or resolved_paths:
            # 授权与规范化路径只对这一次调用有效：换一个新上下文，
            # 不改原上下文、不落盘。
            ctx = replace(ctx, grants=granted, resolved_paths=resolved_paths)

    # 4b. 沙箱策略（M6-3）：**由判定结论 + Boundary 生成**，工具不参与。
    #     放在判定之后——被拒绝的操作根本不会执行，生成策略是白费；
    #     放在执行之前——策略要能约束真正启动的那个进程。
    if ctx.sandbox is not None:
        policy = _sandbox_policy(ctx, args, granted, resolved_paths)
        if policy is not None:
            ctx = replace(ctx, sandbox_policy=policy)

    # 4c. 闸门型钩子（M6-6）：判定之后、执行之前。钩子**只有拒绝能力**——
    #     它救不回已被判定拒绝的操作（那些在第 4 步就返回了），只能把 allow 收紧成 deny。
    if ctx.hooks is not None:
        deny = await fire_and_record(
            ctx.hooks, ctx.record, agent_id=ctx.agent_id, parent_id=ctx.parent_id,
            point="permission", cancel=ctx.cancel, tool_call_id=call.id,
            payload=HookPayload(
                agent_id=ctx.agent_id, point="permission", tool_call_id=call.id,
                tool_name=tool.name,
                action=tool.access.action if tool.access is not None else "unknown",
                approved=bool(granted), targets=granted or resolved_paths,
                command=_command_text(tool, args),
            ),
        )
        if deny is not None:
            return ToolResultBlock(
                tool_call_id=call.id,
                content=(
                    f"错误：操作被钩子拒绝（仅本次）：{deny}"
                    "。请换一种做法，或把情况告诉用户——不要换个说法重试同一个操作。"
                ),
                is_error=True,
                metadata={"denied_by": "hook"},
            )

    # 工具需要知道本次调用的 tool_call_id（写前快照的 ref 与 SnapshotEvent 用）。
    ctx = replace(ctx, tool_call_id=call.id)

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
    #     **必须先校验再记账**：返回值不是 ToolResult 时没有 is_error 可读，
    #     对一个违约的返回值记账等于伪造历史。
    if not isinstance(result, ToolResult):
        return ToolResultBlock(
            tool_call_id=call.id,
            content=(
                f"错误：工具 {call.name!r} 违反返回契约——必须返回 ToolResult，"
                f"实际返回 {type(result).__name__}。"
            ),
            is_error=True,
        )

    # 5c. 记账副作用：**只记真实发生过的**——判定事件说"打算怎么做"，
    #      副作用事件说"实际发生了什么"，两者必须分开。
    if not result.is_error:
        _record_side_effect(call, tool, args, ctx, result)

    # 6. 截断超长输出，并保留截断元信息（M4-6：按类型分档 + 完整输出落盘）
    original_chars = len(result.content)
    kind = output_kind if output_kind is not None else _infer_output_kind(tool, result)
    limit = max_output_chars if max_output_chars is not None else max_chars_for(kind)

    full_output_path: str | None = None
    if original_chars > limit and full_output_dir is not None:
        full_output_path = _spill_full_output(call, result.content, full_output_dir)

    content = truncate_output(
        result.content, max_chars=limit, full_output_path=full_output_path
    )
    metadata: dict[str, Any] | None = (
        dict(result.metadata) if result.metadata is not None else None
    )
    if original_chars > limit:
        metadata = metadata or {}
        metadata["truncated"] = True
        metadata["original_chars"] = original_chars
        metadata["output_kind"] = kind
        if full_output_path is not None:
            metadata["full_output_path"] = full_output_path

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
) -> tuple[ToolResultBlock | None, tuple[str, ...], tuple[str, ...]]:
    """执行判定与审批。

    Returns:
        ``(拒绝块, (), ())`` 表示拒绝；``(None, 获批值, 规范化路径)`` 表示放行。
        获批值在普通 allow 下为空元组，在 ask 获批后是**用户实际批准的具体值**；
        规范化路径是判定实际检查的路径，交给工具直接使用（防 TOCTOU）。

    **绝不向上抛异常**（取消除外）：任何失效都转成"这次操作被拒绝"，循环照常继续。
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
        ), (), ()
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
        ), (), ()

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
        ), (), ()

    if decision.verdict == "allow":
        _record_decision(call, ctx, request, decision, decide_ms, approve_ms=0)
        return None, (), _resolved_paths(decision)

    if decision.verdict == "ask":
        return await _approve(call, tool, args, ctx, request, decision, decide_ms)

    return _reject(
        call,
        ctx,
        request,
        verdict="deny",
        reason=f"操作被拒绝（仅本次）：{decision.reason}",
        decide_ms=decide_ms,
        targets=decision.targets,
    ), (), ()


def _reject(
    call: ToolCallBlock,
    ctx: ToolContext,
    request: AccessRequest,
    *,
    verdict: PermissionVerdict,
    reason: str,
    decide_ms: int,
    approve_ms: int = 0,
    targets: tuple[str, ...] = (),
    approver: str | None = None,
) -> ToolResultBlock:
    """把一次拒绝包装成可读的错误结果块，并记账。

    ``approve_ms`` 与 ``decide_ms`` **分开记**（ADR-0018 决定四）：
    混在一起就分不清"判定慢"和"人想得久"。
    """
    _record_decision(
        call, ctx, request, None, decide_ms,
        approve_ms=approve_ms, verdict=verdict, reason=reason,
        targets=targets, approver=approver,
    )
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
    approver: str | None = None,
) -> None:
    """写一条判定事件。``ctx.record is None`` 时静默跳过（管道单测没有句柄）。"""
    if ctx.record is None:
        return
    ctx.record(
        PermissionDecisionEvent(
            agent_id=ctx.agent_id,
            parent_id=ctx.parent_id,
            tool_call_id=call.id,
            tool_name=request.tool_name,
            action=request.action,
            verdict=verdict if verdict is not None else (decision.verdict if decision else "error"),
            reason=reason if reason is not None else (decision.reason if decision else ""),
            targets=targets if targets else (decision.targets if decision else ()),
            approver=approver,
            decide_ms=decide_ms,
            approve_ms=approve_ms,
        )
    )


async def _approve(
    call: ToolCallBlock,
    tool: Tool,
    args: dict[str, Any],
    ctx: ToolContext,
    request: AccessRequest,
    decision: Decision,
    decide_ms: int,
) -> tuple[ToolResultBlock | None, tuple[str, ...], tuple[str, ...]]:
    """``ask`` → 审批 → 批准则带 ``grants`` 放行，否则拒绝。

    **任何失败都拒绝**（失败即关闭）：没有回答者、回答者抛异常、返回格式错误、
    批准的值不是请求的子集、用户取消——一律拒绝并让会话继续。

    取消（``CancelError`` / ``CancelledError``）**向上透传**，由循环统一收尾并补齐
    ``tool_call_id``——审批等待被 Ctrl-C 打断时不能留下悬空调用。
    """
    approver = ctx.approver
    if approver is None:
        return _reject(
            call, ctx, request, verdict="ask",
            reason=(
                f"需要一次性批准：{decision.reason}"
                "当前没有可用的审批者，操作未执行。请改用边界内的做法，或把情况告诉用户。"
            ),
            decide_ms=decide_ms, targets=decision.targets,
        ), (), ()

    approval_request = ApprovalRequest(
        tool_name=request.tool_name,
        action=request.action,
        targets=decision.targets,
        reason=decision.reason,
        command=_command_text(tool, args),
        mode=ctx.boundary.mode if ctx.boundary is not None else None,
    )

    # 多个 ask 必须串行化（锁由循环给，整棵树共用一把——M7-11）：提示叠在一起，
    # 用户就不知道自己批的是哪一次。
    lock = ctx.approval_lock
    started = time.perf_counter()
    #: 请求是否已经落账：等锁期间被打断时还没有请求，不能记一条"有回答"。
    requested = False

    async def ask() -> Any:
        nonlocal requested
        # 请求落账 + 状态置为 waiting_approval：前端在人还没回答时就能显示待批准队列。
        requested = True
        _record_approval(
            ctx,
            ApprovalRequestedEvent(
                agent_id=ctx.agent_id, parent_id=ctx.parent_id,
                tool_call_id=call.id, tool_name=request.tool_name,
                action=request.action, targets=decision.targets, reason=decision.reason,
            ),
        )
        agent = ctx.agent
        if agent is not None:
            agent.status = "waiting_approval"
        try:
            return await _ask_approver(approver, approval_request, ctx)
        finally:
            if agent is not None:
                agent.status = "running"

    def answered(approved: bool, approver: str) -> None:
        """记一条"得到回答"——与 ``approval_requested`` 成对，前端据此撤掉"等待批准"。"""
        _record_approval(
            ctx,
            ApprovalResolvedEvent(
                agent_id=ctx.agent_id, parent_id=ctx.parent_id,
                tool_call_id=call.id, tool_name=request.tool_name,
                approved=approved, approver=approver,
            ),
        )

    try:
        if lock is not None:
            # 等锁也要能被协作取消打断（共享锁让"等锁"跨智能体）。
            await _acquire_lock_or_cancel(lock, ctx.cancel)
            try:
                response = await ask()
            finally:
                lock.release()
        else:
            response = await ask()
    except (CancelError, asyncio.CancelledError):
        # 等待被打断：审计上要与人拒绝分得清（approver="cancelled"）；请求还没发出就不记。
        if requested:
            answered(False, "cancelled")
        raise
    except Exception as exc:
        # 审批器自己出错：请求已经发出，必须补一条 resolved——否则前端永远停在"等待批准"。
        if requested:
            answered(False, "error")
        return _reject(
            call, ctx, request, verdict="ask",
            reason=(
                f"审批过程出错（{type(exc).__name__}：{exc}），操作未执行。" + _FAIL_CLOSED_HINT
            ),
            decide_ms=decide_ms, approve_ms=int((time.perf_counter() - started) * 1000),
            targets=decision.targets,
        ), (), ()
    approve_ms = int((time.perf_counter() - started) * 1000)
    _record_approval(
        ctx,
        ApprovalResolvedEvent(
            agent_id=ctx.agent_id, parent_id=ctx.parent_id,
            tool_call_id=call.id, tool_name=request.tool_name,
            approved=bool(getattr(response, "approved", False)),
            targets=tuple(getattr(response, "targets", ()) or ()),
            approver=str(getattr(response, "approver", "") or ""),
        ),
    )

    # 回答格式错误：按"没有结论"处理，而不是"按默认值"。
    if not isinstance(response, ApprovalResponse):
        return _reject(
            call, ctx, request, verdict="ask",
            reason=(
                f"审批返回了无法识别的结果（{type(response).__name__}），操作未执行。"
                + _FAIL_CLOSED_HINT
            ),
            decide_ms=decide_ms, approve_ms=approve_ms, targets=decision.targets,
        ), (), ()

    if not response.approved:
        _record_decision(
            call, ctx, request, decision, decide_ms, approve_ms=approve_ms,
            verdict="ask", reason=f"用户拒绝了一次性批准（{decision.reason}）",
            targets=decision.targets, approver=response.approver,
        )
        return ToolResultBlock(
            tool_call_id=call.id,
            content=(
                "错误：用户拒绝了这次操作（仅本次）。请改用边界内的做法，"
                "或把情况告诉用户——不要换个说法重试同一个越界操作。"
            ),
            is_error=True,
            metadata={"denied_by": "approval", "verdict": "ask"},
        ), (), ()

    # 批准的值必须是请求的子集：批准了别的东西等于没批准。
    granted = tuple(response.targets)
    if decision.targets and not granted:
        # "批准了，但一个具体值都没批"不是批准：空集是任何集合的子集，只查子集会把
        # 它当成"全批"——审批器返回 ``approved=True, targets=()``（dataclass 默认值）时
        # 必须按拒绝收尾，不能带着全部路径去执行。
        return _reject(
            call, ctx, request, verdict="ask",
            reason="审批器批准了请求却没有批准任何具体值（空集）——按拒绝处理，操作未执行。",
            decide_ms=decide_ms, approve_ms=approve_ms, targets=decision.targets,
            approver=response.approver,
        ), (), ()
    if not set(granted).issubset(set(decision.targets)):
        return _reject(
            call, ctx, request, verdict="ask",
            reason=(
                "审批批准的值不在请求范围内（"
                + "、".join(sorted(set(granted) - set(decision.targets)))
                + "），操作未执行。" + _FAIL_CLOSED_HINT
            ),
            decide_ms=decide_ms, approve_ms=approve_ms, targets=decision.targets,
            approver=response.approver,
        ), (), ()

    _record_decision(
        call, ctx, request, decision, decide_ms, approve_ms=approve_ms,
        verdict="ask", reason=f"已获一次性批准：{'、'.join(granted) or '（无具体值）'}",
        targets=granted, approver=response.approver,
    )
    # 授权与规范化路径只进本次调用的上下文——不写回规则集、不落盘。
    return None, granted, _resolved_paths(decision)


def _record_approval(ctx: ToolContext, event: ApprovalRequestedEvent | ApprovalResolvedEvent) -> None:
    """记一条审批事件（发出请求 / 得到回答）。没有记账回调（部分测试夹具）时静默跳过。"""
    if ctx.record is None:
        return
    ctx.record(event)


async def _acquire_lock_or_cancel(lock: Any, cancel: CancelToken) -> None:
    """取审批锁，同时监听取消：取消先到就抛 ``CancelError``（不取锁）。

    共享锁让"等锁"跨智能体：另一个智能体在等批准时，本智能体的工具会卡在取锁上——
    这段等待必须和"等审批回答"一样能被协作取消打断，否则 Ctrl-C 传不进来
    （只有第二次 Ctrl-C 的强制中断才能收尾）。
    """
    cancel.raise_if_cancelled()
    acquire = asyncio.ensure_future(lock.acquire())
    cancel_task = asyncio.ensure_future(cancel.wait())
    acquired = False
    try:
        done, _pending = await asyncio.wait(
            {acquire, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if cancel_task in done and acquire not in done:
            raise CancelError(cancel_task.result() or "cancelled")
        await acquire
        acquired = True
    finally:
        for task in (acquire, cancel_task):
            if not task.done():
                task.cancel()
                await _silence(task)
        # 锁刚交接、本任务却被外部强制取消（第二次 Ctrl-C / 退出）时，``acquire`` 已完成
        # 而我们还没把它记成"已持有"——不补这一步锁就永远没有主人，之后整棵树的每个
        # ``ask`` 都会挂在取锁上。
        if (
            not acquired
            and acquire.done()
            and not acquire.cancelled()
            and acquire.exception() is None
        ):
            lock.release()


async def _ask_approver(
    approver: Any, request: ApprovalRequest, ctx: ToolContext
) -> Any:
    """调用审批器，同时监听取消。

    审批器可能在 ``ask()`` 里一直等（终端等人输入）。如果它自己不监听取消，
    Ctrl-C 就传不进来——所以这里用 ``asyncio.wait`` 同时等"回答"与"取消"，
    取消先到就取消审批任务并抛 ``CancelError``。
    """
    ask_task = asyncio.ensure_future(approver.ask(request))
    cancel_task = asyncio.ensure_future(ctx.cancel.wait())
    try:
        done, _pending = await asyncio.wait(
            {ask_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if cancel_task in done and ask_task not in done:
            ask_task.cancel()
            await _silence(ask_task)
            raise CancelError(cancel_task.result() or "cancelled")
        return ask_task.result()
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
            await _silence(cancel_task)
        if not ask_task.done():
            # 外部强制取消（CancelledError 打穿这里）时审批器还在等回答：不收掉它，
            # 队列式审批器里就留下一个"僵尸请求"——面板还在显示、F1 还会"批准"它。
            ask_task.cancel()
            await _silence(ask_task)


async def _silence(task: asyncio.Task[Any]) -> None:
    """回收一个已取消的任务，不让它的异常冒出来。"""
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


def _resolved_paths(decision: Decision) -> tuple[str, ...]:
    """判定实际检查的规范化路径（``Decision.targets`` 里是路径的部分）。

    只对声明了 ``path_args`` 的工具有意义；opaque 工具（如 ``bash``）没有路径，
    这里返回空元组，工具按原样使用自己的参数。
    """
    return tuple(decision.targets)


def _split_targets(
    targets: tuple[str, ...], requested_hosts: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """把 ``Decision.targets`` 拆回 ``(路径, 主机)``。

    ``PermissionEngine._targets`` 把"规范化路径 + 原始主机名"拼在同一个元组里，
    **按个数拆是错的**——越界路径会被筛掉一部分（``remaining``），个数对不上。
    按"是不是请求里声明的主机"拆，才与引擎自己的切分一致。
    """
    hosts = set(requested_hosts)
    paths = tuple(item for item in targets if item not in hosts)
    granted_hosts = tuple(item for item in targets if item in hosts)
    return paths, granted_hosts


def _sandbox_policy(
    ctx: ToolContext,
    args: dict[str, Any],
    granted: tuple[str, ...],
    resolved_paths: tuple[str, ...],
) -> SandboxPolicy | None:
    """由判定结论 + ``Boundary`` 生成本次子进程沙箱策略（M6-3）。

    **规则来自判定，不来自工具自报**：判定管"这次操作该不该做"，沙箱管"这个进程
    实际上能碰什么"（能力边界第二节）。让工具说"我要读哪些路径"等于让模型自报边界，
    所以这里只吃判定器已经给出的值——``args`` 只用来认出哪些 ``targets`` 是主机。

    **不做第二次路径解析**（M3 修过的 TOCTOU 同源）：``policy_for`` 只对**根**
    （工作区、边界内额外根、宪法层目标）做 ``normalize()``，被判定的值原样传下去。

    ``ask`` 获批时用**实际批准的值**（``granted``），不能用判定请求的全集——
    批准的是子集，放行全集等于没批准。

    没有 ``Boundary``（管道单测不经过循环）时返回 ``None``：不包装 argv，
    行为与 M5 完全一致。
    """
    boundary = getattr(ctx.engine, "boundary", None) or ctx.boundary
    if boundary is None:
        return None
    _, requested_hosts = _extract_grants(args)
    paths, hosts = _split_targets(granted if granted else resolved_paths, requested_hosts)
    return policy_for(
        boundary,
        granted_paths=paths,
        granted_hosts=hosts,
        extra_roots=tuple(getattr(ctx.engine, "extra_roots", ())),
        constitutional_extra=tuple(getattr(ctx.engine, "constitutional_extra", ())),
    )


def _command_text(tool: Tool, args: dict[str, Any]) -> str | None:
    """这次调用**实际会执行的命令文本**（审批提示 / 钩子 / 副作用记账用）。

    D1：``read-only`` 档位下审批提示必须展示**完整命令**——摘要会让人无法判断
    这条命令是否只读。默认只取已知的 ``command`` 参数（``bash`` 的形状），不猜别的；
    工具可以用 ``Tool.command_of`` **声明**怎么从参数得到它真正要跑的命令
    （自造工具 L2 用它给出渲染后的命令——否则人批准时看不到它真正要跑什么）。
    声明自己抛异常时按"拿不到"处理，不影响本次调用。
    """
    if tool.command_of is not None:
        try:
            declared = tool.command_of(args)
        except Exception:  # noqa: BLE001 —— 声明只是给人看的，取不到就按没有处理
            return None
        return declared if isinstance(declared, str) and declared else None
    value = args.get("command")
    return value if isinstance(value, str) and value else None


def _record_side_effect(
    call: ToolCallBlock,
    tool: Tool,
    args: dict[str, Any],
    ctx: ToolContext,
    result: ToolResult,
) -> None:
    """写一条（及有快照时的 ``SnapshotEvent``）副作用事件。

    只在**操作真的成功**时记：被拒绝、失败、取消的操作没有副作用。
    只有 metadata 里带着**有效写前快照**（``snapshot_ref`` 非空、路径与元信息齐全）时
    才记 ``reversible=True`` + ``snapshot_ref``，并先追加 ``SnapshotEvent``；
    无快照（``bash`` 的 ``process_spawn``、未注入 ``SnapshotStore`` 的写）仍如实记
    ``reversible=False``——提前假装可逆会让审计与 undo 失真。

    工具声明 ``side_effects=False`` 时**一条都不记**（如实声明：注册类元工具不碰
    工作区、不起进程；否则按 ``exec`` 会记一条"启动了进程"的假事实）。
    """
    if ctx.record is None or tool.access is None or not tool.side_effects:
        return
    action = tool.access.action
    metadata = result.metadata or {}
    sha256_after = ""  # 只有文件写操作有"写入后的内容指纹"
    if action == "write":
        kind = "file_edit" if tool.name == "edit_file" else "file_write"
        target_value = metadata.get("path", "")
        target = str(target_value) if target_value else next(
            (str(args[name]) for name in tool.access.path_args if name in args), ""
        )
        sha256_after = _sha256_after_from_metadata(metadata)
        snapshot = _snapshot_from_metadata(metadata, ctx.snapshot_store)
        if snapshot is not None:
            path, ref, existed, bytes_before = snapshot
            ctx.record(
                SnapshotEvent(
                    agent_id=ctx.agent_id,
                    parent_id=ctx.parent_id,
                    tool_call_id=call.id,
                    path=path,
                    ref=ref,
                    existed=existed,
                    bytes_before=bytes_before,
                )
            )
            ctx.record(
                SideEffectEvent(
                    agent_id=ctx.agent_id,
                    parent_id=ctx.parent_id,
                    tool_call_id=call.id,
                    tool_name=tool.name,
                    kind=kind,  # type: ignore[arg-type]
                    target=target,
                    reversible=True,
                    snapshot_ref=ref,
                    sha256_after=sha256_after,
                )
            )
            return
    elif action == "exec":
        kind = "process_spawn"
        target = _command_text(tool, args) or tool.name
    else:
        return  # 读操作没有副作用需要记
    ctx.record(
        SideEffectEvent(
            agent_id=ctx.agent_id,
            parent_id=ctx.parent_id,
            tool_call_id=call.id,
            tool_name=tool.name,
            kind=kind,  # type: ignore[arg-type]
            target=target,
            reversible=False,
            sha256_after=sha256_after,
        )
    )


def _sha256_after_from_metadata(metadata: dict[str, Any]) -> str:
    """取工具自述的"写入后内容指纹"；不是 64 位十六进制就当没有（不采信自述）。"""
    value = metadata.get("sha256_after")
    if not isinstance(value, str) or len(value) != 64:
        return ""
    if any(ch not in "0123456789abcdef" for ch in value):
        return ""
    return value


def _snapshot_from_metadata(
    metadata: dict[str, Any],
    store: SnapshotStore | None,
) -> tuple[Path, str, bool, int] | None:
    """从工具 metadata 取写前快照信息；字段不全、类型不对或存储里查不到时返回 ``None``。

    "可逆"是审计与 undo 的依据，不能只凭工具的**自述**：管线会向 ``SnapshotStore``
    核对这个 ref 确实存在（没有注入存储、或清单损坏读不出来，一律按无快照处理）。
    """
    ref = metadata.get("snapshot_ref")
    path = metadata.get("path")
    existed = metadata.get("existed")
    bytes_before = metadata.get("bytes_before")
    if not isinstance(ref, str) or not ref:
        return None
    if not isinstance(path, Path):
        return None
    if not isinstance(existed, bool):
        return None
    if not isinstance(bytes_before, int) or isinstance(bytes_before, bool):
        return None
    if store is None:
        return None
    try:
        if not store.exists(ref):
            return None
    except SnapshotError:
        return None
    return path, ref, existed, bytes_before


def _infer_output_kind(tool: Tool, result: ToolResult) -> OutputKind:
    """推断输出类型：错误信息最小，文件内容最大，其余按命令输出。

    **错误信息的上限应最小**——模型需要的是错误原因，不是整段堆栈；
    原因通常在首尾几行，中间可以丢。
    """
    if result.is_error:
        return "error"
    if tool.access is not None and tool.access.action == "read":
        return "file"
    return "command"


def _spill_full_output(call: ToolCallBlock, content: str, directory: Any) -> str | None:
    """把完整输出落盘，返回路径（失败时返回 ``None``，不影响主流程）。

    让模型知道"还有内容我没看到，在哪里能读到"——
    这比单纯截断更有用：它可以自己决定要不要去读完整内容。
    """
    try:
        from pathlib import Path as _Path

        base = _Path(directory)
        base.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            # 会话临时目录按约定是私有的（0o700）；写完整工具输出可能含敏感内容。
            os.chmod(base, 0o700)
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in call.id)
        target = base / f"{call.name}-{safe_id}.txt"
        target.write_text(content, encoding="utf-8")
        return str(target)
    except OSError:
        # 落盘失败不该让工具调用失败——只是模型拿不到"完整内容在哪"这个提示。
        return None
