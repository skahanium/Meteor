"""M3-4 审批接缝：批准的是具体值、只对这一次有效、失败即拒绝。

最重要的三条：
* **不记住**：同一个调用重试一次、或者碰另一个路径，都要重新 ask；
* **失败即拒绝**：没有回答者、回答者抛异常、返回垃圾、批准了请求之外的值——一律拒绝；
* **不阻塞取消**：审批等待必须监听 ``ctx.cancel``，否则 Ctrl-C 传不进来。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.permission.approval import (
    ApprovalRequest,
    ApprovalResponse,
    Approver,
    DenyAllApprover,
)
from meteor.tools import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult, execute_tool_call
from meteor.types import Boundary, PermissionDecisionEvent, SandboxMode, ToolCallBlock


class CountingTool:
    def __init__(self, name: str = "probe") -> None:
        self.calls = 0
        self.seen_grants: tuple[str, ...] | None = None

        async def run(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            self.calls += 1
            self.seen_grants = ctx.grants
            return ToolResult(content="EXECUTED")

        self.tool = Tool(
            name=name,
            description="计数探针",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            execute=run,
            access=ToolAccess(action="read", path_args=("path",)),
        )


class ApproveAll:
    """批准请求的全部值（规范化后的具体值）。"""

    def __init__(self, approver: str = "scripted") -> None:
        self.name = approver

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(True, request.targets, self.name)


class ScriptedApprover:
    """按剧本回答；记录被问了几次、每次问的是什么。

    剧本里的 ``ApprovalResponse`` 若 **没有** 指定 ``targets``，默认回批请求的全部值——
    **不能手写原始路径**：引擎会把 ``/etc/hosts`` 规范化成 ``/private/etc/hosts``，
    手写的原始值不在请求范围内，会被正确地按"批准了请求之外的值"拒绝。
    """

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> Any:
        self.requests.append(request)
        if not self._responses:
            return ApprovalResponse(approved=False, approver="scripted")
        response = self._responses.pop(0)
        if isinstance(response, ApprovalResponse) and response.approved and not response.targets:
            return ApprovalResponse(True, request.targets, response.approver)
        return response


class BoomApprover:
    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        raise RuntimeError("审批器炸了")


class SlowApprover:
    """慢但会回答——审批不该被判定超时误伤。"""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        await asyncio.sleep(self._seconds)
        return ApprovalResponse(approved=True, targets=request.targets, approver="slow")



def _decision(recorded: list[Any]) -> Any:
    """取第一条判定事件。

    M7-11 起 ``ask`` 路径在判定事件之前还会记 ``approval_requested`` /
    ``approval_resolved``（前端待批准队列用），这里只关心判定事件本身。
    """
    return next(e for e in recorded if isinstance(e, PermissionDecisionEvent))

def make_ctx(
    workspace: Path,
    *,
    engine: Any,
    approver: Any | None = None,
    recorded: list[Any] | None = None,
    cancel: CancelToken | None = None,
    lock: Any | None = None,
    mode: SandboxMode = "workspace-write",
) -> ToolContext:
    record: Any = None
    if recorded is not None:
        def _record(event: Any) -> Any:
            recorded.append(event)
            return event
        record = _record
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=cancel if cancel is not None else CancelToken(),
        boundary=Boundary(workspace=workspace, mode=mode),
        engine=engine,
        approver=approver,
        approval_lock=lock,
        record=record,
    )


def ask_engine(workspace: Path) -> PermissionEngine:
    """一个对工作区外路径一律 ask 的真实判定器。"""
    return PermissionEngine(boundary=Boundary(workspace=workspace), rules=RuleSet())


def resolved(path: str) -> str:
    """引擎返回的是**规范化后的具体值**（macOS 上 /etc 是符号链接 → /private/etc）。

    断言必须与它比较：手写原始路径会误判成"批错了值"。
    """
    return str(Path(path).resolve())


def call(path: str) -> ToolCallBlock:
    return ToolCallBlock(id="c1", name="probe", arguments_raw=f'{{"path": "{path}"}}')


# --------------------------------------------------------------------------- #
# 协议形状
# --------------------------------------------------------------------------- #


class TestProtocol:
    def test_deny_all_approver_satisfies_the_approver_protocol(self) -> None:
        approver = DenyAllApprover()
        assert isinstance(approver, Approver)

    async def test_deny_all_returns_rejection_immediately(self) -> None:
        response = await DenyAllApprover().ask(
            ApprovalRequest("bash", "exec", ("/etc/hosts",), "越界")
        )
        assert response.approved is False
        assert response.targets == ()
        assert response.approver == "deny-all"

    def test_approval_response_defaults_to_no_targets(self) -> None:
        assert ApprovalResponse(approved=False).targets == ()


# --------------------------------------------------------------------------- #
# 批准的是具体值，只对这一次有效
# --------------------------------------------------------------------------- #


class TestApproveConcreteValues:
    async def test_approved_operation_executes_with_grants(self, tmp_path: Path) -> None:
        probe = CountingTool()
        approver = ScriptedApprover([ApprovalResponse(True, (), "scripted")])
        recorded: list[Any] = []
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver, recorded=recorded),
        )
        assert probe.calls == 1
        assert result.content == "EXECUTED"
        assert probe.seen_grants == (resolved("/etc/hosts"),)
        assert _decision(recorded).approver == "scripted"

    async def test_grants_contain_only_approved_values(self, tmp_path: Path) -> None:
        """用户可以只批准一部分——grants 里只有实际批准的那几个。"""
        probe = CountingTool()
        approver = ScriptedApprover([ApprovalResponse(True, (), "scripted")])
        await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver),
        )
        assert probe.seen_grants == (resolved("/etc/hosts"),)

    async def test_approving_outside_request_is_rejected(self, tmp_path: Path) -> None:
        """批准了请求之外的值等于没批准——不能靠"批错"绕过。"""
        probe = CountingTool()
        approver = ScriptedApprover([ApprovalResponse(True, ("/etc/shadow",), "scripted")])
        recorded: list[Any] = []
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver, recorded=recorded),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "不在请求范围内" in result.content

    async def test_second_path_needs_fresh_approval(self, tmp_path: Path) -> None:
        """批准 foo.json 后碰 bar.json 必须重新 ask——不扩大。"""
        probe = CountingTool()
        approver = ScriptedApprover([
            ApprovalResponse(True, (), "scripted"),
            ApprovalResponse(False, (), "scripted"),
        ])
        ctx = make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver)
        registry = ToolRegistry((probe.tool,))

        first = await execute_tool_call(call("/etc/hosts"), registry, ctx)
        second = await execute_tool_call(call("/etc/passwd"), registry, ctx)

        assert first.is_error is False
        assert second.is_error is True
        assert probe.calls == 1
        assert len(approver.requests) == 2, "第二个路径必须重新问"

    async def test_retry_of_same_call_asks_again(self, tmp_path: Path) -> None:
        """同一个调用重试一次也要重新 ask——不记住。"""
        probe = CountingTool()
        approver = ScriptedApprover([
            ApprovalResponse(True, (), "scripted"),
            ApprovalResponse(False, (), "scripted"),
        ])
        ctx = make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver)
        registry = ToolRegistry((probe.tool,))

        await execute_tool_call(call("/etc/hosts"), registry, ctx)
        await execute_tool_call(call("/etc/hosts"), registry, ctx)

        assert len(approver.requests) == 2, "批准只对这一次有效"
        assert probe.calls == 1

    async def test_grants_do_not_leak_into_context(self, tmp_path: Path) -> None:
        """授权只进本次调用的上下文——原上下文不变，不写回规则集。"""
        probe = CountingTool()
        approver = ScriptedApprover([ApprovalResponse(True, (), "scripted")])
        ctx = make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver)
        await execute_tool_call(call("/etc/hosts"), ToolRegistry((probe.tool,)), ctx)
        assert ctx.grants == (), "原上下文不能被授权污染"
        assert probe.seen_grants == (resolved("/etc/hosts"),)


# --------------------------------------------------------------------------- #
# 失败即拒绝
# --------------------------------------------------------------------------- #


class TestFailClosed:
    async def test_no_approver_denies(self, tmp_path: Path) -> None:
        probe = CountingTool()
        recorded: list[Any] = []
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=None, recorded=recorded),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "没有可用的审批者" in result.content
        assert _decision(recorded).verdict == "ask"

    async def test_deny_all_approver_denies(self, tmp_path: Path) -> None:
        probe = CountingTool()
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=DenyAllApprover()),
        )
        assert probe.calls == 0
        assert result.is_error is True

    async def test_approver_exception_denies(self, tmp_path: Path) -> None:
        probe = CountingTool()
        recorded: list[Any] = []
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=BoomApprover(), recorded=recorded),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "审批过程出错" in result.content
        assert "这不是你的错" in result.content

    @pytest.mark.parametrize("garbage", [None, {"approved": True}, "yes", 42])
    async def test_garbage_response_denies(self, tmp_path: Path, garbage: Any) -> None:
        """返回格式错误按"没有结论"处理，而不是"按默认值"。"""
        probe = CountingTool()
        approver = ScriptedApprover([garbage])
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "无法识别的结果" in result.content

    async def test_user_rejection_says_only_this_time(self, tmp_path: Path) -> None:
        probe = CountingTool()
        approver = ScriptedApprover([ApprovalResponse(False, (), "scripted")])
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver),
        )
        assert probe.calls == 0
        assert "仅本次" in result.content
        assert "不要换个说法重试" in result.content

    async def test_approval_is_not_subject_to_decision_timeout(self, tmp_path: Path) -> None:
        """审批等得比判定超时久也该成功——两个超时语义不同（D4）。"""
        probe = CountingTool()
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=SlowApprover(0.12)),
            decision_timeout=0.02,
        )
        assert probe.calls == 1, "判定超时不该套到人工审批上"
        assert result.is_error is False


# --------------------------------------------------------------------------- #
# 记账：判定耗时与审批耗时分开
# --------------------------------------------------------------------------- #


class TestAccounting:
    async def test_decide_and_approve_ms_are_separate(self, tmp_path: Path) -> None:
        """判定快、等人久——两个数字必须差得很远（ADR-0018 决定四）。"""
        probe = CountingTool()
        approver = SlowApprover(0.15)
        recorded: list[Any] = []
        await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver, recorded=recorded),
        )
        event = _decision(recorded)
        assert isinstance(event, PermissionDecisionEvent)
        assert event.approve_ms >= 100, f"审批耗时没记上：{event.approve_ms}ms"
        assert event.decide_ms < event.approve_ms
        assert event.verdict == "ask"
        assert event.approver == "slow"

    async def test_no_approval_means_zero_approve_ms(self, tmp_path: Path) -> None:
        probe = CountingTool()
        recorded: list[Any] = []
        await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=None, recorded=recorded),
        )
        assert _decision(recorded).approve_ms == 0

    async def test_allow_path_has_no_approval(self, tmp_path: Path) -> None:
        """边界内操作根本不进审批——零打扰。"""
        probe = CountingTool()
        approver = ScriptedApprover([])
        recorded: list[Any] = []
        await execute_tool_call(
            call(str(tmp_path / "a.py")), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver, recorded=recorded),
        )
        assert probe.calls == 1
        assert approver.requests == [], "边界内不该问人"
        assert _decision(recorded).verdict == "allow"
        assert _decision(recorded).approve_ms == 0


# --------------------------------------------------------------------------- #
# 取消
# --------------------------------------------------------------------------- #


class TestCancellation:
    async def test_cancel_during_approval_propagates(self, tmp_path: Path) -> None:
        """审批等待中取消必须向上透传——循环会补齐 tool_call_id。"""
        token = CancelToken()

        class HangingApprover:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                token.cancel("用户按下 Ctrl-C")
                await asyncio.sleep(10)
                return ApprovalResponse(approved=True)

        probe = CountingTool()
        with pytest.raises((CancelError, asyncio.CancelledError)):
            await asyncio.wait_for(
                execute_tool_call(
                    call("/etc/hosts"), ToolRegistry((probe.tool,)),
                    make_ctx(tmp_path, engine=ask_engine(tmp_path),
                             approver=HangingApprover(), cancel=token),
                ),
                timeout=2.0,
            )
        assert probe.calls == 0

    async def test_already_cancelled_context_rejects_before_approval(self, tmp_path: Path) -> None:
        token = CancelToken()
        token.cancel("已取消")
        approver = ScriptedApprover([ApprovalResponse(True, ("/etc/hosts",))])
        probe = CountingTool()
        with pytest.raises(CancelError):
            await execute_tool_call(
                call("/etc/hosts"), ToolRegistry((probe.tool,)),
                make_ctx(tmp_path, engine=ask_engine(tmp_path),
                         approver=approver, cancel=token),
            )
        assert probe.calls == 0
        assert approver.requests == [], "已取消时不该问人"


# --------------------------------------------------------------------------- #
# 并发：同一批的多个 ask 必须串行
# --------------------------------------------------------------------------- #


class TestSerialization:
    async def test_parallel_asks_are_serialized_by_lock(self, tmp_path: Path) -> None:
        """同一批并行工具的多个 ask 必须串行——否则提示会叠在一起。"""
        order: list[str] = []
        overlap = {"max": 0, "current": 0}

        class TrackingApprover:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                overlap["current"] += 1
                overlap["max"] = max(overlap["max"], overlap["current"])
                order.append(request.targets[0] if request.targets else "?")
                await asyncio.sleep(0.02)
                overlap["current"] -= 1
                return ApprovalResponse(False, (), "tracking")

        probe = CountingTool()
        lock = asyncio.Lock()
        registry = ToolRegistry((probe.tool,))

        async def run_one(target: str) -> Any:
            return await execute_tool_call(
                ToolCallBlock(id=f"c-{target}", name="probe",
                              arguments_raw=f'{{"path": "{target}"}}'),
                registry,
                make_ctx(tmp_path, engine=ask_engine(tmp_path),
                         approver=TrackingApprover(), lock=lock),
            )

        await asyncio.gather(run_one("/etc/hosts"), run_one("/etc/passwd"))
        assert overlap["max"] == 1, "两个 ask 同时在跑——提示会叠在一起"

    async def test_without_lock_approvers_may_overlap(self, tmp_path: Path) -> None:
        """对照：不传锁时确实会并发——证明锁真的在起作用。"""
        overlap = {"max": 0, "current": 0}

        class TrackingApprover:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                overlap["current"] += 1
                overlap["max"] = max(overlap["max"], overlap["current"])
                await asyncio.sleep(0.02)
                overlap["current"] -= 1
                return ApprovalResponse(False, (), "tracking")

        probe = CountingTool()
        registry = ToolRegistry((probe.tool,))

        async def run_one(target: str) -> Any:
            return await execute_tool_call(
                ToolCallBlock(id=f"c-{target}", name="probe",
                              arguments_raw=f'{{"path": "{target}"}}'),
                registry,
                make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=TrackingApprover()),
            )

        await asyncio.gather(run_one("/etc/hosts"), run_one("/etc/passwd"))
        assert overlap["max"] == 2


# --------------------------------------------------------------------------- #
# 审批事件成对（M7-11）
# --------------------------------------------------------------------------- #


class TestApprovalEvents:
    """``approval_requested`` 与 ``approval_resolved`` 必须成对——前端靠它们撤掉"等待批准"。"""

    @staticmethod
    def _kinds(recorded: list[Any]) -> list[str]:
        return [e.event_type for e in recorded if e.event_type.startswith("approval_")]

    async def test_approver_exception_still_resolves_the_request(self, tmp_path: Path) -> None:
        """审批器自己抛异常：请求已发出，必须补一条 ``approval_resolved``（否则永远停在等待批准）。"""
        recorded: list[Any] = []
        probe = CountingTool()
        result = await execute_tool_call(
            call("/etc/hosts"), ToolRegistry((probe.tool,)),
            make_ctx(
                tmp_path, engine=ask_engine(tmp_path), approver=BoomApprover(), recorded=recorded
            ),
        )
        assert result.is_error and probe.calls == 0
        assert self._kinds(recorded) == ["approval_requested", "approval_resolved"]
        resolved_event = next(e for e in recorded if e.event_type == "approval_resolved")
        assert resolved_event.approved is False and resolved_event.approver == "error"

    async def test_cancel_during_approval_records_cancelled_resolution(self, tmp_path: Path) -> None:
        """等回答时被取消：``approval_resolved(approver="cancelled")`` 与请求成对。"""
        token = CancelToken()
        recorded: list[Any] = []

        class HangingApprover:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                token.cancel("用户按下 Ctrl-C")
                await asyncio.sleep(10)
                return ApprovalResponse(approved=True)

        probe = CountingTool()
        with pytest.raises((CancelError, asyncio.CancelledError)):
            await asyncio.wait_for(
                execute_tool_call(
                    call("/etc/hosts"), ToolRegistry((probe.tool,)),
                    make_ctx(
                        tmp_path, engine=ask_engine(tmp_path), approver=HangingApprover(),
                        cancel=token, recorded=recorded,
                    ),
                ),
                timeout=2.0,
            )
        assert self._kinds(recorded) == ["approval_requested", "approval_resolved"]
        resolved_event = next(e for e in recorded if e.event_type == "approval_resolved")
        assert resolved_event.approver == "cancelled"

    async def test_cancel_while_waiting_for_the_lock_is_cooperative_and_leaves_no_orphan(
        self, tmp_path: Path
    ) -> None:
        """另一个智能体占着审批锁时：等锁必须能被协作取消打断，且不留孤儿的 resolved。

        请求在取到锁之后才发出——等锁期间被取消，既不记请求也不记回答。
        """
        token = CancelToken()
        recorded: list[Any] = []
        lock = asyncio.Lock()
        await lock.acquire()  # 锁被别的智能体的审批占着
        approver = ScriptedApprover([ApprovalResponse(True, (), "scripted")])
        probe = CountingTool()
        task = asyncio.create_task(
            execute_tool_call(
                call("/etc/hosts"), ToolRegistry((probe.tool,)),
                make_ctx(
                    tmp_path, engine=ask_engine(tmp_path), approver=approver,
                    recorded=recorded, cancel=token, lock=lock,
                ),
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
        token.cancel("用户按下 Ctrl-C")
        with pytest.raises((CancelError, asyncio.CancelledError)):
            await asyncio.wait_for(task, 2.0)
        lock.release()
        assert self._kinds(recorded) == [], "请求还没发出：既不记请求也不记回答"
        assert approver.requests == [] and probe.calls == 0
        assert not lock.locked()


# --------------------------------------------------------------------------- #
# 审批请求的内容
# --------------------------------------------------------------------------- #


class TestRequestContent:
    async def test_request_carries_concrete_normalized_targets(self, tmp_path: Path) -> None:
        approver = ScriptedApprover([ApprovalResponse(False, (), "scripted")])
        probe = CountingTool()
        await execute_tool_call(
            call("/etc/./hosts"), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=ask_engine(tmp_path), approver=approver),
        )
        request = approver.requests[0]
        assert request.targets == (resolved("/etc/hosts"),)
        assert request.tool_name == "probe"
        assert request.action == "read"

    async def test_request_carries_mode_and_command(self, tmp_path: Path) -> None:
        """只读档位与完整命令要传给审批器（D1 的提示需要）。"""
        approver = ScriptedApprover([ApprovalResponse(False, (), "scripted")])

        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="x")

        tool = Tool(
            name="bash",
            description="bash",
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
            execute=run,
            access=ToolAccess(action="exec", opaque=True),
        )
        engine = PermissionEngine(
            boundary=Boundary(workspace=tmp_path, mode="read-only"), rules=RuleSet()
        )
        await execute_tool_call(
            ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "rm -rf /"}'),
            ToolRegistry((tool,)),
            make_ctx(tmp_path, engine=engine, approver=approver, mode="read-only"),
        )
        request = approver.requests[0]
        assert request.mode == "read-only"
        assert request.command == "rm -rf /"

    async def test_read_only_write_is_denied_not_asked(self, tmp_path: Path) -> None:
        """只读档位下写操作一律 deny，不开放申请通道（D1）。"""
        approver = ScriptedApprover([ApprovalResponse(True, ("x",), "scripted")])

        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="WROTE")

        tool = Tool(
            name="write_file",
            description="写",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            execute=run,
            access=ToolAccess(action="write", path_args=("path",)),
        )
        engine = PermissionEngine(
            boundary=Boundary(workspace=tmp_path, mode="read-only"), rules=RuleSet()
        )
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="write_file",
                          arguments_raw=f'{{"path": "{tmp_path / "a.py"}"}}'),
            ToolRegistry((tool,)),
            make_ctx(tmp_path, engine=engine, approver=approver),
        )
        assert result.is_error is True
        assert approver.requests == [], "只读档位下写操作不该走审批"
