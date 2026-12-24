"""轻层跨平台 ShellProvider 与核心原语 bash 的测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.tools import (
    PosixBashProvider,
    ToolContext,
    WindowsPowerShellProvider,
    create_builtin_registry,
    default_shell_provider,
    execute_tool_call,
    make_bash_tool,
)
from meteor.types import ToolCallBlock


def make_ctx(workspace: Path, cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(agent_id="root", workspace=workspace, cancel=cancel or CancelToken())


async def call_bash(
    workspace: Path,
    args: dict[str, object],
    *,
    cancel: CancelToken | None = None,
    max_output_chars: int = 20_000,
):
    registry = create_builtin_registry()
    call = ToolCallBlock(
        id="call_bash_1",
        name="bash",
        arguments_raw=json.dumps(args, ensure_ascii=False),
    )
    return await execute_tool_call(
        call,
        registry,
        make_ctx(workspace, cancel=cancel),
        max_output_chars=max_output_chars,
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_for_pid_file(path: Path, timeout: float = 2.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        await asyncio.sleep(0.01)
    raise AssertionError(f"等待子进程 PID 文件 {path} 超时")


class TestShellProviders:
    def test_posix_bash_provider_contract(self) -> None:
        provider = PosixBashProvider()
        assert provider.name == "bash"
        assert provider.build_argv("echo hi") == ("bash", "-c", "echo hi")
        assert provider.spawn_kwargs() == {"start_new_session": True}

    def test_windows_powershell_provider_contract(self) -> None:
        provider = WindowsPowerShellProvider()
        assert provider.name == "powershell"
        argv = provider.build_argv("Get-ChildItem")
        assert argv[0] == "powershell"
        assert "-NoProfile" in argv
        assert argv[-2:] == ("-Command", "Get-ChildItem")

    def test_default_shell_provider_selects_by_platform(self) -> None:
        assert isinstance(default_shell_provider("darwin"), PosixBashProvider)
        assert isinstance(default_shell_provider("linux"), PosixBashProvider)
        assert isinstance(default_shell_provider("win32"), WindowsPowerShellProvider)

    def test_builtin_registry_order_and_specs(self) -> None:
        """注册顺序固定：说明书前缀抖动会打掉前缀缓存（ADR-0016 的原语表顺序）。

        默认含 M4-4 的两个上下文控制原语（ADR-0014 定稿"交给模型"）；
        四个核心原语的相对顺序不变。
        """
        registry = create_builtin_registry()
        expected = (
            "read_file",
            "write_file",
            "edit_file",
            "bash",
            "mark_context",
            "sweep_context",
        )
        assert registry.names() == expected
        assert [spec.name for spec in registry.specs()] == list(expected)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX bash 集成测试")
class TestBashExecution:
    async def test_runs_in_workspace_and_returns_stdout(self, tmp_path: Path) -> None:
        result = await call_bash(tmp_path, {"command": "pwd && echo 你好世界"})
        assert result.is_error is False
        assert str(tmp_path.resolve()) in result.content
        assert "你好世界" in result.content
        assert result.metadata is not None
        assert result.metadata["exit_code"] == 0
        assert result.metadata["timed_out"] is False
        assert result.metadata["shell"] == "bash"

    async def test_merges_stderr_and_reports_nonzero_exit_code(self, tmp_path: Path) -> None:
        result = await call_bash(
            tmp_path,
            {"command": "echo out_line; echo err_line >&2; exit 7"},
        )
        assert result.is_error is True
        assert "out_line" in result.content
        assert "[stderr]" in result.content
        assert "err_line" in result.content
        assert "[退出码：7]" in result.content
        assert result.metadata is not None
        assert result.metadata["exit_code"] == 7

    async def test_silent_command_returns_explicit_empty_marker(self, tmp_path: Path) -> None:
        result = await call_bash(tmp_path, {"command": "true"})
        assert result.is_error is False
        assert result.content == "（无输出）"

    async def test_large_output_truncated_by_pipeline(self, tmp_path: Path) -> None:
        result = await call_bash(
            tmp_path,
            {"command": "python3 -c 'print(\"A\" * 1500)'"},
            max_output_chars=200,
        )
        assert result.is_error is False
        assert len(result.content) <= 200
        assert "已截断中间" in result.content
        assert result.metadata is not None
        assert result.metadata["truncated"] is True

    async def test_timeout_kills_entire_process_tree_without_orphans(
        self, tmp_path: Path
    ) -> None:
        """超时必须杀掉整棵进程组（包含后台 sleep 孙进程），且不锁死输出管道。"""
        pid_file = tmp_path / "child.pid"
        cmd = f"echo started; sleep 30 & echo $! > {pid_file}; wait"
        started = time.monotonic()
        result = await call_bash(tmp_path, {"command": cmd, "timeout": 0.25})
        elapsed = time.monotonic() - started

        assert result.is_error is True
        assert "超时" in result.content
        assert result.metadata is not None
        assert result.metadata["timed_out"] is True
        assert elapsed < 2.0

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # 给操作系统极短时间完成回收
        await asyncio.sleep(0.05)
        assert _pid_alive(child_pid) is False

    async def test_cancel_token_kills_entire_process_tree_promptly(
        self, tmp_path: Path
    ) -> None:
        """CancelToken 触发时应立刻杀整棵进程树并向上抛出 CancelError。"""
        pid_file = tmp_path / "cancel_child.pid"
        cmd = f"sleep 30 & echo $! > {pid_file}; wait"
        token = CancelToken()

        task = asyncio.create_task(
            call_bash(tmp_path, {"command": cmd, "timeout": 10.0}, cancel=token)
        )
        child_pid = await _wait_for_pid_file(pid_file)
        assert _pid_alive(child_pid) is True

        started = time.monotonic()
        token.cancel("用户按下 Ctrl-C")
        with pytest.raises(CancelError, match="用户按下 Ctrl-C"):
            await asyncio.wait_for(task, timeout=2.0)
        elapsed = time.monotonic() - started

        assert elapsed < 1.5
        await asyncio.sleep(0.05)
        assert _pid_alive(child_pid) is False

    async def test_asyncio_task_cancel_kills_process_tree(self, tmp_path: Path) -> None:
        pid_file = tmp_path / "task_child.pid"
        cmd = f"sleep 30 & echo $! > {pid_file}; wait"
        tool = make_bash_tool()

        async def run() -> object:
            return await tool.execute({"command": cmd, "timeout": 10.0}, make_ctx(tmp_path))

        task = asyncio.create_task(run())
        child_pid = await _wait_for_pid_file(pid_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)

        await asyncio.sleep(0.05)
        assert _pid_alive(child_pid) is False

    async def test_invalid_bash_args_blocked_by_pipeline(self, tmp_path: Path) -> None:
        r1 = await call_bash(tmp_path, {"command": ""})
        assert r1.is_error is True and "$.command" in r1.content

        r2 = await call_bash(tmp_path, {"command": "echo hi", "timeout": 0})
        assert r2.is_error is True and "$.timeout" in r2.content

        r3 = await call_bash(tmp_path, {"command": "echo hi", "timeout": True})
        assert r3.is_error is True and "$.timeout" in r3.content


    async def test_stdin_is_devnull_so_reading_stdin_never_hangs(self, tmp_path: Path) -> None:
        """命令读取 stdin 时应立刻收到 EOF，绝不能挂起或抢占 REPL 输入。"""
        result = await call_bash(tmp_path, {"command": "cat", "timeout": 2.0})
        assert result.is_error is False
        assert result.content == "（无输出）"

    async def test_timeout_kills_orphan_grandchild_even_after_shell_exits(
        self, tmp_path: Path
    ) -> None:
        """即使 bash 主进程已退出，后台孙进程继续占住管道导致超时时也必须被进程组清掉。"""
        pid_file = tmp_path / "bg_orphan.pid"
        cmd = f"sleep 30 & echo $! > {pid_file}"
        result = await call_bash(tmp_path, {"command": cmd, "timeout": 0.25})

        assert result.is_error is True
        assert result.metadata is not None
        assert result.metadata["timed_out"] is True

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        await asyncio.sleep(0.05)
        assert _pid_alive(child_pid) is False
