"""M7-10 TUI 骨架与事件泵。

验收点（step-10 施工单）：

* TUI **只**通过事件流与树级快照工作（不读核心私有属性、不直接引用 ``FileSessionLog``）；
* 启动时能从树级快照恢复全貌（不只靠增量事件）；
* 事件泵不丢事件、不阻塞循环（并发子智能体输出时仍有序）；
* 两条前端守卫覆盖 ``app/tui/``；
* 无 TTY 时明确报错并给出出路；
* 审批异步非阻塞：队列 FIFO、等待者被取消时摘除、退出时 ``deny_all``，等待期间事件泵照常；
* 真实 ``run_agent`` 端到端：Ctrl-C 映射为协作取消，两态退出。

测试纪律（探路 U0）：``pilot.pause()`` 不是确定性同步——这里全部用计数 + ``asyncio.Event``
（``MeteorApp.wait_handled`` / ``wait_for_event_type``）。
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import io
import signal
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import run_agent
from meteor.agent.handle import AgentHandle
from meteor.agent.tree import spawn_child
from meteor.app.tui import (
    EventBatch,
    EventPump,
    MeteorApp,
    NoTtyError,
    QueueApprover,
    render_tree_snapshot,
    require_tty,
    run_tui,
    run_tui_turn,
    tui_signal_installer,
)
from meteor.agent.events import EventStream
from meteor.app.turn import run_turn_with_sigint
from meteor.cancel import CancelToken
from meteor.context import validate_log
from meteor.permission.approval import ApprovalRequest
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.types import (
    AgentEvent,
    AgentSpec,
    Boundary,
    Message,
    ModelRequest,
    TextDelta,
    TurnStartedEvent,
    UserMessageEvent,
)
from textual.widgets import Input, Static


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@dataclass
class _GatedProvider:
    """流式模型桩：吐一小段文本后停住，直到取消令牌被取消（协作取消的确定性用例）。

    真实 provider 在每次 yield 之间调 ``cancel.raise_if_cancelled()``；这里照做。
    """

    requests: list[ModelRequest] = field(default_factory=list)

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[Any]:
        self.requests.append(request)
        yield TextDelta(text="开始")
        while not cancel.is_cancelled:
            await asyncio.sleep(0)
        cancel.raise_if_cancelled()


def _root(provider: Any, tmp_path: Path) -> AgentHandle:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    root = build_agent(provider, agent_id="root", workspace=ws, max_steps=5)
    root.spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws))
    return root


def _ask_request(tool_name: str = "bash") -> ApprovalRequest:
    return ApprovalRequest(
        tool_name=tool_name, action="exec", targets=("ls",), reason="需要批准"
    )


def _load_guard_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "meteor_architecture_guard", Path("tests/test_architecture_guard.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _texts(events: list[AgentEvent]) -> list[str]:
    """这一串事件里用户消息的文本（``AgentEvent`` 是联合类型，先收窄再取字段）。"""
    return [
        event.message.text for event in events if isinstance(event, UserMessageEvent)
    ]


async def _settle() -> None:
    """让事件循环跑几拍（事件泵按 ``call_soon`` 投递不满一批的尾巴）。"""
    for _ in range(4):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- #
# 事件泵
# --------------------------------------------------------------------------- #


class TestEventPump:
    async def test_delivers_every_event_in_order_with_batching(self) -> None:
        """1000 条增量：一条不丢、顺序不变、按 16 条攒批（不是逐条 post）。"""
        stream = EventStream()
        batches: list[EventBatch] = []
        pump = EventPump(stream, post=batches.append)
        pump.start()
        emitted = [
            TurnStartedEvent(agent_id="root", turn_id=f"t{i}") for i in range(1000)
        ]
        for event in emitted:
            stream.emit(event)
        await _settle()

        delivered = [event for batch in batches for event in batch.events]
        assert delivered == emitted
        assert len(batches) < 1000, "必须攒批，而不是逐条投递"
        assert all(1 <= len(batch.events) <= 16 for batch in batches)
        assert pump.events == 1000 and pump.batches == len(batches)

    async def test_stop_flushes_the_tail(self) -> None:
        stream = EventStream()
        batches: list[EventBatch] = []
        pump = EventPump(stream, post=batches.append)
        pump.start()
        for index in range(3):
            stream.emit(UserMessageEvent(agent_id="root", message=Message.user(str(index))))
        assert batches == [], "不满一批时不立刻投递"
        pump.stop()
        assert [len(batch.events) for batch in batches] == [3]
        stream.emit(UserMessageEvent(agent_id="root", message=Message.user("x")))
        await _settle()
        assert len(batches) == 1, "stop 之后不再订阅"

    async def test_cross_thread_emit_is_delivered_in_order(self) -> None:
        """模型的流式输出可能在工作线程里 emit：``post_message`` 路径必须线程安全**且保序**。

        这里的 ``post`` 复刻 Textual ``App.post_message`` 的线程分支：循环线程直接入队，
        其他线程经 ``call_soon_threadsafe`` 延迟入队。用同步 ``append`` 测不出"满批就地
        投递会排到先前排好的尾巴前面"这个真实的乱序（实测 32..39, 0..15, 16..31）。
        """
        stream = EventStream()
        batches: list[EventBatch] = []
        loop = asyncio.get_running_loop()

        def post(batch: EventBatch) -> None:
            def put() -> None:
                batches.append(batch)

            try:
                running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                put()
            else:
                loop.call_soon_threadsafe(put)

        pump = EventPump(stream, post=post)
        pump.start()
        emitted = [
            UserMessageEvent(agent_id="root", message=Message.user(str(i))) for i in range(40)
        ]
        thread = threading.Thread(target=lambda: [stream.emit(event) for event in emitted])
        thread.start()
        thread.join()
        await _settle()
        assert [event for batch in batches for event in batch.events] == emitted

    def test_rejects_non_positive_batch_size(self) -> None:
        stream = EventStream()
        with pytest.raises(ValueError, match="max_batch"):
            EventPump(stream, post=lambda _batch: None, max_batch=0, loop=_fake_loop())


def _fake_loop() -> Any:
    class _Loop:
        def call_soon_threadsafe(self, callback: Any, *args: Any) -> None:
            return None

    return _Loop()


# --------------------------------------------------------------------------- #
# 队列式审批通道
# --------------------------------------------------------------------------- #


class TestQueueApprover:
    async def test_concurrent_asks_are_answered_fifo(self) -> None:
        approver = QueueApprover()
        first = asyncio.create_task(approver.ask(_ask_request("bash")))
        second = asyncio.create_task(approver.ask(_ask_request("write_file")))
        await _settle()
        assert [item.request.tool_name for item in approver.pending] == ["bash", "write_file"]

        assert approver.resolve(approved=True) is True
        response = await asyncio.wait_for(first, 5)
        assert response.approved and response.approver == "tui"
        assert [item.request.tool_name for item in approver.pending] == ["write_file"]
        assert not second.done(), "队头答完，第二条仍在等"

        assert approver.resolve(approved=False) is True
        assert (await asyncio.wait_for(second, 5)).approved is False
        assert approver.resolve(approved=True) is False, "队列空了"

    async def test_cancelled_waiter_is_removed_from_queue(self) -> None:
        approver = QueueApprover()
        task = asyncio.create_task(approver.ask(_ask_request()))
        await _settle()
        assert len(approver.pending) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert approver.pending == (), "等待者被取消后队列里不留僵尸请求"

    async def test_deny_all_resolves_every_pending_ask(self) -> None:
        approver = QueueApprover()
        changes = 0

        def listener() -> None:
            nonlocal changes
            changes += 1

        approver.set_listener(listener)
        tasks = [asyncio.create_task(approver.ask(_ask_request(f"tool{i}"))) for i in range(3)]
        await _settle()
        assert approver.deny_all() == 3
        responses = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert all(not response.approved for response in responses)
        assert approver.pending == ()
        assert changes >= 4, "入队 3 次 + 清空 1 次都要通知"

    async def test_resolve_can_only_narrow_targets(self) -> None:
        approver = QueueApprover()
        task = asyncio.create_task(approver.ask(_ask_request()))
        await _settle()
        approver.resolve(approved=True, targets=("ls", "not-in-request"))
        response = await asyncio.wait_for(task, 5)
        assert response.targets == ("ls",)

    async def test_targets_outside_the_request_deny_instead_of_approving_nothing(self) -> None:
        """传入的目标与请求毫无交集：按拒绝收尾——绝不能产出"批准了空集"（下游会当全量放行）。"""
        approver = QueueApprover()
        task = asyncio.create_task(approver.ask(_ask_request()))
        await _settle()
        assert approver.resolve(approved=True, targets=("rm -rf /",)) is True
        response = await asyncio.wait_for(task, 5)
        assert response.approved is False and response.targets == ()
        assert approver.resolved == [("bash", False)], "不能记成已批准"

    async def test_resolve_skips_a_cancelled_head(self) -> None:
        """队头的等待者已被取消（future 立刻 done，``ask`` 的 except 还没摘除）：跳到下一条活的。"""
        approver = QueueApprover()
        first = asyncio.create_task(approver.ask(_ask_request("bash")))
        second = asyncio.create_task(approver.ask(_ask_request("write_file")))
        await _settle()
        assert len(approver.pending) == 2
        first.cancel()  # 同步取消它的 future；不让出控制权，ask 的 except 还没运行
        assert [item.request.tool_name for item in approver.pending] == ["write_file"]
        assert approver.resolve(approved=True) is True
        response = await asyncio.wait_for(second, 5)
        assert response.approved is True
        assert approver.resolved == [("write_file", True)], "没人回答的请求不能记成已批准"
        with pytest.raises(asyncio.CancelledError):
            await first


# --------------------------------------------------------------------------- #
# TUI：快照重放、按 agent 分流、审批等待期间泵照常、退出拒绝
# --------------------------------------------------------------------------- #


class TestMeteorApp:
    async def test_mount_replays_tree_snapshot_before_any_event(self, tmp_path: Path) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        child = spawn_child(root, "researcher")
        child.add_user_message("子问")

        app = MeteorApp(root)
        async with app.run_test():
            assert app.handled == 0, "挂载时还没有增量事件"
            assert "root（root · 深度 0" in app.snapshot_text
            assert "researcher" in app.snapshot_text and "深度 1" in app.snapshot_text
            shown = str(app.query_one("#tree", Static).content)
            assert "researcher" in shown and "└─" in shown

    def test_render_tree_snapshot_handles_empty_tree(self) -> None:
        assert render_tree_snapshot(()) == "（没有智能体）"

    async def test_events_are_routed_by_agent_id_and_keep_order(self, tmp_path: Path) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        child = spawn_child(root, "researcher")
        app = MeteorApp(root)
        async with app.run_test():
            root.record(UserMessageEvent(agent_id="root", message=Message.user("一")))
            child.record(
                UserMessageEvent(agent_id="researcher", parent_id="root", message=Message.user("二"))
            )
            root.record(UserMessageEvent(agent_id="root", message=Message.user("三")))
            await app.wait_handled(3)
            assert _texts(app.by_agent["root"]) == ["一", "三"]
            assert _texts(app.by_agent["researcher"]) == ["二"]
            assert [event.agent_id for event in app.received] == ["root", "researcher", "root"]
            assert len(app.query(".agent-panel")) == 2, "每个智能体一个面板"
            title = app._panels["researcher"].collapsible.title  # pyright: ignore[reportPrivateUsage]
            assert title == "researcher ← root"

    async def test_pump_keeps_working_while_approval_is_pending(self, tmp_path: Path) -> None:
        """一个智能体在等批准时，别的事件照常到达（审批异步、非阻塞）。"""
        root = _root(ScriptedProvider({}), tmp_path)
        approver = QueueApprover()
        app = MeteorApp(root, approver=approver)
        async with app.run_test():
            waiting = asyncio.create_task(approver.ask(_ask_request()))
            await _settle()
            assert len(approver.pending) == 1
            for index in range(5):
                root.record(UserMessageEvent(agent_id="root", message=Message.user(str(index))))
            await app.wait_handled(5)
            assert not waiting.done(), "等待期间事件泵照常工作"
            approvals = str(app.query_one("#approvals", Static).content)
            assert "bash" in approvals and "1." in approvals, "待批准队列里能看到队头请求"
            approver.resolve(approved=True)
            assert (await asyncio.wait_for(waiting, 5)).approved

    async def test_quit_denies_pending_approvals(self, tmp_path: Path) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        approver = QueueApprover()
        app = MeteorApp(root, approver=approver)
        waiting: asyncio.Task[Any]
        async with app.run_test() as pilot:
            waiting = asyncio.create_task(approver.ask(_ask_request()))
            await _settle()
            await pilot.press("ctrl+q")
        response = await asyncio.wait_for(waiting, 5)
        assert response.approved is False, "退出时等待中的 ask 必须被拒绝，不能悬挂"
        assert approver.pending == ()


# --------------------------------------------------------------------------- #
# 真实 run_agent：Ctrl-C 协作取消 + 两态退出
# --------------------------------------------------------------------------- #


class TestCtrlC:
    async def test_ctrl_c_cancels_turn_cooperatively_then_idle_press_clears_input(
        self, tmp_path: Path
    ) -> None:
        root = _root(_GatedProvider(), tmp_path)
        root.add_user_message("问")
        app = MeteorApp(root)

        async with app.run_test() as pilot:
            turn = asyncio.create_task(run_tui_turn(root))
            await app.wait_for_event_type("turn_started")
            assert list(app.open_turns) == ["root"]

            await pilot.press("ctrl+c")
            assert app.cancel_requests == 1
            result = await asyncio.wait_for(turn, 5)
            assert result.cancelled is True
            await app.wait_for_event_type("turn_finished")
            assert app.open_turns == {}
            assert validate_log(root.log.all_events()) == [], "取消后日志仍满足全部不变量"

            await pilot.press("ctrl+c")  # 没有 turn 在跑：清空输入，不退出
            assert app.query_one("#prompt", Input).value == ""
            assert not app.turn_running
            await app.submit_text("/exit")  # 退出靠 /exit（或 Ctrl-Q / Ctrl-D）
        assert app.cancel_requests == 1, "空闲态的 Ctrl-C 走的是清空输入，不是取消"

    async def test_tui_installer_skips_sigint_but_keeps_sigterm(self, tmp_path: Path) -> None:
        """默认安装器两条信号都装；TUI 安装器只跳过 SIGINT（Ctrl-C 是按键事件）。

        SIGTERM 没有按键替代品，必须照常装——否则进程被默认动作直接杀掉，当前轮留不下收尾。
        """
        installed: list[signal.Signals] = []

        def spy(
            loop: asyncio.AbstractEventLoop, sig: signal.Signals, handler: Any
        ) -> Any:
            installed.append(sig)
            return None

        root = _root(ScriptedProvider({"root": parse_replies([{"text": "答"}])}), tmp_path)
        root.add_user_message("问")
        await run_turn_with_sigint(root, installer=spy)
        assert installed == [signal.SIGINT, signal.SIGTERM], "默认安装器两条信号都装"

        class _FakeLoop:
            def __init__(self) -> None:
                self.added: list[tuple[signal.Signals, Any]] = []
                self.removed: list[signal.Signals] = []

            def add_signal_handler(self, sig: signal.Signals, handler: Any) -> None:
                self.added.append((sig, handler))

            def remove_signal_handler(self, sig: signal.Signals) -> None:
                self.removed.append(sig)

        loop: Any = _FakeLoop()
        handler: Any = lambda: None  # noqa: E731
        assert tui_signal_installer(loop, signal.SIGINT, handler) is None
        assert loop.added == [], "SIGINT 不装"
        remove = tui_signal_installer(loop, signal.SIGTERM, handler)
        assert loop.added == [(signal.SIGTERM, handler)], "SIGTERM 照常装"
        assert callable(remove)
        remove()
        assert loop.removed == [signal.SIGTERM]

    async def test_run_tui_turn_asks_the_installer_for_both_signals(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """``run_tui_turn`` 真的把两条信号都交给 TUI 安装器（不是恒真断言）。"""
        import meteor.app.tui.turn_runner as turn_runner

        seen: list[signal.Signals] = []
        real = turn_runner.tui_signal_installer

        def recording(loop: Any, sig: signal.Signals, handler: Any) -> Any:
            seen.append(sig)
            return real(loop, sig, handler)

        monkeypatch.setattr(turn_runner, "tui_signal_installer", recording)
        root = _root(ScriptedProvider({"root": parse_replies([{"text": "答"}])}), tmp_path)
        root.add_user_message("问")
        result = await run_tui_turn(root)
        assert result.text == "答" and not result.cancelled
        assert seen == [signal.SIGINT, signal.SIGTERM]

    async def test_sigterm_cancels_a_tui_turn_cooperatively(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """TUI 里收到 SIGTERM：协作取消当前轮（与 REPL / ``-p`` 同一套语义），事件成对。"""
        import meteor.app.tui.turn_runner as turn_runner

        handlers: dict[signal.Signals, Any] = {}
        real = turn_runner.tui_signal_installer

        def recording(loop: Any, sig: signal.Signals, handler: Any) -> Any:
            handlers[sig] = handler
            return real(loop, sig, handler)

        monkeypatch.setattr(turn_runner, "tui_signal_installer", recording)
        root = _root(_GatedProvider(), tmp_path)
        root.add_user_message("问")
        app = MeteorApp(root)
        async with app.run_test():
            turn = asyncio.create_task(run_tui_turn(root))
            await app.wait_for_event_type("turn_started")
            assert signal.SIGTERM in handlers, "SIGTERM 的处理器已就位"
            handlers[signal.SIGTERM]()  # 进程收到 SIGTERM
            result = await asyncio.wait_for(turn, 5)
            assert result.cancelled is True
            assert root.cancel.reason == "SIGTERM"
        assert validate_log(root.log.all_events()) == []

    async def test_run_agent_end_to_end_inside_tui(self, tmp_path: Path) -> None:
        """真实 ``run_agent`` 在 TUI 事件泵上跑完一轮：事件全部到达、按 agent 归类。"""
        root = _root(ScriptedProvider({"root": parse_replies([{"text": "完成"}])}), tmp_path)
        root.add_user_message("问")
        app = MeteorApp(root)
        async with app.run_test():
            result = await asyncio.create_task(run_agent(root, turn_id="t-e2e"))
            assert result.text == "完成"
            await app.wait_for_event_type("turn_finished")
            types = [event.event_type for event in app.by_agent["root"]]
            assert "turn_started" in types and "assistant_message" in types
            assert validate_log(root.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 无 TTY 出路 + 守卫覆盖
# --------------------------------------------------------------------------- #


class TestNoTty:
    def test_require_tty_names_the_way_out(self) -> None:
        with pytest.raises(NoTtyError) as exc_info:
            require_tty(stdin=io.StringIO(), stdout=io.StringIO())
        message = str(exc_info.value)
        assert "不是终端" in message and "-p" in message and "--json" in message

    async def test_run_tui_refuses_before_starting_textual(self, tmp_path: Path) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        with pytest.raises(NoTtyError):
            await run_tui(root, stdin=io.StringIO(), stdout=io.StringIO())


class TestGuardCoversTui:
    def test_frontend_guard_enumerates_every_tui_file(self) -> None:
        guard = _load_guard_module()
        files = guard._frontend_renderer_files()
        tui_files = sorted(str(path) for path in Path("src/meteor/app/tui").rglob("*.py"))
        assert tui_files, "前提：app/tui/ 下有文件"
        assert all(path in files for path in tui_files)

    def test_tui_reads_only_public_core_api(self) -> None:
        """TUI 只经事件流与树级快照工作：不碰核心私有属性、不直接引用 FileSessionLog。"""
        for path in sorted(Path("src/meteor/app/tui").rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            assert "FileSessionLog" not in source, f"{path} 不应直接引用 FileSessionLog"
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Attribute):
                    assert node.attr not in ("_events", "_stream_reply", "_execute_tool_batch"), (
                        f"{path} 违规访问了核心私有属性 {node.attr}"
                    )
