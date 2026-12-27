"""沙箱能力探测（ADR-0022 的降级语义）。

**探测自己坏了不能掀翻启动**——所有失败路径都返回"不可用 + 人可读原因"，
绝不抛异常。降级不是错误：会话照常进行，只是横幅与日志要如实说明
（``SandboxDegradedEvent``）。

M6-1 实测：本机 ``/usr/bin/sandbox-exec`` 存在且能拦住越界，
所以"可用"的判定包含一次**最小自检**——"可执行文件存在"不等于"能用"。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = ["SANDBOX_EXEC", "SandboxProbe", "SandboxUnavailable", "probe_sandbox"]

#: macOS Seatbelt 的可执行文件（M6-1 实测本机存在）。
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")

#: 最小自检 profile：只确认 ``sandbox-exec`` 能启动子进程，
#: 不放行任何路径——自检通过不代表策略正确，只代表机制可用。
#: 必须带 ``process-fork``：M6-1 实测少了它，连 ``echo a | tr`` 都会失败。
_SELF_CHECK_PROFILE = (
    "(version 1)(deny default)(allow process-exec)(allow process-fork)(allow file-read*)"
)
_SELF_CHECK_ARGV = ("/usr/bin/true",)
#: 自检超时（秒）。**拍的，待实测调整**——自检只跑 ``/usr/bin/true``，
#: 正常是毫秒级；给 10 秒是为了不在冷启动时误判成不可用。
_SELF_CHECK_TIMEOUT = 10.0


class SandboxUnavailable(Exception):
    """自检失败。``probe_sandbox`` 会把它转成"不可用 + 原因"，不会往外抛。"""


@dataclass(frozen=True)
class SandboxProbe:
    """一次能力探测的结论（纯数据）。

    ``reason`` 在不可用时是**人可读**的降级原因，会进横幅与
    ``SandboxDegradedEvent``；可用时是一句"为什么可用"的说明。
    """

    available: bool
    platform: str
    reason: str
    executable: Path | None = None


def _default_self_check(executable: Path) -> None:
    """跑一次最小 profile，确认 ``sandbox-exec`` 真的能启动子进程。

    Raises:
        SandboxUnavailable: 退出码非 0 或超时。
    """
    try:
        proc = subprocess.run(
            [str(executable), "-p", _SELF_CHECK_PROFILE, "--", *_SELF_CHECK_ARGV],
            capture_output=True,
            timeout=_SELF_CHECK_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxUnavailable(f"自检超时（{_SELF_CHECK_TIMEOUT} 秒）") from exc
    except OSError as exc:
        raise SandboxUnavailable(f"自检无法启动：{exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:120]
        raise SandboxUnavailable(f"自检失败（exit {proc.returncode}）：{detail or '无输出'}")


def _probe(
    target: str,
    executable: Path,
    self_check: Callable[[Path], None],
) -> SandboxProbe:
    if not target.startswith("darwin"):
        return SandboxProbe(
            available=False,
            platform=target,
            reason=f"非 macOS 平台（{target}）：第 2 级沙箱只在 macOS Seatbelt 上实现",
            executable=executable,
        )
    if not executable.exists():
        return SandboxProbe(
            available=False,
            platform=target,
            reason=f"找不到 sandbox-exec：{executable}",
            executable=executable,
        )
    if not os.access(executable, os.X_OK):
        return SandboxProbe(
            available=False,
            platform=target,
            reason=f"sandbox-exec 不可执行：{executable}",
            executable=executable,
        )
    try:
        self_check(executable)
    except SandboxUnavailable as exc:
        return SandboxProbe(
            available=False,
            platform=target,
            reason=str(exc),
            executable=executable,
        )
    return SandboxProbe(
        available=True,
        platform=target,
        reason="macOS Seatbelt 可用（自检通过）",
        executable=executable,
    )


def probe_sandbox(
    *,
    platform: str | None = None,
    executable: Path | None = None,
    self_check: Callable[[Path], None] | None = None,
) -> SandboxProbe:
    """探测本机能不能用第 2 级沙箱。

    三个参数都是**为可测性**留的注入点（与 ``child_env_from(environ)`` 同款）：
    测试传构造好的平台 / 路径 / 自检函数，不必真的改 ``sys.platform`` 或动文件系统。

    **永不抛异常**：连 ``exists()`` / ``access()`` 自己抛异常都会被外层接住，
    转成"不可用 + 原因"。只捕 ``Exception``——``KeyboardInterrupt`` 与
    ``asyncio.CancelledError`` 必须照常透传。
    """
    target = sys.platform if platform is None else platform
    exe = SANDBOX_EXEC if executable is None else executable
    check = _default_self_check if self_check is None else self_check
    try:
        return _probe(target, exe, check)
    except Exception as exc:  # noqa: BLE001 —— 探测自己坏了也不能掀翻启动
        return SandboxProbe(
            available=False,
            platform=target,
            reason=f"探测抛异常：{type(exc).__name__}: {exc}",
            executable=exe,
        )
