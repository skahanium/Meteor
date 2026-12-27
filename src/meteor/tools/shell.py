"""轻层跨平台 Shell 提供者（ADR-0007 / 愿景第四节）。

把命令构造与"杀整棵进程树"抽象成 ``ShellProvider``：

* **macOS / Linux**：``PosixBashProvider``——使用非登录 ``bash -c``（避免加载用户
  profile 时往 stderr 吐出环境警告污染工具输出），以独立会话启动子进程组，
  终止时用 ``killpg`` 先 ``SIGTERM`` 再 ``SIGKILL``；即使 shell 进程自身已退出，
  仍会清理同一进程组里的残留孙进程，防止孤儿进程继续占用输出管道；
* **Windows**：``WindowsPowerShellProvider``——使用 ``powershell -NoProfile``，
  以独立进程组启动，终止时用 ``taskkill /T /F /PID`` 清理整棵进程树。
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Any, Protocol

__all__ = [
    "ENV_ALLOWLIST",
    "SENSITIVE_PREFIXES",
    "SENSITIVE_EXACT",
    "child_env_from",
    "apply_sandbox",
    "ShellProvider",
    "PosixBashProvider",
    "WindowsPowerShellProvider",
    "default_shell_provider",
]


class ShellProvider(Protocol):
    """命令执行后端的平台抽象。"""

    @property
    def name(self) -> str: ...

    def build_argv(self, command: str) -> tuple[str, ...]:
        """构造传递给 ``create_subprocess_exec`` 的参数序列。"""
        ...

    def spawn_kwargs(self) -> dict[str, Any]:
        """返回启动子进程时需要的平台参数（如新建进程组）。"""
        ...

    def child_env(self) -> dict[str, str]:
        """返回**允许传给子进程**的环境变量（收窄，ADR-0007 第 1 级）。

        **白名单，不是黑名单**：黑名单永远漏。只有列出的变量会传给子进程，
        其余一律不传——"没给的东西就用不了"，这一条不需要操作系统强制。
        """
        ...

    async def kill_process_tree(
        self, proc: asyncio.subprocess.Process, *, grace_seconds: float = 0.3
    ) -> None:
        """终止子进程及其全部后代进程，并等待其退出回收。"""
        ...


#: 允许传给子进程的环境变量（白名单）。其余一律不传。
#: - ``PATH`` / ``HOME``：不传的话一半命令跑不起来；
#: - ``LANG`` / ``LC_ALL``：影响 Python 等程序的输出编码；
#: - ``TMPDIR``：临时文件位置（不传则用 /tmp，通常也没问题）；
#: - ``TERM``：少数程序会读它决定是否输出颜色。
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TERM",
    # Windows 平台必需项
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "WINDIR",
)

#: 已知敏感变量族**即使出现在白名单里也要剔除**（双保险）。
#: 这不是黑名单——黑名单是"只挡这些"，这里是"白名单之外再加一道"。
SENSITIVE_PREFIXES: tuple[str, ...] = (
    "DEEPSEEK_",
    "METEOR_",
    "AWS_",
    "GITHUB_",
    "OPENAI_",
    "ANTHROPIC_",
    "GOOGLE_",
    "AZURE_",
    "SSH_",
    "GPG_",
)
SENSITIVE_EXACT: tuple[str, ...] = (
    "SSH_AUTH_SOCK",
    "GPG_TTY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)


def child_env_from(environ: Mapping[str, str]) -> dict[str, str]:
    """从给定环境里筛出允许传给子进程的变量。

    ``environ`` 参数只为可测试性：测试可以传一份构造好的环境，
    不必修改真实的 ``os.environ``。
    """
    result: dict[str, str] = {}
    for key, value in environ.items():
        upper = key.upper()
        if upper not in ENV_ALLOWLIST:
            continue
        if upper.startswith(SENSITIVE_PREFIXES) or upper in SENSITIVE_EXACT:
            continue
        result[key] = value
    return result


def apply_sandbox(
    argv: tuple[str, ...], sandbox: Any | None, policy: Any | None
) -> tuple[str, ...]:
    """可选的 argv 包装接缝（M6-3）：有沙箱且有策略时包一层，否则原样返回。

    **刻意不改 ``build_argv`` / ``child_env`` / ``kill_process_tree`` 的既有语义**：
    收窄（第 1 级）仍然是第一道——"没给的东西就用不了"；沙箱（第 2 级）是第二道——
    "给了的也不许越界用"。两层各管一段，谁也不替代谁。

    ``sandbox`` / ``policy`` 声明成 ``Any``：本模块不必认识 ``sandbox/`` 的类型，
    只需要一个 ``wrap(argv, *, policy)``——与 ``ToolContext.engine`` 同款。
    """
    if sandbox is None or policy is None:
        return tuple(argv)
    return tuple(sandbox.wrap(argv, policy=policy))


class PosixBashProvider:
    """macOS / Linux 下的 bash 提供者。"""

    def __init__(self, executable: str = "bash") -> None:
        self._executable = executable

    @property
    def name(self) -> str:
        return "bash"

    def build_argv(self, command: str) -> tuple[str, ...]:
        # 默认不用 -lc（login shell）：登录脚本里的警告（如 ShellDetectionFailure）
        # 会混进 stderr 污染工具输出。
        return (self._executable, "-c", command)

    def spawn_kwargs(self) -> dict[str, Any]:
        return {"start_new_session": True}

    def child_env(self) -> dict[str, str]:
        return child_env_from(os.environ)

    async def kill_process_tree(
        self, proc: asyncio.subprocess.Process, *, grace_seconds: float = 0.3
    ) -> None:
        pid = proc.pid
        killpg = getattr(os, "killpg", None)
        sigterm = getattr(signal, "SIGTERM", None)
        sigkill = getattr(signal, "SIGKILL", None)

        # 即使 shell 主进程已退出，后台孙进程（如 `sleep 30 &`）仍可能留在同一进程组，
        # 因此无条件对进程组发信号（若整组已退出则 ProcessLookupError 直接忽略）。
        if killpg is not None and sigterm is not None:
            try:
                killpg(pid, sigterm)
            except ProcessLookupError:
                await _wait_exit(proc, 0.2)
                return
            except PermissionError:
                _safe_terminate(proc)
        else:
            _safe_terminate(proc)

        if await _wait_group_exit(proc, pid, killpg, grace_seconds):
            return

        if killpg is not None and sigkill is not None:
            try:
                killpg(pid, sigkill)
            except ProcessLookupError:
                pass
            except PermissionError:
                _safe_kill(proc)
        else:
            _safe_kill(proc)

        await _wait_exit(proc, 1.0)


class WindowsPowerShellProvider:
    """Windows 下的 PowerShell 提供者（轻层跨平台骨架）。"""

    def __init__(self, executable: str = "powershell") -> None:
        self._executable = executable

    @property
    def name(self) -> str:
        return "powershell"

    def build_argv(self, command: str) -> tuple[str, ...]:
        return (self._executable, "-NoProfile", "-NonInteractive", "-Command", command)

    def spawn_kwargs(self) -> dict[str, Any]:
        flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flag} if flag else {}

    def child_env(self) -> dict[str, str]:
        return child_env_from(os.environ)

    async def kill_process_tree(
        self, proc: asyncio.subprocess.Process, *, grace_seconds: float = 0.3
    ) -> None:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=max(grace_seconds, 1.0))
        except (OSError, asyncio.TimeoutError):
            _safe_kill(proc)

        await _wait_exit(proc, 1.0)


def default_shell_provider(platform: str | None = None) -> ShellProvider:
    """按平台返回默认的 Shell 提供者。"""
    target = sys.platform if platform is None else platform
    if target.startswith("win"):
        return WindowsPowerShellProvider()
    return PosixBashProvider()


def _safe_terminate(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.terminate()
    except ProcessLookupError:
        pass


def _safe_kill(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _group_alive(pid: int, killpg: Any) -> bool:
    if killpg is None:
        return False
    try:
        killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_exit(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    if proc.returncode is not None:
        return True
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        return proc.returncode is not None


async def _wait_group_exit(
    proc: asyncio.subprocess.Process,
    pid: int,
    killpg: Any,
    timeout: float,
) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if proc.returncode is None:
            if remaining <= 0:
                return False
            await _wait_exit(proc, min(0.02, remaining))
        elif not _group_alive(pid, killpg):
            return True
        else:
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.02, remaining))
