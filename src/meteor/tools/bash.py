"""核心原语：``bash``（ADR-0016）。

通用逃生舱与自造工具（L1/L2）的底座。核心工程保障：

* **跨平台委托**：命令构造与杀进程树全部委托给 ``ShellProvider``；
* **取消与超时双触发**：运行期并行监听 ``ctx.cancel.wait()`` 与超时上限，
  任一触发立刻杀整棵进程树（不残留孤儿进程、不锁死 stdout/stderr 管道）；
* **清晰返回**：合并 stdout/stderr，非零退出码标 ``is_error=True`` 并附带退出码。
"""

from __future__ import annotations

import asyncio
from typing import Any

from meteor.cancel import CancelError
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.shell import ShellProvider, default_shell_provider

__all__ = [
    "DEFAULT_BASH_TIMEOUT",
    "MAX_BASH_TIMEOUT",
    "MAX_GRANT_ITEMS",
    "BASH_SCHEMA",
    "make_bash_tool",
]

DEFAULT_BASH_TIMEOUT = 60.0
MAX_BASH_TIMEOUT = 600.0
#: 单次命令最多申请多少个越界值——人只该为少数几个具体值点头。
MAX_GRANT_ITEMS = 8

BASH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {
            "type": "string",
            "minLength": 1,
            "description": "要执行的 shell 命令（工作目录为当前工作区）",
        },
        "timeout": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": MAX_BASH_TIMEOUT,
            "description": f"超时秒数（默认 {int(DEFAULT_BASH_TIMEOUT)}，上限 {int(MAX_BASH_TIMEOUT)}）",
        },
        "grant_paths": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "maxItems": MAX_GRANT_ITEMS,
            "description": (
                "需要越界访问的具体文件路径（二段式授权）。每条命令都要人批准，"
                "批准只对这一次有效；宪法层路径（如 ~/.ssh）即使申请也会被拒绝。"
            ),
        },
        "grant_hosts": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "maxItems": MAX_GRANT_ITEMS,
            "description": (
                "需要访问的具体主机名（二段式授权）。批准的是具体主机，不是所有网络；"
                "且只在本次命令内有效。"
            ),
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


def _format_output(stdout_bytes: bytes, stderr_bytes: bytes) -> str:
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    if stdout and stderr:
        sep = "" if stdout.endswith("\n") else "\n"
        return f"{stdout}{sep}[stderr]\n{stderr}"
    if stdout:
        return stdout
    if stderr:
        return f"[stderr]\n{stderr}"
    return "（无输出）"


async def _drain_after_kill(
    comm_task: asyncio.Task[tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    """进程树被杀后短暂回收已缓冲输出并确保管道关闭，超时则直接取消读取任务。"""
    try:
        return await asyncio.wait_for(comm_task, timeout=0.5)
    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
        if not comm_task.done():
            comm_task.cancel()
            try:
                await comm_task
            except (asyncio.CancelledError, Exception):
                pass
        return b"", b""


def make_bash_tool(
    shell: ShellProvider | None = None,
    *,
    default_timeout: float = DEFAULT_BASH_TIMEOUT,
) -> Tool:
    """构造内置 ``bash`` 原语工具。"""
    provider = shell or default_shell_provider()

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        command = str(args["command"])
        timeout = float(args.get("timeout", default_timeout))

        argv = provider.build_argv(command)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=ctx.workspace,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # 收窄（ADR-0007 第 1 级）：只传白名单里的环境变量。
            # 不传 env 时子进程会继承 harness 的**全部**环境变量——包括 API key。
            env=provider.child_env(),
            **provider.spawn_kwargs(),
        )

        comm_task: asyncio.Task[tuple[bytes, bytes]] = asyncio.create_task(proc.communicate())
        cancel_task: asyncio.Task[str] = asyncio.create_task(ctx.cancel.wait())

        try:
            done, _pending = await asyncio.wait(
                {comm_task, cancel_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )

            # 1. 协作取消优先：立刻杀整棵进程树并向上抛 CancelError
            if cancel_task in done and comm_task not in done:
                reason = cancel_task.result()
                await provider.kill_process_tree(proc)
                await _drain_after_kill(comm_task)
                raise CancelError(reason)

            # 2. 超时：杀整棵进程树并把已有部分输出带回给模型
            if not done:
                cancel_task.cancel()
                await _silence_task(cancel_task)
                await provider.kill_process_tree(proc)
                out_bytes, err_bytes = await _drain_after_kill(comm_task)
                partial = _format_output(out_bytes, err_bytes)
                content = f"错误：命令执行超过 {timeout:g} 秒已超时并终止。\n{partial}"
                return ToolResult(
                    content=content,
                    is_error=True,
                    metadata={
                        "command": command,
                        "exit_code": None,
                        "timed_out": True,
                        "shell": provider.name,
                    },
                )

            # 3. 命令正常结束
            cancel_task.cancel()
            await _silence_task(cancel_task)
            stdout_bytes, stderr_bytes = comm_task.result()
            exit_code = proc.returncode if proc.returncode is not None else 0
            text = _format_output(stdout_bytes, stderr_bytes)
            if exit_code != 0:
                sep = "" if text.endswith("\n") else "\n"
                text = f"{text}{sep}[退出码：{exit_code}]"

            return ToolResult(
                content=text,
                is_error=(exit_code != 0),
                metadata={
                    "command": command,
                    "exit_code": exit_code,
                    "timed_out": False,
                    "shell": provider.name,
                },
            )
        except asyncio.CancelledError:
            cancel_task.cancel()
            await _silence_task(cancel_task)
            await provider.kill_process_tree(proc)
            await _drain_after_kill(comm_task)
            raise
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
                await _silence_task(cancel_task)

    return Tool(
        name="bash",
        description=(
            "在工作区执行一条 shell 命令并返回 stdout 与 stderr。"
            "适合运行测试、搜索、Git 命令或临时脚本；常规读取单个文件请优先使用 read_file。"
        ),
        parameters=BASH_SCHEMA,
        execute=execute,
        # 诚实声明：无法静态解析一条自由文本命令会碰什么（ADR-0016）。
        # 判定因此走 ask / 二段式显式授权，而不是假装能靠字符串匹配放行。
        access=ToolAccess(action="exec", opaque=True),
    )


async def _silence_task(task: asyncio.Task[Any]) -> None:
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
