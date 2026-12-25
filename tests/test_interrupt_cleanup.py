"""M5-7 中断清理：循环 finally、清理登记簿、spill 清理、信号升级与纯文本截断保护。"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.cleanup import CleanupRegistry, abort_unfinished_turn, clear_spill_dir
from meteor.app.session_wiring import SessionStartup, start_new_session
from meteor.app.turn import (
    CTRL_C_REASON,
    FORCE_CANCEL_REASON,
    SIGTERM_REASON,
    TurnSignals,
    run_turn_with_sigint,
)
from meteor.cancel import CancelToken
from meteor.context.log import InMemoryLog
from meteor.context.recovery import validate_log
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import (
    Tool,
    ToolContext,
    ToolRegistry,
    ToolResult,
    create_builtin_registry,
)
from meteor.types import (
    AgentCancelledEvent,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    Message,
    ModelRequest,
    ModelStreamEvent,
    ToolCallBlock,
    ToolCallStartedEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
)


class _NullProvider:
    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("本测试不应调用模型")


def _agent(tmp_path: Path, provider: Any = None) -> AgentHandle:
    return AgentHandle(
        id="root",
        spec=AgentSpec(
            name="root",
            model="fake-model",
            boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_steps=10),
        ),
        model=provider if provider is not None else _NullProvider(),  # type: ignore[arg-type]
        tools=create_builtin_registry(),
    )


def _spill_tool() -> Tool:
    async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(content="x" * 30_000)

    return Tool(
        name="big_exec",
        description="d",
        parameters={"type": "object", "properties": {}},
        execute=run,
    )


def _slow_tool(started: asyncio.Event) -> Tool:
    async def run(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        started.set()
        # 故意不监听 ctx.cancel：模拟"忽略协作取消"的工具，靠二次 Ctrl-C 强制打断。
        await asyncio.sleep(30)
        return ToolResult(content="never")

    return Tool(
        name="slow",
        description="d",
        parameters={"type": "object", "properties": {}},
        execute=run,
    )


# --------------------------------------------------------------------------- #
# 1. 清理登记簿
# --------------------------------------------------------------------------- #


class TestCleanupRegistry:
    def test_runs_in_lifo_order_with_reason(self) -> None:
        registry = CleanupRegistry()
        seen: list[str] = []
        registry.register(lambda reason: seen.append(f"a:{reason}"), name="a")
        registry.register(lambda reason: seen.append(f"b:{reason}"), name="b")
        registry.run("cancelled")
        assert seen == ["b:cancelled", "a:cancelled"]

    def test_unsubscribe_prevents_callback(self) -> None:
        registry = CleanupRegistry()
        seen: list[str] = []
        unsubscribe = registry.register(seen.append)
        unsubscribe()
        unsubscribe()  # 重复反注册安全
        registry.run("x")
        assert seen == []
        assert len(registry) == 0

    def test_one_shot_second_run_does_nothing(self) -> None:
        registry = CleanupRegistry()
        calls: list[str] = []
        registry.register(calls.append)
        registry.run("first")
        registry.run("second")
        assert calls == ["first"]

    def test_callback_registered_during_run_waits_for_next_run(self) -> None:
        registry = CleanupRegistry()
        calls: list[str] = []

        def add_late(_reason: str) -> None:
            calls.append("first")
            registry.register(lambda _r: calls.append("late"))

        registry.register(add_late)
        registry.run("one")
        assert calls == ["first"]
        registry.run("two")
        assert calls == ["first", "late"]

    def test_error_isolation_records_and_continues(self) -> None:
        registry = CleanupRegistry()
        seen: list[str] = []

        def boom(_reason: str) -> None:
            raise RuntimeError("清理失败")

        registry.register(boom, name="boom")
        registry.register(seen.append, name="ok")
        registry.run("cancel")
        assert seen == ["cancel"], "一个回调失败不能阻断其余清理"
        assert len(registry.errors) == 1
        assert "boom" in registry.errors[0]
        assert "RuntimeError" in registry.errors[0]

    def test_attach_to_cancel_token_runs_on_cancel(self) -> None:
        token = CancelToken()
        registry = CleanupRegistry()
        seen: list[str] = []
        registry.register(seen.append)
        unsubscribe = registry.attach(token)
        token.cancel("用户按下 Ctrl-C")
        assert seen == ["用户按下 Ctrl-C"]
        unsubscribe()

    def test_detached_registry_does_not_run_on_cancel(self) -> None:
        token = CancelToken()
        registry = CleanupRegistry()
        seen: list[str] = []
        registry.register(seen.append)
        unsubscribe = registry.attach(token)
        unsubscribe()
        token.cancel("取消")
        assert seen == []

    def test_attach_when_already_cancelled_runs_immediately(self) -> None:
        token = CancelToken()
        token.cancel("已取消")
        registry = CleanupRegistry()
        seen: list[str] = []
        registry.register(seen.append)
        registry.attach(token)
        assert seen == ["已取消"]

    def test_agent_handle_attaches_cleanup_to_cancel_token(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        seen: list[str] = []
        agent.cleanup.register(seen.append)
        agent.cancel.cancel("取消")
        assert seen == ["取消"], "AgentHandle 默认把清理登记簿挂到取消令牌上"

    def test_replace_cancel_reattaches_cleanup(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        seen: list[str] = []
        agent.cleanup.register(seen.append)
        old = agent.cancel
        fresh = agent.replace_cancel()
        assert fresh is agent.cancel and fresh is not old
        old.cancel("旧令牌")
        assert seen == [], "旧令牌已解绑"
        fresh.cancel("新令牌")
        assert seen == ["新令牌"], "换令牌后清理仍须随取消触发"

    def test_clear_releases_callbacks(self) -> None:
        registry = CleanupRegistry()
        seen: list[str] = []
        registry.register(seen.append)
        registry.clear()
        assert len(registry) == 0
        registry.run("x")
        assert seen == []


# --------------------------------------------------------------------------- #
# 2. spill 清理
# --------------------------------------------------------------------------- #


class TestClearSpillDir:
    def test_none_and_missing_dir_are_noops(self, tmp_path: Path) -> None:
        assert clear_spill_dir(None) == 0
        assert clear_spill_dir(tmp_path / "missing") == 0

    def test_removes_files_keeps_subdirs_and_dir(self, tmp_path: Path) -> None:
        spill = tmp_path / "spill"
        spill.mkdir()
        (spill / "bash-c1.txt").write_text("full output", encoding="utf-8")
        (spill / "edit-c2.txt").write_text("full output 2", encoding="utf-8")
        sub = spill / "keep"
        sub.mkdir()
        (sub / "nested.txt").write_text("nested", encoding="utf-8")

        removed = clear_spill_dir(spill)

        assert removed == 2
        assert spill.is_dir(), "不 rmtree 目录本身"
        assert sorted(p.name for p in spill.iterdir()) == ["keep"]
        assert (sub / "nested.txt").read_text(encoding="utf-8") == "nested"

    def test_empty_dir_returns_zero(self, tmp_path: Path) -> None:
        spill = tmp_path / "spill"
        spill.mkdir()
        assert clear_spill_dir(spill) == 0


# --------------------------------------------------------------------------- #
# 3. 未收尾 turn 的兜底（幂等、零悬空）
# --------------------------------------------------------------------------- #


class TestAbortUnfinishedTurn:
    def _seed_open_turn(
        self, log: Any, *, with_tool_call: bool = False
    ) -> None:
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        if with_tool_call:
            call = ToolCallBlock(id="c1", name="bash", arguments_raw="{}")
            log.append(
                AssistantMessageEvent(
                    agent_id="root",
                    message=Message.assistant("", tool_calls=(call,)),
                    finish_reason="tool_calls",
                )
            )

    def test_pairs_tool_calls_and_writes_turn_finished(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        self._seed_open_turn(agent.log, with_tool_call=True)
        agent.status = "running"
        agent.active_tool_calls = ("c1",)

        assert abort_unfinished_turn(agent, "t1", Usage()) is True

        events = agent.log.all_events()
        assert validate_log(events) == [], "兜底后日志必须满足全部不变量"
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [r.result.tool_call_id for r in results] == ["c1"]
        assert results[0].result.is_error is True
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert len(finished) == 1
        assert finished[0].finish_reason == "error"
        assert agent.status == "error"
        assert agent.active_tool_calls == ()

    def test_idempotent_when_turn_already_finished(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        log = agent.log
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop", usage=Usage())
        )
        assert abort_unfinished_turn(agent, "t1", Usage()) is False
        finished = [e for e in log.all_events() if isinstance(e, TurnFinishedEvent)]
        assert len(finished) == 1, "已有收尾事件时绝不重复写"

    def test_without_turn_started_does_not_write_orphan_finished(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        assert abort_unfinished_turn(agent, "t-missing", Usage()) is False
        assert agent.log.all_events() == ()
        assert agent.status == "error"

    def test_only_pairs_calls_of_the_current_turn(self, tmp_path: Path) -> None:
        """上一轮遗留的工具调用不应被本轮的兜底重复配对。"""
        agent = _agent(tmp_path)
        log = agent.log
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        call = ToolCallBlock(id="old", name="bash", arguments_raw="{}")
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="cancelled")
        )
        log.append(TurnStartedEvent(agent_id="root", turn_id="t2"))

        assert abort_unfinished_turn(agent, "t2", Usage()) is True
        results = [e for e in log.all_events() if isinstance(e, ToolResultEvent)]
        assert results == [], "旧轮未配对调用不归本轮兜底处理"
        assert len([e for e in log.all_events() if isinstance(e, TurnFinishedEvent)]) == 2

    def test_log_read_failure_still_resets_status(self, tmp_path: Path) -> None:
        class BrokenLog(InMemoryLog):
            def events_for(self, agent_id: str) -> tuple[Any, ...]:
                raise RuntimeError("日志坏了")

        agent = _agent(tmp_path)
        agent.log = BrokenLog()
        agent.status = "running"
        agent.active_tool_calls = ("c1",)
        assert abort_unfinished_turn(agent, "t1", Usage()) is False
        assert agent.status == "error"
        assert agent.active_tool_calls == ()


# --------------------------------------------------------------------------- #
# 4. 真实循环的 finally 不变量（装配器 / 记账 / 注册表抛错）
# --------------------------------------------------------------------------- #


class _BoomAssembler:
    def __init__(self, inner: Any, *, fail_after: int = 0) -> None:
        self.inner = inner
        self.fail_after = fail_after
        self.calls = 0

    def assemble(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls > self.fail_after:
            raise RuntimeError("装配器炸了")
        return self.inner.assemble(*args, **kwargs)


class TestLoopFinallyInvariants:
    async def test_assembler_exception_writes_paired_turn_finished_and_reraises(
        self, tmp_path: Path
    ) -> None:
        script = parse_replies([{"text": "不会被用到"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.assembler = _BoomAssembler(agent.assembler)
                agent.add_user_message("触发装配器异常")
                with pytest.raises(RuntimeError, match="装配器炸了"):
                    await run_agent(agent, turn_id="t1")

        events = agent.log.all_events()
        assert validate_log(events) == []
        assert agent.status == "error"
        assert agent.active_tool_calls == ()
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert len(finished) == 1
        assert finished[0].finish_reason == "error"
        assert finished[0].turn_id == "t1"

    async def test_registry_narrow_exception_writes_paired_turn_finished(
        self, tmp_path: Path
    ) -> None:
        class BoomRegistry(ToolRegistry):
            def narrow(self, allowed: Any) -> ToolRegistry:
                raise ValueError("注册表坏了")

        script = parse_replies([{"text": "不会被用到"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.tools = BoomRegistry()
                agent.add_user_message("触发注册表异常")
                with pytest.raises(ValueError, match="注册表坏了"):
                    await run_agent(agent, turn_id="t1")

        events = agent.log.all_events()
        assert validate_log(events) == []
        assert agent.status == "error"
        assert [e.finish_reason for e in events if isinstance(e, TurnFinishedEvent)] == [
            "error"
        ]

    async def test_recording_failure_after_assistant_pairs_pending_tool_call(
        self, tmp_path: Path
    ) -> None:
        """助手已提议工具、记账随即抛错：finally 必须补齐配对结果 + TurnFinished。"""
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo 1"}}]},
                {"text": "永远不会走到"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                original_record = agent.record

                def flaky_record(event: Any) -> Any:
                    if isinstance(event, ToolCallStartedEvent):
                        raise RuntimeError("记账炸了")
                    return original_record(event)

                agent.record = flaky_record  # type: ignore[method-assign]
                agent.add_user_message("触发记账异常")
                with pytest.raises(RuntimeError, match="记账炸了"):
                    await run_agent(agent, turn_id="t1")

        # 恢复真实 record 不影响已落账事件；finally 里的配对结果由 flaky_record 正常记账。
        events = agent.log.all_events()
        assert validate_log(events) == [], f"兜底后仍有不变量问题：{validate_log(events)}"
        assert agent.status == "error"
        assert agent.active_tool_calls == ()
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [r.result.tool_call_id for r in results] == ["c1"]
        assert results[0].result.is_error is True
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert len(finished) == 1 and finished[0].finish_reason == "error"

    async def test_normal_turn_writes_exactly_one_turn_finished(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "正常完成"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.add_user_message("你好")
                result = await run_agent(agent, turn_id="t1")

        assert result.finish_reason == "stop"
        assert agent.status == "completed"
        finished = [e for e in agent.log.all_events() if isinstance(e, TurnFinishedEvent)]
        assert len(finished) == 1, "finally 不能重复写收尾事件"

    async def test_second_turn_works_after_aborted_first_turn(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "第二轮正常"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.assembler = _BoomAssembler(agent.assembler, fail_after=0)
                agent.add_user_message("会失败")
                with pytest.raises(RuntimeError):
                    await run_agent(agent)
                agent.assembler = agent.assembler.inner  # type: ignore[attr-defined]
                agent.add_user_message("重试")
                result = await run_agent(agent)

        assert result.finish_reason == "stop"
        assert result.text == "第二轮正常"
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 5. 纯文本长度截断保护（无 tool_calls）
# --------------------------------------------------------------------------- #


class TestPureTextLengthProtection:
    async def test_pure_text_length_continues_instead_of_normal_finish(
        self, tmp_path: Path
    ) -> None:
        script = parse_replies(
            [
                {"text": "被截断的长文本", "finish_reason": "length"},
                {"text": "续写后的完整回答"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.add_user_message("写长文")
                result = await run_agent(agent)

        assert result.steps == 2, "纯文本截断不能当作正常结束"
        assert result.finish_reason == "stop"
        assert result.text == "续写后的完整回答"
        assistant = [
            e for e in agent.log.all_events() if isinstance(e, AssistantMessageEvent)
        ]
        assert assistant[0].finish_reason == "length"
        assert validate_log(agent.log.all_events()) == []

    async def test_three_pure_text_truncations_trip_breaker(self, tmp_path: Path) -> None:
        script = parse_replies(
            [
                {"text": "截断一", "finish_reason": "length"},
                {"text": "截断二", "finish_reason": "length"},
                {"text": "截断三", "finish_reason": "length"},
                {"text": "不应到达"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.add_user_message("一直长文")
                result = await run_agent(agent)
            assert len(fake.captures) == 3

        assert result.steps == 3
        assert result.finish_reason == "consecutive_truncations"
        assert result.text == "截断三", "熔断时保留最后一次已产出的文本"
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 6. 信号升级（SIGTERM / 二次 Ctrl-C）
# --------------------------------------------------------------------------- #


class TestTurnSignalsUnit:
    def test_first_sigint_cancels_with_ctrl_c_reason(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        controller = TurnSignals(agent)
        controller.sigint()
        assert agent.cancel.is_cancelled
        assert agent.cancel.reason == CTRL_C_REASON

    def test_second_sigint_escalates_and_cancels_task(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        controller = TurnSignals(agent)
        cancelled: list[bool] = []

        class FakeTask:
            def done(self) -> bool:
                return False

            def cancel(self) -> bool:
                cancelled.append(True)
                return True

        controller.bind_task(cast(Any, FakeTask()))
        controller.sigint()
        assert cancelled == [], "第一次 Ctrl-C 只走协作取消，不取消任务"
        controller.sigint()
        assert agent.cancel.reason == FORCE_CANCEL_REASON
        assert cancelled == [True]

    def test_force_is_idempotent(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        controller = TurnSignals(agent)
        calls: list[bool] = []

        class FakeTask:
            def done(self) -> bool:
                return False

            def cancel(self) -> bool:
                calls.append(True)
                return True

        controller.bind_task(cast(Any, FakeTask()))
        controller.sigint()
        controller.sigint()
        controller.sigint()
        assert calls == [True], "重复强制中断只取消一次"

    def test_sigterm_cancels_with_sigterm_reason(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        controller = TurnSignals(agent)
        controller.sigterm()
        assert agent.cancel.is_cancelled
        assert agent.cancel.reason == SIGTERM_REASON

    def test_sigint_after_sigterm_escalates(self, tmp_path: Path) -> None:
        agent = _agent(tmp_path)
        controller = TurnSignals(agent)
        controller.sigterm()
        controller.sigint()
        assert agent.cancel.reason == FORCE_CANCEL_REASON


class TestSignalsEndToEnd:
    @staticmethod
    def _capturing_installer() -> tuple[
        dict[int, Callable[[], None]], list[int], Callable[..., Callable[[], None]]
    ]:
        handlers: dict[int, Callable[[], None]] = {}
        removed: list[int] = []

        def install(loop: Any, sig: Any, handler: Callable[[], None]) -> Callable[[], None]:
            handlers[int(sig)] = handler

            def remove() -> None:
                removed.append(int(sig))

            return remove

        return handlers, removed, install

    async def test_sigterm_mid_tool_triggers_cooperative_cancel(self, tmp_path: Path) -> None:
        handlers, removed, install = self._capturing_installer()
        started = asyncio.Event()
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "slow", "arguments": {}}
                    ]
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.tools = ToolRegistry((_slow_tool(started),))
                agent.add_user_message("跑慢工具")
                task = asyncio.create_task(
                    run_turn_with_sigint(agent, installer=install)  # type: ignore[arg-type]
                )
                await asyncio.wait_for(started.wait(), timeout=2.0)
                handlers[int(signal.SIGTERM)]()
                result = await asyncio.wait_for(task, timeout=3.0)

        assert result.cancelled is True
        assert result.finish_reason == "cancelled"
        assert set(removed) == {int(signal.SIGINT), int(signal.SIGTERM)}, "处理器用完即卸载"
        events = agent.log.all_events()
        cancelled = [e for e in events if isinstance(e, AgentCancelledEvent)]
        assert cancelled and cancelled[0].reason == SIGTERM_REASON
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [r.result.tool_call_id for r in results] == ["c1"]
        assert results[0].result.is_error is True
        assert validate_log(events) == []
        assert agent.status == "cancelled"
        assert agent.active_tool_calls == ()

    async def test_second_ctrl_c_force_cancels_tool_ignoring_cancel(self, tmp_path: Path) -> None:
        handlers, _removed, install = self._capturing_installer()
        started = asyncio.Event()
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "slow", "arguments": {}}
                    ]
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.tools = ToolRegistry((_slow_tool(started),))
                agent.add_user_message("跑忽略取消的慢工具")
                task = asyncio.create_task(
                    run_turn_with_sigint(agent, installer=install)  # type: ignore[arg-type]
                )
                await asyncio.wait_for(started.wait(), timeout=2.0)
                handlers[int(signal.SIGINT)]()  # 第一次：协作取消（工具不理会）
                await asyncio.sleep(0.02)
                assert not task.done(), "忽略协作取消的工具尚未结束"
                handlers[int(signal.SIGINT)]()  # 第二次：强制中断
                result = await asyncio.wait_for(task, timeout=3.0)

        assert result.cancelled is True
        assert result.finish_reason == "cancelled"
        events = agent.log.all_events()
        cancelled = [e for e in events if isinstance(e, AgentCancelledEvent)]
        assert cancelled and cancelled[0].reason == FORCE_CANCEL_REASON
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [r.result.tool_call_id for r in results] == ["c1"]
        assert results[0].result.is_error is True
        assert validate_log(events) == [], "强制中断也必须补齐配对事件"
        assert agent.status == "cancelled"

    async def test_installer_returning_none_still_runs_the_turn(self, tmp_path: Path) -> None:
        """不支持信号处理的平台（installer 返回 None）照常跑完。"""
        script = parse_replies([{"text": "正常回答"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.add_user_message("问")
                result = await run_turn_with_sigint(
                    agent,
                    installer=lambda loop, sig, handler: None,
                )
        assert result.text == "正常回答"
        assert result.finish_reason == "stop"


# --------------------------------------------------------------------------- #
# 7. 会话关闭清理 spill（中途取消保留）
# --------------------------------------------------------------------------- #


class TestSessionCloseSpill:
    def _startup(self, tmp_path: Path) -> SessionStartup:
        ws = tmp_path / "ws"
        ws.mkdir(exist_ok=True)
        return start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)
            ),
            state_dir=tmp_path / "state",
        )

    def test_close_clears_spill_files_and_keeps_dir(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        spill = startup.agent.full_output_dir
        assert spill is not None and spill == startup.info.temp_dir
        spill.mkdir(parents=True, exist_ok=True)
        (spill / "big_exec-c1.txt").write_text("完整输出", encoding="utf-8")
        sub = spill / "subdir"
        sub.mkdir()
        (sub / "keep.txt").write_text("保留", encoding="utf-8")

        startup.close()

        assert spill.is_dir(), "只清文件，不删目录"
        assert [p.name for p in spill.iterdir()] == ["subdir"]
        assert (sub / "keep.txt").exists()

    def test_close_without_spill_has_no_side_effects(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        spill = startup.agent.full_output_dir
        assert spill is not None
        spill.rmdir()  # 空目录
        startup.close()
        startup.close()  # 重复关闭安全
        assert not spill.exists()

    def test_close_runs_registered_cleanup_callbacks(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        seen: list[str] = []
        startup.agent.cleanup.register(seen.append)
        startup.close()
        assert seen == ["session_close"]
        startup.close()
        assert seen == ["session_close"], "重复 close 不重复执行清理"

    def test_cancel_does_not_clear_spill_but_runs_cleanup(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        spill = startup.agent.full_output_dir
        assert spill is not None
        spill.mkdir(parents=True, exist_ok=True)
        spill_file = spill / "big_exec-c1.txt"
        spill_file.write_text("完整输出", encoding="utf-8")
        seen: list[str] = []
        startup.agent.cleanup.register(seen.append)

        startup.agent.cancel.cancel("用户按下 Ctrl-C")

        assert seen == ["用户按下 Ctrl-C"], "取消触发清理回调（on_cancel 挂载点）"
        assert spill_file.exists(), "中途取消保留 spill，下一轮还能读到完整输出"

    async def test_close_after_real_turn_clears_spill(self, tmp_path: Path) -> None:
        """真实循环落盘到当前会话临时目录，关闭会话后清空。"""
        startup = self._startup(tmp_path)
        startup.agent.tools = ToolRegistry((_spill_tool(),))
        startup.agent.assembler = startup.agent.assembler
        assert startup.agent.full_output_dir is not None
        spill = startup.agent.full_output_dir
        # 用一个很小的上限逼出 spill：直接跑真实 run_agent。
        startup.agent.max_output_chars = 100
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "big_exec", "arguments": {}}]},
                {"text": "完成"},
            ]
        )
        try:
            with FakeModel(script) as fake:
                async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                    startup.agent.model = provider
                    startup.agent.add_user_message("大输出")
                    result = await run_agent(startup.agent)
            assert result.text == "完成"
            spilled = list(spill.iterdir())
            assert spilled, "截断时完整输出应落到会话临时目录"
            assert spilled[0].read_text(encoding="utf-8") == "x" * 30_000
        finally:
            startup.close()
        assert list(spill.iterdir()) == [], "会话关闭后 spill 目录清空"


# --------------------------------------------------------------------------- #
# 8. 分叉失败清理（含 M5-8 新目录）
# --------------------------------------------------------------------------- #


class TestForkFailureCleanup:
    def test_copy_failure_leaves_no_session_tmp_or_snapshot_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from meteor.agent import fork_agent
        from meteor.context import FileSessionLog, ForkPoint
        from meteor.session import new_session
        from meteor.types import UserMessageEvent

        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        info = new_session(model="m", workspace=ws, state_dir=state)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        before = sorted(p.name for p in (state / "sessions").iterdir())
        before_tmp = sorted(p.name for p in (state / "tmp").iterdir())
        before_snap = sorted(p.name for p in (state / "snapshots").iterdir())

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("复制前缀失败")

        monkeypatch.setattr("meteor.agent.fork._copy_prefix", boom)
        with pytest.raises(RuntimeError, match="复制前缀失败"):
            fork_agent(info, ForkPoint(), model=_NullProvider(), tools=create_builtin_registry())

        assert sorted(p.name for p in (state / "sessions").iterdir()) == before, (
            "失败不能留下半成品会话目录"
        )
        assert sorted(p.name for p in (state / "tmp").iterdir()) == before_tmp, (
            "失败不能留下新会话的 tmp 目录"
        )
        assert sorted(p.name for p in (state / "snapshots").iterdir()) == before_snap, (
            "失败不能留下新会话的 snapshots 目录"
        )

    def test_fork_log_creation_failure_leaves_no_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """分叉时连日志都打不开，也不能留下半成品会话目录与 tmp/snapshots。"""
        from meteor.agent import fork_agent
        from meteor.context import FileSessionLog, ForkPoint
        from meteor.session import new_session
        from meteor.types import UserMessageEvent

        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        info = new_session(model="m", workspace=ws, state_dir=state)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        before = sorted(p.name for p in (state / "sessions").iterdir())
        before_tmp = sorted(p.name for p in (state / "tmp").iterdir())
        before_snap = sorted(p.name for p in (state / "snapshots").iterdir())

        def fail_open(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("磁盘满了")

        monkeypatch.setattr("meteor.agent.fork.FileSessionLog", fail_open)
        with pytest.raises(OSError, match="磁盘满了"):
            fork_agent(info, ForkPoint(), model=_NullProvider(), tools=create_builtin_registry())

        assert sorted(p.name for p in (state / "sessions").iterdir()) == before
        assert sorted(p.name for p in (state / "tmp").iterdir()) == before_tmp
        assert sorted(p.name for p in (state / "snapshots").iterdir()) == before_snap
