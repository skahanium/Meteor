"""M7-12 REPL 退役：斜杠命令、两态 Ctrl-C、无 TTY 出路（TUI 侧）。

验收点（step-12 施工单）：

* 斜杠命令在 TUI 里**全部可用**（每条一个用例）：/snapshot /sessions /fork /undo /help /exit；
* 两态 Ctrl-C 的取消语义与 REPL 等价：运行态第一次协作取消、第二次强制中断；输入态清空当前行；
  取消传得进来，不留悬空 ``tool_call_id``；
* 无 TTY 时有出路（``-p`` / ``--json``），不是卡住或崩溃；
* ``/fork`` 沿用"新分支要重装什么"模板：切分支后新分支的输出能渲染、写入新日志、原日志不动。

从 REPL 侧迁来的用例（覆盖对照表见 step-12 施工单）：
``test_repl_runs_turns_snapshot_help_ctrl_c_and_exit``、``test_repl_fork_rebinds_renderer_and_writes_new_branch``、
``TestReplSessionCommands``、``test_repl_turn_completes_and_pairs_events``、``test_repl_undo_*``。
"""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.app.cli import async_main
from meteor.app.session_wiring import start_new_session
from meteor.session import list_sessions
from meteor.app.tui import EventBatch, MeteorApp, parse_command
from meteor.cancel import CancelToken
from meteor.context import validate_log
from meteor.context.log import read_events_readonly
from meteor.model import ChatCompletionsProvider
from meteor.permission import PermissionEngine
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    Message,
    ModelRequest,
    TextDelta,
    TurnFinishedEvent,
    UndoEvent,
    UserMessageEvent,
)
from textual import events
from textual.widgets import Input


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class _StubbornProvider:
    """不理会取消令牌的模型桩：只有强制中断（取消任务）才能打断它。"""

    def __init__(self) -> None:
        self.requests = 0

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[Any]:
        self.requests += 1
        yield TextDelta(text="开始")
        while True:  # 不检查 cancel：模拟不响应协作取消的工具 / 模型
            await asyncio.sleep(0)


class _GatedProvider:
    """响应取消令牌的模型桩：吐一小段文本后停住，令牌取消即抛 ``CancelError``。"""

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[Any]:
        yield TextDelta(text="开始")
        while not cancel.is_cancelled:
            await asyncio.sleep(0)
        cancel.raise_if_cancelled()


def _root(provider: Any, tmp_path: Path) -> AgentHandle:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    root = build_agent(provider, agent_id="root", workspace=ws, max_steps=8)
    root.spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws))
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    return root


def _session_root(provider: Any, tmp_path: Path) -> Any:
    """落盘会话里的根句柄（/fork 与 /sessions 需要真实会话）。"""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    startup = start_new_session(
        model="deepseek-chat",
        workspace=ws,
        provider=provider,
        tools=create_builtin_registry(),
        spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
        state_dir=tmp_path / "state",
    )
    startup.agent.engine = PermissionEngine(boundary=startup.agent.spec.boundary)
    return startup


def _notices(app: MeteorApp) -> str:
    return "\n".join(app.notices_history)


def _panel_text(app: MeteorApp, agent_id: str) -> str:
    return "\n".join(app._panels[agent_id].history)  # pyright: ignore[reportPrivateUsage]


async def _submit(app: MeteorApp, text: str) -> None:
    """像用户在输入框里敲回车一样提交一行：走真实的 ``Input.action_submit`` → 消息 → 处理器。"""
    prompt = app.query_one("#prompt", Input)
    prompt.value = text
    await prompt.action_submit()
    await _settle(app)


def _keys(text: str) -> list[events.Key]:
    """把一段终端输入（含回车）转成 Textual 按键事件——模拟真实终端一次读入一串字节。"""
    names = {"\r": "enter", "/": "slash", " ": "space"}
    return [events.Key(names.get(char, char), char) for char in text]


async def _settle(app: MeteorApp) -> None:
    """让事件泵把已产生的事件投递完（按批投递，循环几拍即可）。"""
    for _ in range(6):
        await asyncio.sleep(0)
    while app.turn_running:
        await asyncio.sleep(0)
    for _ in range(6):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- #
# 斜杠命令
# --------------------------------------------------------------------------- #


class TestSlashCommands:
    def test_parse_command(self) -> None:
        assert parse_command("/fork 2") == ("/fork", "2")
        assert parse_command("  /HELP ") == ("/help", "")
        assert parse_command("读 a.py") == ("", "读 a.py")

    async def test_help_lists_every_command(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/help")
        text = _notices(app)
        for name in ("/snapshot", "/sessions", "/fork <N>", "/undo [N]", "/exit"):
            assert name in text

    async def test_snapshot_shows_tree_state(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({"root": parse_replies([{"text": "答"}])})
        app = MeteorApp(_root(provider, tmp_path))
        async with app.run_test():
            await _submit(app, "问")
            await _submit(app, "/snapshot")
        assert "agent=root (root) | status=completed" in _notices(app)
        assert "steps=1" in _notices(app)

    async def test_sessions_lists_sessions(self, tmp_path: Path) -> None:
        startup = _session_root(ScriptedProvider({}), tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "/sessions")
            assert startup.info.session_id in _notices(app)
        finally:
            startup.close()

    async def test_fork_switches_branch_and_new_branch_writes_new_log(self, tmp_path: Path) -> None:
        """REPL 的 /fork 重装模板迁到 TUI：切分支后新分支的输出能渲染、写入新日志、原日志不动。"""
        provider = ScriptedProvider(
            {"root": parse_replies([{"text": "原分支第一答"}, {"text": "新分支的回答"}])}
        )
        startup = _session_root(provider, tmp_path)
        original = startup.agent.log.all_events()
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "第一问")
                await app.wait_for_event_type("turn_finished")
                assert "原分支第一答" in _panel_text(app, "root")
                await _submit(app, "/fork 1")
                assert "已分叉" in _notices(app)
                assert app.root is not startup.agent
                await _submit(app, "分支上的提问")
                await app.wait_for_event_type("turn_finished")
                assert "新分支的回答" in _panel_text(app, "root"), "新分支的事件要重新接上事件泵"
        finally:
            startup.close()
        assert len(list_sessions(state_dir=tmp_path / "state")) == 2
        assert startup.agent.log.all_events()[: len(original)] == original
        for info in list_sessions(state_dir=tmp_path / "state"):
            events, _warnings = read_events_readonly(info.events_path)
            assert validate_log(events) == []

    async def test_fork_without_session_info_explains(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/fork 1")
        assert "没有落盘" in _notices(app)

    async def test_fork_bad_usage_explains(self, tmp_path: Path) -> None:
        startup = _session_root(ScriptedProvider({}), tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "/fork x")
            assert "用法：/fork <N>" in _notices(app)
        finally:
            startup.close()

    async def test_undo_restores_file_and_records_undo_event(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        target = ws / "a.txt"
        target.write_text("old\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "w1",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "new\n"},
                                }
                            ]
                        },
                        {"text": "写好了"},
                    ]
                )
            }
        )
        startup = _session_root(provider, tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "写 a.txt")
                assert target.read_text(encoding="utf-8") == "new\n"
                await _submit(app, "/undo")
            assert "已还原 1 项" in _notices(app)
        finally:
            startup.close()
        assert target.read_text(encoding="utf-8") == "old\n"
        events, _warnings = read_events_readonly(startup.info.events_path)
        assert validate_log(events) == []
        undo_events = [e for e in events if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1 and undo_events[0].reason == "/undo 1"

    async def test_undo_bad_usage_keeps_session_alive(self, tmp_path: Path) -> None:
        startup = _session_root(ScriptedProvider({}), tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "/undo 0")
                await _submit(app, "/undo x")
                await _submit(app, "/undo")
            text = _notices(app)
            assert "用法：/undo" in text
            assert "没有可撤销的副作用" in text
        finally:
            startup.close()

    async def test_unknown_command_is_reported(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/nope")
        assert "未知命令：/nope" in _notices(app)

    async def test_exit_command_quits_app(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/exit")
        assert app.return_code == 0

    async def test_burst_of_two_commands_is_submitted_line_by_line(self, tmp_path: Path) -> None:
        """真实终端里一次读入两行（手快 / 粘贴 / 连按回车）：每行各自提交，不拼成一行。

        Textual 的 ``enter`` 绑定在按键冒泡到屏幕后才触发，动作跑在后续按键之后——旧实现里
        两条命令会被拼成 ``/help/snapshot``（未知命令）。这里把整串按键**不等待地**投给 App，
        复现真实终端一次读入一串字节的时序（伪终端里复现过）。
        """
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            app.query_one("#prompt", Input).focus()
            for key in _keys("/help\r/snapshot\r"):
                app.post_message(key)
            for _ in range(40):
                await asyncio.sleep(0)
            text = _notices(app)
        assert "未知命令" not in text
        assert "显示本帮助" in text, "第一行 /help 的输出"
        assert "status=idle" in text, "第二行 /snapshot 的输出"

    async def test_exit_in_a_burst_still_exits(self, tmp_path: Path) -> None:
        """``/snapshot`` 后紧跟 ``/exit``（一次读入）：第二条必须真的退出。"""
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            app.query_one("#prompt", Input).focus()
            for key in _keys("/snapshot\r/exit\r"):
                app.post_message(key)
            for _ in range(400):
                if not app.is_running:
                    break
                await asyncio.sleep(0)
            assert "未知命令" not in _notices(app)
            assert not app.is_running, "第二条 /exit 必须真的退出"
        assert app.return_code == 0

    async def test_multiline_paste_keeps_every_line(self, tmp_path: Path) -> None:
        """多行粘贴不丢内容：Textual 默认只取第一行，其余行直接丢弃。"""
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            prompt = app.query_one("#prompt", Input)
            prompt._on_paste(events.Paste("第一行\n第二行\n"))  # pyright: ignore[reportPrivateUsage]
            assert prompt.value == "第一行 第二行"
            prompt._on_paste(events.Paste(""))  # pyright: ignore[reportPrivateUsage]
            assert prompt.value == "第一行 第二行", "空粘贴不动内容"

    async def test_undo_and_fork_refuse_while_a_turn_is_running(self, tmp_path: Path) -> None:
        """运行中敲 /fork 或 /undo：拒绝并说明原因——不切分支、不改文件、不崩溃。

        输入框始终聚焦，命令随时敲得进来；轮次在跑时切分支会让旧分支的事件继续写进
        新分支的面板（旧实现会抛 DuplicateIds 或串分支），/undo 则会与正在写的轮次抢文件。
        """
        startup = _session_root(_GatedProvider(), tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                turn = asyncio.create_task(app.submit_text("问"))
                await app.wait_for_event_type("turn_started")
                for command in ("/fork 1", "/undo"):
                    prompt = app.query_one("#prompt", Input)
                    prompt.value = command
                    app.on_input_submitted(Input.Submitted(prompt, command, None))
                    for _ in range(10):
                        await asyncio.sleep(0)
                text = _notices(app)
                assert text.count("当前轮还在运行") == 2
                assert "/fork" in text and "/undo" in text
                assert app.root is startup.agent, "没有切分支"
                assert not turn.done(), "轮次不受影响"
                startup.agent.cancel.cancel("测试收尾")
                await asyncio.wait_for(turn, 5)
            assert len(list_sessions(state_dir=tmp_path / "state")) == 1, "没有新建分支会话"
        finally:
            startup.close()

    async def test_non_ascii_digits_are_usage_errors(self, tmp_path: Path) -> None:
        """``/undo ²``、``/fork ²``：Unicode 数字是"用法错误"，不是崩溃（``int('²')`` 会抛）。"""
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/undo ²")
            await _submit(app, "/fork ²")
            text = _notices(app)
        assert "用法：/undo" in text and "用法：/fork" in text
        assert "命令执行失败" not in text

    async def test_command_failure_is_reported_in_notices(self, tmp_path: Path, monkeypatch: Any) -> None:
        """命令任务出错不能静默：异常要写进通知区（否则只在事件循环关闭时才出现）。"""

        def boom(**kwargs: Any) -> list[str]:
            raise OSError("读会话目录失败")

        monkeypatch.setattr("meteor.app.tui.app.sessions_lines", boom)
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test():
            await _submit(app, "/sessions")
            for _ in range(10):
                await asyncio.sleep(0)
            text = _notices(app)
        assert "命令执行失败" in text and "OSError" in text

    async def test_batches_queued_before_a_switch_are_dropped(self, tmp_path: Path) -> None:
        """切分支前旧泵已入队的批次不能在清空之后才被处理（否则旧分支事件会画进新分支）。"""
        provider = ScriptedProvider({"root": parse_replies([{"text": "原分支答"}])})
        startup = _session_root(provider, tmp_path)
        app = MeteorApp(startup.agent, session_info=startup.info, state_dir=tmp_path / "state")
        try:
            async with app.run_test():
                await _submit(app, "第一问")
                await app.wait_for_event_type("turn_finished")
                await _submit(app, "/fork 1")
                epoch = app._epoch  # pyright: ignore[reportPrivateUsage]
                assert epoch == 1, "切分支后代数 +1"
                stale = UserMessageEvent(agent_id="root", message=Message.user("旧分支的残余"))
                app.post_message(EventBatch((stale,), epoch - 1))
                for _ in range(10):
                    await asyncio.sleep(0)
                assert all(event is not stale for event in app.received), "旧代数的批次必须丢弃"
                app.post_message(EventBatch((stale,), epoch))
                await app.wait_handled(app.handled + 1)
                assert app.received[-1] is stale
        finally:
            startup.close()


# --------------------------------------------------------------------------- #
# 两态 Ctrl-C
# --------------------------------------------------------------------------- #


class TestTwoStateCtrlC:
    async def test_first_ctrl_c_cancels_then_second_forces(self, tmp_path: Path) -> None:
        root = _root(_StubbornProvider(), tmp_path)
        app = MeteorApp(root)
        async with app.run_test() as pilot:
            turn = asyncio.create_task(app.submit_text("问"))  # 不能在这里 await：它要等 Ctrl-C
            await app.wait_for_event_type("turn_started")
            await pilot.press("ctrl+c")
            assert app.cancel_requests == 1 and app.forced == 0
            assert root.cancel.is_cancelled
            assert app.turn_running, "模型不响应协作取消：轮次仍在跑"
            await pilot.press("ctrl+c")
            assert app.forced == 1
            await asyncio.wait_for(turn, 5)
        assert validate_log(root.log.all_events()) == [], "强制中断后不留悬空 tool_call_id"
        assert sum(1 for e in root.log.all_events() if isinstance(e, TurnFinishedEvent)) == 1

    async def test_cooperative_cancel_is_enough_when_model_listens(self, tmp_path: Path) -> None:
        root = _root(_GatedProvider(), tmp_path)
        app = MeteorApp(root)
        async with app.run_test() as pilot:
            task = asyncio.create_task(app.submit_text("问"))
            await app.wait_for_event_type("turn_started")
            await pilot.press("ctrl+c")
            await asyncio.wait_for(task, 5)
            assert app.cancel_requests == 1 and app.forced == 0
            assert app.open_turns == {}
        assert validate_log(root.log.all_events()) == []

    async def test_ctrl_c_in_input_state_clears_input_and_does_not_exit(self, tmp_path: Path) -> None:
        app = MeteorApp(_root(ScriptedProvider({}), tmp_path))
        async with app.run_test() as pilot:
            prompt = app.query_one("#prompt", Input)
            prompt.value = "还没写完的一句话"
            await pilot.press("ctrl+c")
            assert prompt.value == ""
            assert "已清空当前输入" in _notices(app)
            assert app.is_running

    async def test_quit_during_turn_leaves_no_dangling_tool_call(self, tmp_path: Path) -> None:
        root = _root(_StubbornProvider(), tmp_path)
        app = MeteorApp(root)
        async with app.run_test() as pilot:
            turn = asyncio.create_task(app.submit_text("问"))  # 不能在这里 await：它要等 Ctrl-C
            await app.wait_for_event_type("turn_started")
            await pilot.press("ctrl+q")
            await asyncio.wait_for(turn, 5)
        assert validate_log(root.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 真实 run_agent 端到端（含 HTTP 假模型）
# --------------------------------------------------------------------------- #


class TestRunAgentEndToEnd:
    async def test_turn_completes_and_pairs_events(self, tmp_path: Path) -> None:
        """REPL 侧"每轮跑完后事件成对"的断言迁到 TUI。"""
        provider = ScriptedProvider({"root": parse_replies([{"text": "你好"}])})
        root = _root(provider, tmp_path)
        app = MeteorApp(root)
        async with app.run_test():
            await _submit(app, "打个招呼")
            await app.wait_for_event_type("turn_finished")
            assert "你好" in _panel_text(app, "root")
        events = root.log.events_for("root")
        assert sum(1 for e in events if isinstance(e, TurnFinishedEvent)) == 1
        assert validate_log(root.log.all_events()) == []

    async def test_turn_snapshot_help_ctrl_c_and_exit_over_http(self, tmp_path: Path) -> None:
        """REPL 的综合用例迁到 TUI：真实 HTTP 假模型 + 工具调用 + /help + /snapshot + /exit。"""
        (tmp_path / "ws").mkdir()
        (tmp_path / "ws" / "hello.txt").write_text("world\n", encoding="utf-8")
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "hello.txt"}}]},
                {"text": "文件内容是 world。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                root = _root(provider, tmp_path)
                app = MeteorApp(root)
                async with app.run_test() as pilot:
                    prompt = app.query_one("#prompt", Input)
                    prompt.value = "还没写完"
                    await pilot.press("ctrl+c")  # 输入态 Ctrl-C：清空不退出
                    assert "已清空当前输入" in _notices(app)
                    await _submit(app, "/help")
                    await _submit(app, "读 hello.txt")
                    await app.wait_for_event_type("turn_finished")
                    await _submit(app, "/snapshot")
                    await _submit(app, "/exit")
                text = _panel_text(app, "root")
                assert "read_file" in text
                assert "文件内容是 world。" in text
                assert "status=completed" in _notices(app)
                assert "steps=2" in _notices(app)


# --------------------------------------------------------------------------- #
# 无 TTY 出路
# --------------------------------------------------------------------------- #


class TestNoTty:
    async def test_cli_without_tty_refuses_tui_and_points_to_prompt_mode(self, tmp_path: Path) -> None:
        """非交互终端下 ``meteor``（无 -p）明确拒绝并给出路，退出码 2，不卡住。"""
        (tmp_path / "ws").mkdir()
        out, err = io.StringIO(), io.StringIO()

        class _NotATty:
            def isatty(self) -> bool:
                return False

        original = sys.stdin
        sys.stdin = _NotATty()  # type: ignore[assignment]
        try:
            with FakeModel([]) as fake:
                code = await async_main(
                    [
                        "--base-url",
                        fake.base_url,
                        "--workspace",
                        str(tmp_path / "ws"),
                        "--state-dir",
                        str(tmp_path / "state"),
                    ],
                    stdout=out,
                    stderr=err,
                )
        finally:
            sys.stdin = original
        assert code == 2
        # 启动错误一律走 stderr；而且必须在**建会话之前**就报出来——不能留下一个空会话
        assert "无法启动 TUI" in err.getvalue()
        assert "-p" in err.getvalue() and "--json" in err.getvalue()
        assert not (tmp_path / "state" / "sessions").exists() or not any(
            (tmp_path / "state" / "sessions").iterdir()
        ), "无 TTY 的失败运行不能在磁盘上留下空会话"


class TestTuiNotices:
    async def test_cost_limit_warning_goes_to_notices_not_stderr(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """成本上限不生效的提示：TUI 接管终端后 stderr 会被备用屏幕盖住，必须进通知区。"""
        (tmp_path / "ws").mkdir()
        config = tmp_path / "config.toml"
        config.write_text("", encoding="utf-8")  # 没有 [pricing]：成本上限不生效
        captured: dict[str, Any] = {}

        async def _fake_run_tui(agent: Any, **kwargs: Any) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr("meteor.app.cli.run_tui", _fake_run_tui)
        monkeypatch.setattr("meteor.app.cli.require_tty", lambda: None)
        out, err = io.StringIO(), io.StringIO()
        with FakeModel([]) as fake:
            code = await async_main(
                [
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(tmp_path / "ws"),
                    "--state-dir",
                    str(tmp_path / "state"),
                    "--config",
                    str(config),
                    "--max-cost",
                    "2",
                ],
                stdout=out,
                stderr=err,
            )
        assert code == 0
        assert any("成本上限不会生效" in line for line in captured["notices"])
        assert "成本上限不会生效" not in err.getvalue(), "TUI 模式下不再往 stderr 写"
