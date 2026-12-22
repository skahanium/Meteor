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
        assert int(meta["restored_events"]) == 0, "从第一次提问之前分叉"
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
        assert lines[0].startswith("# created\tsession_id\tmodel\tevents")

        rows = [line.split("\t") for line in lines[1:]]
        assert len(rows) == 2
        for created, session_id, model, events in rows:
            assert created and session_id and model
            assert int(events) >= 1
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
