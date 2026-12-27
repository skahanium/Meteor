"""M2-6 CLI 接线与双前端支持：会话真的能用，且不破坏 M1 的两个前端。

验收重点：
* ``--resume`` 后第二次的抓包里带着第一次的历史，模型能看到 A；
* ``--fork-at 1`` 产生的会话不含第一次任务之后的任何事件；
* ``--list-sessions`` 输出可解析且按时间倒序；
* M1 的单次模式与 JSON 模式行为零回归（由 tests/test_app_cli.py 覆盖）。
"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from typing import Any
import json
from pathlib import Path

from rich.console import Console

from meteor.app.cli import async_main
from meteor.app.repl import run_repl
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.cancel import CancelToken
from meteor.testing.script import parse_replies
from meteor.types import ModelRequest, ModelStreamEvent


def _ws(tmp_path: Path) -> Path:
    """工作区目录（与状态目录是同级兄弟——状态目录必须在工作区之外）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    return [
        "--base-url",
        fake.base_url,
        "--workspace",
        str(_ws(tmp_path)),
        "--state-dir",
        str(_state(tmp_path)),
        *extra,
    ]


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestResumeSendsFullHistory:
    async def test_second_run_sees_first_run_history(self, tmp_path: Path) -> None:
        """``-p A`` 后 ``--resume -p B``：第二次的抓包里带着第一次的历史。"""
        (_ws(tmp_path) / "notes.md").write_text("牛奶\n", encoding="utf-8")

        first = parse_replies([{"text": "第一次的回答"}])
        with FakeModel(first) as fake:
            out = io.StringIO()
            code = await async_main(
                ["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=out
            )
        assert code == 0
        # M1 零回归：新建会话的 JSON 首条事件仍是 user_message。
        assert _json_lines(out.getvalue())[0]["type"] == "user_message"
        # 新建会话不发 session_restored（M1 零回归），用会话列表拿 id。
        session_id = list_sessions(state_dir=_state(tmp_path))[0].session_id

        second = parse_replies([{"text": "第二次的回答"}])
        with FakeModel(second) as fake2:
            out2 = io.StringIO()
            code2 = await async_main(
                ["-p", "任务B", "--json", "--resume", *_argv(tmp_path, fake2)],
                stdout=out2,
            )
            captures = list(fake2.captures)

        assert code2 == 0
        sent = json.dumps(captures[0].request["messages"], ensure_ascii=False)
        assert "任务A" in sent, "恢复后的请求必须带着第一次的用户输入"
        assert "第一次的回答" in sent, "恢复后的请求必须带着第一次的助手回复"
        assert "任务B" in sent

        meta = _json_lines(out2.getvalue())[0]
        assert meta["type"] == "session_restored"
        assert meta["kind"] == "restored"
        assert meta["session_id"] == session_id
        assert int(meta["restored_events"]) > 0

    async def test_resume_by_explicit_session_id(self, tmp_path: Path) -> None:
        first = parse_replies([{"text": "答A"}])
        with FakeModel(first) as fake:
            out = io.StringIO()
            await async_main(["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=out)
        session_id = list_sessions(state_dir=_state(tmp_path))[0].session_id

        second = parse_replies([{"text": "答B"}])
        with FakeModel(second) as fake2:
            out2 = io.StringIO()
            code = await async_main(
                ["-p", "任务B", "--json", "--session", session_id, *_argv(tmp_path, fake2)],
                stdout=out2,
            )
            captures = list(fake2.captures)
        assert code == 0
        assert "任务A" in json.dumps(captures[0].request["messages"], ensure_ascii=False)

    async def test_resume_without_sessions_reports_clear_error(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "x"}])
        with FakeModel(script) as fake:
            err = io.StringIO()
            code = await async_main(
                ["-p", "任务", "--resume", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "没有可恢复的会话" in err.getvalue()

    async def test_session_and_resume_are_mutually_exclusive(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "x"}])
        with FakeModel(script) as fake:
            err = io.StringIO()
            code = await async_main(
                ["-p", "任务", "--session", "abc", "--resume", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "二选一" in err.getvalue()


class TestForkAtProducesCleanBranch:
    async def test_fork_at_one_excludes_first_task(self, tmp_path: Path) -> None:
        """``--fork-at 1 -p C`` 产生的会话不含第一次任务之后的任何事件。"""
        (_ws(tmp_path) / "notes.md").write_text("牛奶\n", encoding="utf-8")

        first = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ]
                },
                {"text": "第一次的回答"},
            ]
        )
        with FakeModel(first) as fake:
            out = io.StringIO()
            await async_main(["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=out)
        base_id = list_sessions(state_dir=_state(tmp_path))[0].session_id
        base_before = (tmp_path / "state" / "sessions" / base_id / "events.jsonl").read_bytes()

        forked_script = parse_replies([{"text": "分支上的回答"}])
        with FakeModel(forked_script) as fake2:
            out2 = io.StringIO()
            code = await async_main(
                ["-p", "任务C", "--json", "--fork-at", "1", *_argv(tmp_path, fake2)],
                stdout=out2,
            )
            captures = list(fake2.captures)

        assert code == 0
        meta = _json_lines(out2.getvalue())[0]
        assert meta["type"] == "session_restored"
        assert meta["kind"] == "forked"
        assert int(meta["restored_events"]) <= 1, "从第一次提问之前分叉：最多只剩会话头事件"
        # 个数不该写死：会话启动时**可能**多记一条 SandboxDegradedEvent
        # （本机没有 Seatbelt 才会记），所以这里断言"最多一条会话头事件"，
        # 真正的保证在下面——分叉后的请求里一条第一次任务的内容都没有。
        assert meta["fork_point"]

        sent = json.dumps(captures[0].request["messages"], ensure_ascii=False)
        assert "任务A" not in sent, "分叉后的请求不含第一次任务"
        assert "第一次的回答" not in sent
        assert "任务C" in sent

        # 原会话日志一字不动。
        base_after = (tmp_path / "state" / "sessions" / base_id / "events.jsonl").read_bytes()
        assert base_after == base_before

    async def test_fork_without_sessions_reports_clear_error(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "x"}])
        with FakeModel(script) as fake:
            err = io.StringIO()
            code = await async_main(
                ["-p", "任务", "--fork-at", "1", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "没有可分叉的会话" in err.getvalue()

    async def test_fork_beyond_user_messages_reports_clear_error(self, tmp_path: Path) -> None:
        first = parse_replies([{"text": "答"}])
        with FakeModel(first) as fake:
            await async_main(
                ["-p", "任务A", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO()
            )
        with FakeModel(parse_replies([{"text": "x"}])) as fake2:
            err = io.StringIO()
            code = await async_main(
                ["-p", "任务C", "--fork-at", "9", *_argv(tmp_path, fake2)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "越界" in err.getvalue()


class TestListSessions:
    async def test_output_is_parseable_and_reverse_chronological(
        self, tmp_path: Path
    ) -> None:
        for index in range(2):
            script = parse_replies([{"text": f"答{index}"}])
            with FakeModel(script) as fake:
                await async_main(
                    [
                        "-p",
                        f"任务{index}",
                        "--json",
                        "--state-dir",
                        str(_state(tmp_path)),
                        "--base-url",
                        fake.base_url,
                        "--workspace",
                        str(_ws(tmp_path)),
                    ],
                    stdout=io.StringIO(),
                )

        out = io.StringIO()
        code = await async_main(
            [
                "--list-sessions",
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=out,
        )
        assert code == 0
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        assert lines[0].startswith("# created\tsession_id\tmodel\tevents\tbudget")

        rows = [line.split("\t") for line in lines[1:]]
        assert len(rows) == 2
        for created, session_id, model, events, budget in rows:
            assert created and session_id and model
            assert int(events) >= 1
            assert budget == "-", "没有记录预算上限的会话显示 -"
        # 按创建时间倒序。
        assert rows[0][0] >= rows[1][0]

    def test_empty_state_dir_lists_nothing(self, tmp_path: Path) -> None:
        out = io.StringIO()
        import asyncio

        code = asyncio.run(
            async_main(
                [
                    "--list-sessions",
                    "--state-dir",
                    str(_state(tmp_path)),
                    "--workspace",
                    str(_ws(tmp_path)),
                ],
                stdout=out,
            )
        )
        assert code == 0
        assert "没有会话" in out.getvalue()


class TestReplSessionCommands:
    async def test_sessions_command_lists_sessions(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import start_new_session
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        provider = _NullProvider()

        startup = start_new_session(
            model="deepseek-chat",
            workspace=_ws(tmp_path),
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root", model="deepseek-chat", boundary=Boundary(workspace=_ws(tmp_path))
            ),
            state_dir=_state(tmp_path),
        )
        try:
            buffer = io.StringIO()
            console = Console(file=buffer, width=200)
            code = await run_repl(
                startup.agent,
                console=console,
                session=_ScriptedSession(["/sessions", "/exit"]),
                state_dir=_state(tmp_path),
                session_info=startup.info,
            )
            assert code == 0
            rendered = buffer.getvalue()
            assert startup.info.session_id in rendered
        finally:
            startup.close()

    async def test_fork_command_switches_branch(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import start_new_session
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        provider = _NullProvider()

        startup = start_new_session(
            model="deepseek-chat",
            workspace=_ws(tmp_path),
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root", model="deepseek-chat", boundary=Boundary(workspace=_ws(tmp_path))
            ),
            state_dir=_state(tmp_path),
        )
        startup.agent.add_user_message("第一问")
        try:
            buffer = io.StringIO()
            console = Console(file=buffer, width=200)
            await run_repl(
                startup.agent,
                console=console,
                session=_ScriptedSession(["/fork 1", "/exit"]),
                state_dir=_state(tmp_path),
                session_info=startup.info,
            )
            rendered = buffer.getvalue()
            assert "已分叉" in rendered
            assert len(list_sessions(state_dir=_state(tmp_path))) == 2
        finally:
            startup.close()

    async def test_fork_without_session_info_explains(self, tmp_path: Path) -> None:
        from meteor.agent import AgentHandle
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        provider = _NullProvider()

        agent = AgentHandle(
            id="root",
            spec=AgentSpec(
                name="root", model="deepseek-chat", boundary=Boundary(workspace=_ws(tmp_path))
            ),
            model=provider,
            tools=create_builtin_registry(),
        )
        buffer = io.StringIO()
        console = Console(file=buffer, width=200)
        await run_repl(
            agent,
            console=console,
            session=_ScriptedSession(["/fork 1", "/exit"]),
        )
        assert "没有落盘" in buffer.getvalue()


class _NullProvider:
    """符合 ModelProvider 协议的占位实现（REPL 的会话命令不调模型）。"""

    def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("会话命令不应调用模型")


class _ScriptedSession:
    """按预设序列返回输入的假 PromptSession。"""

    def __init__(self, inputs: list[str]) -> None:
        self._inputs = list(inputs)

    async def prompt_async(self, _message: str = "") -> str:
        if not self._inputs:
            raise EOFError
        return self._inputs.pop(0)

class TestReviewRegressions:
    async def test_repl_fork_rebinds_renderer_and_writes_new_branch(
        self, tmp_path: Path
    ) -> None:
        """REPL 执行 /fork 1 后继续对话：新分支输出能正常渲染、写入新日志、原日志不动。"""
        from meteor.app.session_wiring import start_new_session
        from meteor.model import ChatCompletionsProvider
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        ws = _ws(tmp_path)
        state = _state(tmp_path)
        script = parse_replies(
            [
                {"text": "原分支第一答"},
                {"text": "新分支的回答"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                startup = start_new_session(
                    model="deepseek-chat",
                    workspace=ws,
                    provider=provider,
                    tools=create_builtin_registry(),
                    spec=AgentSpec(
                        name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)
                    ),
                    state_dir=state,
                )
                try:
                    buffer = io.StringIO()
                    console = Console(file=buffer, width=200)
                    code = await run_repl(
                        startup.agent,
                        console=console,
                        session=_ScriptedSession(
                            ["第一问", "/fork 1", "分支上的提问", "/exit"]
                        ),
                        state_dir=state,
                        session_info=startup.info,
                    )
                    assert code == 0
                    rendered = buffer.getvalue()
                    assert "原分支第一答" in rendered
                    assert "已分叉" in rendered
                    # 关键：若没有重新绑定 renderer 到新分支的 EventStream，这句根本不会打印出来。
                    assert "新分支的回答" in rendered
                finally:
                    startup.close()

            captures = list(fake.captures)
        assert len(captures) == 2
        branch_sent = json.dumps(captures[1].request["messages"], ensure_ascii=False)
        assert "第一问" not in branch_sent
        assert "分支上的提问" in branch_sent

        sessions = list_sessions(state_dir=state)
        assert len(sessions) == 2

    async def test_cli_resume_preserves_session_model_and_cli_overrides_it(
        self, tmp_path: Path
    ) -> None:
        """--resume 默认沿用 session.json 里的 model；显式传 --model 时 CLI 优先。"""
        with FakeModel(parse_replies([{"text": "首轮"}])) as fake:
            code = await async_main(
                ["-p", "问1", "--json", "--model", "deepseek-reasoner", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
            )
            assert code == 0

        # 不传 --model：应沿用 deepseek-reasoner
        with FakeModel(parse_replies([{"text": "续轮"}])) as fake2:
            out2 = io.StringIO()
            code2 = await async_main(
                ["-p", "问2", "--json", "--resume", *_argv(tmp_path, fake2)],
                stdout=out2,
            )
            assert code2 == 0
            assert fake2.captures[0].request["model"] == "deepseek-reasoner"
            assert _json_lines(out2.getvalue())[0]["model"] == "deepseek-reasoner"

        # 显式传 --model：CLI 优先级高于 session.json
        with FakeModel(parse_replies([{"text": "覆盖"}])) as fake3:
            out3 = io.StringIO()
            code3 = await async_main(
                [
                    "-p",
                    "问3",
                    "--json",
                    "--resume",
                    "--model",
                    "deepseek-chat",
                    *_argv(tmp_path, fake3),
                ],
                stdout=out3,
            )
            assert code3 == 0
            assert fake3.captures[0].request["model"] == "deepseek-chat"
            assert _json_lines(out3.getvalue())[0]["model"] == "deepseek-chat"

    async def test_cli_catches_recovery_and_session_errors_cleanly(
        self, tmp_path: Path
    ) -> None:
        """脏日志（RecoveryError）、坏元信息（SessionMetaError）、工作区内 state_dir 都应返回退出码 2。"""
        ws = _ws(tmp_path)
        state = _state(tmp_path)

        # 1) state_dir 落在工作区内 → SessionLocationError → 退出码 2
        with FakeModel([]) as fake:
            err = io.StringIO()
            code = await async_main(
                [
                    "-p",
                    "hi",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(ws / "bad-state"),
                ],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "工作区" in err.getvalue()

        # 2) 脏日志（缺 TurnFinishedEvent）→ RecoveryError → 退出码 2
        with FakeModel(parse_replies([{"text": "答"}])) as fake:
            await async_main(["-p", "问", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO())
        info = list_sessions(state_dir=state)[0]
        lines = info.events_path.read_text(encoding="utf-8").splitlines()
        info.events_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

        with FakeModel([]) as fake:
            err = io.StringIO()
            code = await async_main(
                ["-p", "继续", "--resume", *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "会话错误" in err.getvalue()

        # 3) 损坏 session.json → SessionMetaError → 退出码 2
        info.meta_path.write_text("{坏掉", encoding="utf-8")
        with FakeModel([]) as fake:
            err = io.StringIO()
            code = await async_main(
                ["-p", "继续", "--session", info.session_id, *_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "会话错误" in err.getvalue()

    async def test_cli_passes_session_info_and_state_dir_to_repl(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """从 CLI 启动 REPL 时，必须传入 session_info 与 state_dir，否则 /fork 永远报未落盘。"""
        captured: dict[str, Any] = {}

        async def _fake_run_repl(
            agent: Any,
            *,
            console: Any = None,
            session: Any = None,
            state_dir: Any = None,
            session_info: Any = None,
        ) -> int:
            captured["agent"] = agent
            captured["state_dir"] = state_dir
            captured["session_info"] = session_info
            return 0

        monkeypatch.setattr("meteor.app.cli.run_repl", _fake_run_repl)
        with FakeModel([]) as fake:
            code = await async_main(
                [*_argv(tmp_path, fake)],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
        assert code == 0
        assert captured["state_dir"] == _state(tmp_path)
        assert captured["session_info"] is not None
        assert captured["session_info"].session_id


class TestM4SessionWiring:
    """M4 复盘回归：真实会话路径的压缩配置不能静默丢失。"""

    def test_new_session_defaults_match_documented_three(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import start_new_session
        from meteor.context.assembler import CompactingAssembler
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        ws = _ws(tmp_path)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        try:
            assert isinstance(startup.agent.assembler, CompactingAssembler)
            assert startup.agent.assembler.trigger == "model_self"
            assert "mark_context" in startup.agent.tools.names()
            assert startup.agent.full_output_dir == startup.info.temp_dir
            assert startup.agent.max_output_chars is None, "M4-6 默认按类型自动分档"
        finally:
            startup.close()

    def test_resume_keeps_compaction_and_session_temp_dir(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import resume_session, start_new_session
        from meteor.context.assembler import CompactingAssembler
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        ws = _ws(tmp_path)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        info = startup.info
        startup.close()

        restored = resume_session(
            info.session_id,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert isinstance(restored.agent.assembler, CompactingAssembler), (
                "恢复后压缩不能静默退回只投影的 DefaultContextAssembler"
            )
            assert restored.agent.full_output_dir == info.temp_dir
        finally:
            restored.close()

    def test_fork_keeps_compaction_and_new_branch_temp_dir(self, tmp_path: Path) -> None:
        from meteor.app.session_wiring import fork_session, start_new_session
        from meteor.context.assembler import CompactingAssembler
        from meteor.context.fork import ForkPoint
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        ws = _ws(tmp_path)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        base = startup.info
        startup.close()

        forked = fork_session(
            base,
            ForkPoint(),
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert isinstance(forked.agent.assembler, CompactingAssembler)
            assert forked.info is not None
            assert forked.agent.full_output_dir == forked.info.temp_dir
        finally:
            forked.close()

    def test_session_temp_dir_is_inside_the_permission_boundary(self, tmp_path: Path) -> None:
        """完整输出落在会话临时目录后，模型读它不该再申请越界批准。"""
        from meteor.agent import AgentHandle
        from meteor.app.permissions import wire_permissions
        from meteor.permission import AccessRequest, PermissionEngine
        from meteor.tools import create_builtin_registry
        from meteor.types import AgentSpec, Boundary

        ws = _ws(tmp_path)
        temp_dir = tmp_path / "session" / "tmp"
        temp_dir.mkdir(parents=True)
        output = temp_dir / "big_exec-c1.txt"
        output.write_text("完整输出", encoding="utf-8")

        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=ws)),
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            full_output_dir=temp_dir,
        )
        wire_permissions(
            agent, workspace=ws, rules_path=tmp_path / "no-rules.toml"
        )
        engine = agent.engine
        assert isinstance(engine, PermissionEngine)
        decision = engine.decide(
            AccessRequest(
                tool_name="read_file", action="read", paths=(str(output),)
            )
        )
        assert decision.verdict == "allow", "会话临时目录必须在能力边界内"
