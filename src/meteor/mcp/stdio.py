"""MCP 的 stdio 传输（M6-11）：启动子进程、按行收发、单独收 stderr、优雅关闭。

四条纪律（照 M6-10 调研出的 stdio 规范要点）：

* **一行一条消息**：写的时候加 ``\\n``；读的时候 ``readline``——不能内嵌换行；
* **stderr 单独收**：后台任务持续把 stderr 读进一个**有界**环形缓冲（只留末尾 N 行）。
  不读它会塞满管道、子进程卡死在写 stderr 上——"大量 stderr 不死锁"专门有用例；
* **单行上限 8 MiB**：``asyncio`` 的 ``StreamReader`` 默认只收 64 KiB，一个超长工具输出
  会让 ``readline`` 直接抛错——所以建子进程时把 ``limit`` 提上去；
* **关闭**：关 stdin（EOF）→ 等 ``grace`` 秒 → 还不退就交给 ``kill_process_tree`` 清进程组
  （与 ``bash`` 同一套，不让孙进程变孤儿）→ 收尾 stderr 任务。

本模块只管进程与字节；帧的语义在 ``jsonrpc.py``，请求/响应匹配在 ``client.py``。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meteor.tools.shell import default_shell_provider

__all__ = ["DEFAULT_STDERR_TAIL", "STDOUT_LINE_LIMIT", "StdioTransport"]

#: stderr 环形缓冲保留的行数（只留末尾——出问题时看末尾就够了）。
DEFAULT_STDERR_TAIL = 40

#: 单行上限：``StreamReader`` 默认 64 KiB 太小（一个超长工具输出就超），提到 8 MiB。
STDOUT_LINE_LIMIT = 8 * 1024 * 1024

#: 关闭时给子进程自己退出的宽限秒数（关了 stdin 之后）。
DEFAULT_CLOSE_GRACE = 2.0


@dataclass
class StdioTransport:
    """一个 stdio MCP 子进程。"""

    argv: tuple[str, ...]
    env: Mapping[str, str] | None = None
    cwd: Path | None = None
    #: 传给 ``create_subprocess_exec`` 的平台参数；缺省用 ``default_shell_provider()`` 的
    #: （POSIX 上是 ``start_new_session=True``——这样 ``killpg`` 能清整个进程组）。
    spawn_kwargs: dict[str, Any] = field(default_factory=dict)
    #: 进程组清理（与 ``bash`` 同款）；缺省用 ``default_shell_provider().kill_process_tree``。
    kill_tree: Callable[[asyncio.subprocess.Process], Awaitable[None]] | None = None
    stderr_tail_lines: int = DEFAULT_STDERR_TAIL

    _proc: asyncio.subprocess.Process | None = field(default=None, init=False, repr=False)
    _stderr_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _stderr: deque[str] = field(init=False, repr=False)
    _closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._stderr = deque(maxlen=self.stderr_tail_lines)

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self) -> None:
        if self._proc is not None:
            raise RuntimeError("StdioTransport 已经启动过")
        provider = default_shell_provider()
        spawn_kwargs = dict(self.spawn_kwargs) if self.spawn_kwargs else dict(provider.spawn_kwargs())
        if self.kill_tree is None:
            self.kill_tree = provider.kill_process_tree
        self._proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(self.env) if self.env is not None else None,
            cwd=str(self.cwd) if self.cwd is not None else None,
            limit=STDOUT_LINE_LIMIT,
            **spawn_kwargs,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        """持续读 stderr 进有界缓冲——不读就会塞满管道，子进程死在写 stderr 上。"""
        assert self._proc is not None and self._proc.stderr is not None
        stream = self._proc.stderr
        while True:
            chunk = await stream.readline()
            if not chunk:
                return
            self._stderr.append(chunk.decode("utf-8", errors="replace").rstrip("\n"))

    @property
    def pid(self) -> int | None:
        return None if self._proc is None else self._proc.pid

    @property
    def returncode(self) -> int | None:
        return None if self._proc is None else self._proc.returncode

    @property
    def stderr_tail(self) -> str:
        """stderr 末尾若干行（崩溃时拼进错误消息，供排查）。"""
        return "\n".join(self._stderr)

    # -- 帧读写 ------------------------------------------------------------ #

    async def read_line(self) -> str | None:
        """读一行（不含换行）。``None`` = 标准输出关闭（对端退出了）。"""
        assert self._proc is not None and self._proc.stdout is not None
        raw = await self._proc.stdout.readline()
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace").rstrip("\n")

    async def write_line(self, text: str) -> None:
        """写一行。管道断了由调用方（客户端）翻译成"崩溃"。"""
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((text + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def wait(self) -> int:
        assert self._proc is not None
        return await self._proc.wait()

    # -- 关闭 -------------------------------------------------------------- #

    async def close(self, *, grace: float = DEFAULT_CLOSE_GRACE) -> None:
        """关 stdin（EOF）→ 等 ``grace`` 秒 → 还不退就清进程组。幂等。"""
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), grace)
        except asyncio.TimeoutError:
            await self._kill(proc)
        await self._stop_stderr_task()

    async def _kill(self, proc: asyncio.subprocess.Process) -> None:
        if self.kill_tree is not None:
            await self.kill_tree(proc)
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 1.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                proc.kill()

    async def _stop_stderr_task(self) -> None:
        if self._stderr_task is None:
            return
        self._stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._stderr_task
        self._stderr_task = None
