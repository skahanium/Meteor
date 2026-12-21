"""双前端消费者（JSON 模式 + REPL）与 CLI 入口的端到端测试。"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from rich.console import Console

from meteor.agent import AgentHandle
from meteor.app.json_mode import run_json_mode
from meteor.app.repl import ReplRenderer, run_repl
from meteor.app.cli import async_main
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies, parse_script
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary


class _FakePromptSession:
    """用预设输入序列模拟 prompt_toolkit.PromptSession（支持 KeyboardInterrupt / EOFError）。"""

    def __init__(self, inputs: list[str | BaseException]) -> None:
        self._inputs = list(inputs)

    async def prompt_async(self, _message: str = "") -> str:
        if not self._inputs:
            raise EOFError
        item = self._inputs.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class TestJsonModeAndCli:
    async def test_json_mode_emits_valid_self_describing_jsonl(self, tmp_path: Path) -> None:
        (tmp_path / "notes.md").write_text("苹果\n香蕉\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "reasoning": "读一下 notes.md。",
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ],
                },
                {"text": "notes.md 里有苹果和香蕉。"},
            ]
        )
        stdout = io.StringIO()
        stderr = io.StringIO()

        with FakeModel(script) as fake:
            code = await async_main(
                [
                    "-p",
                    "读一下 notes.md",
                    "--json",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(tmp_path),
                ],
                stdout=stdout,
                stderr=stderr,
            )

        assert code == 0
        assert stderr.getvalue() == ""
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        events = [json.loads(line) for line in lines]

        # 每条事件都必须自描述并带血缘字段（ADR-0011 要求 1、2）
        for event in events:
            assert event["agent_id"] == "root"
            assert event["parent_id"] is None
            assert isinstance(event["type"], str)

        types = [e["type"] for e in events]
        assert types[0] == "user_message"
        assert "turn_started" in types
        assert "reasoning_delta" in types
        assert "tool_call_started" in types
        assert "tool_result" in types
        assert "text_delta" in types
        assert types[-1] == "turn_finished"

    async def test_json_mode_returns_exit_code_1_on_model_error(self, tmp_path: Path) -> None:
        script = parse_script([{"type": "fault", "fault": "http_error", "status": 500}])
        stdout = io.StringIO()
        stderr = io.StringIO()

        with FakeModel(script) as fake:
            code = await async_main(
                ["-p", "测试报错", "--json", "--base-url", fake.base_url, "--workspace", str(tmp_path)],
                stdout=stdout,
                stderr=stderr,
            )

        assert code == 1
        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        assert any(e["type"] == "error" for e in events)
        assert events[-1]["type"] == "turn_finished"
        assert events[-1]["finish_reason"] == "error"

    async def test_cli_single_prompt_text_mode(self, tmp_path: Path) -> None:
        script = parse_replies([{"reasoning": "简短思考", "text": "单次回复成功"}])
        stdout = io.StringIO()
        stderr = io.StringIO()

        with FakeModel(script) as fake:
            code = await async_main(
                ["-p", "说一句", "--base-url", fake.base_url, "--workspace", str(tmp_path)],
                stdout=stdout,
                stderr=stderr,
            )

        assert code == 0
        out = stdout.getvalue()
        assert "[思考]" in out
        assert "单次回复成功" in out

    async def test_cli_rejects_missing_api_key_for_remote_endpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("METEOR_API_KEY", raising=False)
        empty_toml = tmp_path / "empty.toml"
        empty_toml.write_text("", encoding="utf-8")

        stdout = io.StringIO()
        stderr = io.StringIO()
        code = await async_main(
            [
                "-p",
                "hi",
                "--base-url",
                "https://api.deepseek.com/v1",
                "--config",
                str(empty_toml),
            ],
            stdout=stdout,
            stderr=stderr,
        )
        assert code == 2
        assert "DEEPSEEK_API_KEY" in stderr.getvalue()

    async def test_cli_json_requires_prompt(self, tmp_path: Path) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with FakeModel([]) as fake:
            code = await async_main(
                ["--json", "--base-url", fake.base_url, "--workspace", str(tmp_path)],
                stdout=stdout,
                stderr=stderr,
            )
        assert code == 2
        assert "--prompt" in stderr.getvalue()

    def test_subprocess_cli_entry_with_fake_model(self, tmp_path: Path) -> None:
        """真实子进程运行 `python -m meteor -p ... --json` 验证打包入口与退出码。"""
        script = parse_replies([{"text": "来自子进程的回复"}])
        with FakeModel(script) as fake:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "meteor",
                    "-p",
                    "你好",
                    "--json",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(tmp_path),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        assert proc.returncode == 0, proc.stderr
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert any(e["type"] == "text_delta" and "来自子进程的回复" in e["text"] for e in events)


class TestReplInteractive:
    async def test_repl_runs_turns_snapshot_help_ctrl_c_and_exit(self, tmp_path: Path) -> None:
        (tmp_path / "hello.txt").write_text("world\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "hello.txt"}}
                    ]
                },
                {"text": "文件内容是 world。"},
            ]
        )
        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, width=120)
        session = _FakePromptSession(
            [
                KeyboardInterrupt(),  # 输入态 Ctrl-C：清空不退出
                "/help",
                "读 hello.txt",
                "/snapshot",
                "/exit",
            ]
        )

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=tmp_path),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                )
                code = await run_repl(agent, console=console, session=session)

        assert code == 0
        output = buf.getvalue()
        assert "已清空当前输入" in output
        assert "read_file" in output
        assert "文件内容是 world。" in output
        assert "status=completed" in output
        assert "steps=2" in output
        assert "再见" in output

    async def test_run_json_mode_direct_helper(self, tmp_path: Path) -> None:
        buf = io.StringIO()
        with FakeModel(parse_replies([{"text": "直接调用"}])) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=tmp_path),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                )
                code, result = await run_json_mode(agent, "测一下", stream=buf)
        assert code == 0
        assert result is not None and result.text == "直接调用"
        assert len(buf.getvalue().splitlines()) >= 4

    def test_repl_renderer_escapes_rich_markup_in_tool_and_error_events(self) -> None:
        """动态文本里包含 [/dim]、[stderr]、[red] 等方括号时，渲染绝不能崩溃或吞字。"""
        from meteor.types import (
            ErrorEvent,
            ToolCallStartedEvent,
            ToolResultBlock,
            ToolResultEvent,
        )

        buf = io.StringIO()
        renderer = ReplRenderer(Console(file=buf, force_terminal=False, width=160))
        renderer(
            ToolCallStartedEvent(
                agent_id="root",
                tool_call_id="c1",
                name="bash",
                arguments_raw='{"command": "echo [/dim][red]hi[/red]"}',
            )
        )
        renderer(
            ToolResultEvent(
                agent_id="root",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="c1",
                    content="[stderr] [/cyan] literal [0] bracket",
                    is_error=True,
                ),
            )
        )
        renderer(ErrorEvent(agent_id="root", code="Err", message="bad [/bold red] tag"))

        rendered = buf.getvalue()
        assert "[/dim][red]hi[/red]" in rendered
        assert "[stderr] [/cyan] literal [0] bracket" in rendered
        assert "bad [/bold red] tag" in rendered

    async def test_cli_rejects_nonexistent_workspace(self, tmp_path: Path) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        missing = tmp_path / "does-not-exist"
        with FakeModel([]) as fake:
            code = await async_main(
                ["-p", "hi", "--base-url", fake.base_url, "--workspace", str(missing)],
                stdout=stdout,
                stderr=stderr,
            )
        assert code == 2
        assert "工作区目录不存在" in stderr.getvalue()
