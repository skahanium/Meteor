"""M3-3 管道接入判定，失效即拒绝（ADR-0006 最硬的一条）。

最高验收标准：**判定崩溃 / 超时 / 返回垃圾，一律拒绝该次操作，会话继续不卡死。**

每条注入都断言三件事：
（a）工具的 ``execute`` **一次都没被调用**（用计数器，不是靠读文案）；
（b）返回的是配对的 ``ToolResultBlock``（不是异常）——否则循环会留下悬空 ``tool_call_id``;
（c）日志里有 ``verdict="error"`` 的判定事件。
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any, cast

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.permission import AccessRequest, Decision, PermissionEngine, RuleSet
from meteor.tools import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult, execute_tool_call
from meteor.types import Boundary, PermissionDecisionEvent, ToolCallBlock


class CountingTool:
    """记录 execute 被调用了几次——断言"没被执行"必须靠计数，不能靠文案。"""

    def __init__(self, name: str = "probe", access: ToolAccess | None = None) -> None:
        self.calls = 0

        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            self.calls += 1
            return ToolResult(content="EXECUTED")

        self.tool = Tool(
            name=name,
            description="计数探针",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            execute=run,
            access=access,
        )


def make_ctx(
    workspace: Path,
    *,
    engine: Any | None = None,
    recorded: list[Any] | None = None,
) -> ToolContext:
    record: Callable[[Any], Any] | None = None
    if recorded is not None:
        def _record(event: Any) -> Any:
            recorded.append(event)
            return event
        record = _record
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=CancelToken(),
        boundary=Boundary(workspace=workspace),
        engine=engine,
        record=record,
    )


def call(name: str = "probe", args: str = '{"path": "a.py"}') -> ToolCallBlock:
    return ToolCallBlock(id="c1", name=name, arguments_raw=args)


# --------------------------------------------------------------------------- #
# 判定器替身
# --------------------------------------------------------------------------- #


class BoomEngine:
    """判定时抛异常。"""

    def decide(self, request: AccessRequest) -> Decision:
        raise RuntimeError("判定器内部炸了")


class GarbageEngine:
    """返回各种格式错误的结果。"""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def decide(self, request: AccessRequest) -> Any:
        return self._payload


class HangEngine:
    """纯 CPU 忙等——``wait_for`` 拦不住它，只有 ``to_thread`` 能（ADR-0018 D7）。

    **不用真的死循环**：线程无法强杀，真死循环会在测试结束后继续占满一个核、
    拖垮整个 pytest 进程。这里用一个带停止开关的忙等——对管道的考验完全一样
    （同样是纯 CPU、同样不会被 ``wait_for`` 中断），但测试能干净收场。
    """

    def __init__(self) -> None:
        self.stop = threading.Event()

    def decide(self, request: AccessRequest) -> Decision:
        while not self.stop.is_set():
            pass
        return Decision(verdict="allow", reason="已停止")


class SlowEngine:
    """睡过超时（对照用：能被中断的"慢"与不能中断的死循环）。"""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds

    def decide(self, request: AccessRequest) -> Decision:
        time.sleep(self._seconds)
        return Decision(verdict="allow", reason="慢但给了结论")


class FixedEngine:
    def __init__(self, decision: Decision) -> None:
        self._decision = decision

    def decide(self, request: AccessRequest) -> Decision:
        return self._decision


# --------------------------------------------------------------------------- #
# 失效即拒绝
# --------------------------------------------------------------------------- #


class TestFailClosed:
    @pytest.mark.parametrize(
        "engine",
        [BoomEngine(), GarbageEngine(None), GarbageEngine({"verdict": "allow"}),
         GarbageEngine("allow"), GarbageEngine(42),
         GarbageEngine(Decision(verdict=cast(Any, "maybe"), reason="不存在的结论"))],
        ids=["抛异常", "None", "dict", "str", "int", "未知verdict"],
    )
    async def test_broken_engine_denies_without_executing(
        self, tmp_path: Path, engine: Any
    ) -> None:
        """（a）工具没被执行 （b）返回配对结果块而非异常 （c）记 verdict=error。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)), make_ctx(tmp_path, engine=engine, recorded=recorded)
        )

        assert probe.calls == 0, "判定失效时工具绝不能被执行"
        assert result.tool_call_id == "c1", "必须返回配对的结果块，否则 tool_call_id 会悬空"
        assert result.is_error is True
        assert "操作未执行" in result.content
        assert "这不是你的错" in result.content
        assert [e for e in recorded if isinstance(e, PermissionDecisionEvent)]
        assert recorded[0].verdict == "error"

    async def test_garbage_verdict_is_not_treated_as_allow(self, tmp_path: Path) -> None:
        """返回 dict {"verdict": "allow"} 不能被当成放行——按"没有结论"处理。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=GarbageEngine({"verdict": "allow"})),
        )
        assert probe.calls == 0
        assert result.is_error is True

    async def test_engine_exception_does_not_propagate(self, tmp_path: Path) -> None:
        """判定器抛异常绝不能向上传播——那会打断循环。"""
        probe = CountingTool()
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)), make_ctx(tmp_path, engine=BoomEngine())
        )
        assert result.is_error is True
        assert "RuntimeError" in result.content

    async def test_hanging_engine_times_out_fast(self, tmp_path: Path) -> None:
        """纯 CPU 忙等：0.05 秒超时后拒绝，整个调用远小于 1 秒返回（不真睡 5 秒）。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        engine = HangEngine()
        recorded: list[Any] = []
        try:
            started = time.perf_counter()
            result = await execute_tool_call(
                call(), ToolRegistry((probe.tool,)),
                make_ctx(tmp_path, engine=engine, recorded=recorded),
                decision_timeout=0.05,
            )
            elapsed = time.perf_counter() - started

            assert probe.calls == 0
            assert result.is_error is True
            assert "未给出结论" in result.content
            assert elapsed < 1.0, f"超时没有真的生效（耗时 {elapsed:.2f}s）"
            assert recorded[0].verdict == "error"
        finally:
            engine.stop.set()  # 让被判定的线程自行退出，不留后台忙等

    async def test_slow_but_answering_engine_within_timeout_passes(self, tmp_path: Path) -> None:
        """对照：慢但给出结论、且在超时内——正常放行。超时不能误伤正常判定。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=SlowEngine(0.01)),
            decision_timeout=1.0,
        )
        assert probe.calls == 1
        assert result.content == "EXECUTED"

    async def test_slow_engine_beyond_timeout_is_denied(self, tmp_path: Path) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=SlowEngine(0.3)),
            decision_timeout=0.05,
        )
        assert probe.calls == 0
        assert result.is_error is True


class TestVerdicts:
    async def test_allow_executes_and_records(self, tmp_path: Path) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=FixedEngine(Decision("allow", "边界内")), recorded=recorded),
        )
        assert probe.calls == 1
        assert result.is_error is False
        assert recorded[0].verdict == "allow"
        assert recorded[0].tool_name == "probe"
        assert recorded[0].action == "read"

    async def test_deny_blocks_and_says_only_this_time(self, tmp_path: Path) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(
                tmp_path,
                engine=FixedEngine(Decision("deny", "宪法层", targets=("/x",))),
                recorded=recorded,
            ),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "仅本次" in result.content
        assert recorded[0].verdict == "deny"
        assert recorded[0].targets == ("/x",)

    async def test_ask_without_approver_denies(self, tmp_path: Path) -> None:
        """M3-4 之前没有审批者：ask 一律拒绝（失败即关闭），会话继续。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(
                tmp_path,
                engine=FixedEngine(Decision("ask", "越界", targets=("/etc/hosts",))),
                recorded=recorded,
            ),
        )
        assert probe.calls == 0
        assert result.is_error is True
        assert "一次性批准" in result.content
        assert recorded[0].verdict == "ask"

    async def test_decide_and_approve_durations_recorded_separately(self, tmp_path: Path) -> None:
        """判定耗时与审批耗时分开记（ADR-0018 决定四）。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        recorded: list[Any] = []
        await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=FixedEngine(Decision("allow", "ok")), recorded=recorded),
        )
        event = recorded[0]
        assert isinstance(event, PermissionDecisionEvent)
        assert event.decide_ms >= 0
        assert event.approve_ms == 0  # 无审批


class TestNoEngineMeansNotWired:
    async def test_engine_none_skips_decision(self, tmp_path: Path) -> None:
        """``engine is None`` 表示判定未接线（M3-3 过渡态），管道照常执行。"""
        probe = CountingTool()
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)), make_ctx(tmp_path)
        )
        assert probe.calls == 1
        assert result.is_error is False

    async def test_record_none_does_not_crash(self, tmp_path: Path) -> None:
        """管道单测没有句柄（``record is None``）——记账必须判空跳过，不能崩。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=BoomEngine()),  # record 未传 → None
        )
        assert result.is_error is True
        assert probe.calls == 0


class TestRealEngineIntegration:
    async def test_workspace_path_allowed_with_zero_ask(self, tmp_path: Path) -> None:
        """边界内零打扰（最高验收标准 2）。"""
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(args=f'{{"path": "{tmp_path / "inside.py"}"}}'),
            ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=engine, recorded=recorded),
        )
        assert probe.calls == 1
        assert result.is_error is False
        assert recorded[0].verdict == "allow"

    async def test_outside_path_asks(self, tmp_path: Path) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        recorded: list[Any] = []
        await execute_tool_call(
            call(args='{"path": "/etc/hosts"}'), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=engine, recorded=recorded),
        )
        assert probe.calls == 0
        assert recorded[0].verdict == "ask"
        assert recorded[0].targets == (str(Path("/etc/hosts").resolve()),)

    async def test_constitutional_path_denied(self, tmp_path: Path) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        result = await execute_tool_call(
            call(args='{"path": "~/.ssh/id_rsa"}'), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=engine),
        )
        assert probe.calls == 0, "宪法层路径必须被拒"
        assert result.is_error is True

    async def test_undeclared_access_is_opaque_and_asks(self, tmp_path: Path) -> None:
        """未声明 access 的工具：动作类型是 ``unknown`` + opaque → **默认 ask**（M6-12）。

        "没申请越界资源"不是"可以放行"的理由——判定连它是读是写都不知道。
        只有 ``exec``（bash：明知是执行、且有沙箱包住）才能凭这一点在边界内放行。
        没有审批回答者时 ask 即拒绝，所以工具不会被调用。
        """
        probe = CountingTool(access=None)
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        recorded: list[Any] = []
        result = await execute_tool_call(
            call(), ToolRegistry((probe.tool,)),
            make_ctx(tmp_path, engine=engine, recorded=recorded),
        )
        assert recorded[0].action == "unknown"
        assert recorded[0].verdict == "ask"
        assert recorded[0].targets == ()
        assert probe.calls == 0, "ask 没有回答者 → 拒绝，工具不该被调用"
        assert result.is_error is True


class TestAccessRequestBuilding:
    def test_declared_path_args_become_request_paths(self) -> None:
        from meteor.tools.pipeline import build_access_request

        probe = CountingTool(access=ToolAccess(action="write", path_args=("path",)))
        request = build_access_request(probe.tool, {"path": "a.py"})
        assert request.action == "write"
        assert request.paths == ("a.py",)
        assert request.opaque is False

    def test_missing_path_arg_is_skipped(self) -> None:
        from meteor.tools.pipeline import build_access_request

        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        assert build_access_request(probe.tool, {}).paths == ()

    def test_opaque_declaration_is_preserved(self) -> None:
        from meteor.tools.pipeline import build_access_request

        probe = CountingTool(access=ToolAccess(action="exec", opaque=True))
        request = build_access_request(probe.tool, {})
        assert request.opaque is True
        assert request.action == "exec"

    def test_no_access_means_opaque_unknown(self) -> None:
        from meteor.tools.pipeline import build_access_request

        probe = CountingTool(access=None)
        request = build_access_request(probe.tool, {})
        assert request.opaque is True
        assert request.action == "unknown"


class TestToolAccessValidation:
    def test_path_arg_not_in_schema_is_rejected_at_construction(self) -> None:
        """参数名漂移会让判定静默失效——构造期必须大声报错（ADR-0018 决定三）。"""
        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="x")

        with pytest.raises(ValueError) as exc_info:
            Tool(
                name="bad",
                description="d",
                parameters={"type": "object", "properties": {"file": {"type": "string"}}},
                execute=run,
                access=ToolAccess(action="read", path_args=("path",)),
            )
        assert "path" in str(exc_info.value)

    def test_path_arg_without_properties_is_rejected(self) -> None:
        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="x")

        with pytest.raises(ValueError, match="properties"):
            Tool(
                name="bad",
                description="d",
                parameters={"type": "object"},
                execute=run,
                access=ToolAccess(action="read", path_args=("path",)),
            )

    def test_valid_declaration_is_accepted(self) -> None:
        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        assert probe.tool.access is not None


class TestCancellationStillPropagates:
    async def test_cancel_during_decision_propagates(self, tmp_path: Path) -> None:
        """取消必须向上透传——它是唯一允许穿透管道的异常。"""
        token = CancelToken()
        token.cancel("用户按下 Ctrl-C")

        class CancelEngine:
            def decide(self, request: AccessRequest) -> Decision:
                raise CancelError("cancelled")

        probe = CountingTool(access=ToolAccess(action="read", path_args=("path",)))
        with pytest.raises(CancelError):
            await execute_tool_call(
                call(), ToolRegistry((probe.tool,)),
                ToolContext(agent_id="root", workspace=tmp_path, cancel=token,
                            engine=CancelEngine()),
            )

    async def test_cancelled_context_is_rejected_before_decision(self, tmp_path: Path) -> None:
        token = CancelToken()
        token.cancel("已取消")
        probe = CountingTool()
        with pytest.raises(CancelError):
            await execute_tool_call(
                call(), ToolRegistry((probe.tool,)),
                ToolContext(agent_id="root", workspace=tmp_path, cancel=token),
            )
        assert probe.calls == 0


class TestBatchIsolation:
    async def test_one_failure_does_not_break_siblings(self, tmp_path: Path) -> None:
        """一批 3 个工具，第 2 个判定失效：1、3 照常执行，结果按原序返回。"""
        ok1 = CountingTool(name="ok1", access=ToolAccess(action="read", path_args=("path",)))
        bad = CountingTool(name="bad", access=ToolAccess(action="read", path_args=("path",)))
        ok3 = CountingTool(name="ok3", access=ToolAccess(action="read", path_args=("path",)))
        registry = ToolRegistry((ok1.tool, bad.tool, ok3.tool))

        engines = {
            "ok1": FixedEngine(Decision("allow", "ok")),
            "bad": BoomEngine(),
            "ok3": FixedEngine(Decision("allow", "ok")),
        }

        async def run_one(name: str) -> Any:
            return await execute_tool_call(
                ToolCallBlock(id=f"c-{name}", name=name, arguments_raw='{"path": "a.py"}'),
                registry,
                make_ctx(tmp_path, engine=engines[name]),
            )

        results = await asyncio.gather(*(run_one(n) for n in ("ok1", "bad", "ok3")))

        assert ok1.calls == 1
        assert bad.calls == 0
        assert ok3.calls == 1
        assert [r.tool_call_id for r in results] == ["c-ok1", "c-bad", "c-ok3"]
        assert [r.is_error for r in results] == [False, True, False]
