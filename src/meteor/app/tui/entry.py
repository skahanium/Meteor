"""TUI 入口：TTY 检查与启动（M7-10 / M7-12）。

**无 TTY 时 Textual 不报错也不降级**（探路 U9：退出码 0、把终端控制序列吐到 stderr），
所以入口必须自己检查 ``isatty()`` 并给出路——单次任务模式 ``-p`` / JSON 模式 ``--json``。
``meteor`` 不带 ``-p`` 时默认进 TUI（M7-12 起；REPL 已退役）。
"""

from __future__ import annotations

from pathlib import Path
from typing import TextIO

from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.app.tui.app import MeteorApp
from meteor.app.tui.approver import QueueApprover
from meteor.app.tui.turn_runner import run_tui_turn, tui_signal_installer
from meteor.config import Config
from meteor.credentials import KeysStore
from meteor.session import SessionInfo

__all__ = [
    "NoTtyError",
    "require_tty",
    "run_tui",
    "run_tui_turn",
    "tui_signal_installer",
]


class NoTtyError(RuntimeError):
    """当前进程没有终端，TUI 无法启动（附可读的出路）。"""


def require_tty(stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """确认标准输入 / 输出都是终端；不是就抛 ``NoTtyError`` 并指向 ``-p`` / ``--json``。

    Textual 在无 TTY 时会"假启动"（退出码 0、把控制序列写进 stderr），调用方必须先过这一关。
    """
    import sys

    streams: tuple[tuple[str, TextIO | None], ...] = (
        ("标准输入", stdin if stdin is not None else getattr(sys, "stdin", None)),
        ("标准输出", stdout if stdout is not None else getattr(sys, "stdout", None)),
    )
    for name, stream in streams:
        if stream is None or not stream.isatty():
            raise NoTtyError(
                f"{name}不是终端（TTY），无法启动 TUI。"
                + "请改用单次任务模式：meteor -p \"任务\"；或 JSON 模式：meteor --json -p \"任务\"。"
            )


async def run_tui(
    root: AgentHandle,
    *,
    stream: EventStream | None = None,
    approver: QueueApprover | None = None,
    session_info: SessionInfo | None = None,
    state_dir: Path | None = None,
    notices: tuple[str, ...] = (),
    config: Config | None = None,
    base_config: Config | None = None,
    keys: KeysStore | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """启动 TUI（阻塞到退出）。无 TTY 时抛 ``NoTtyError``，不进入 Textual。"""
    require_tty(stdin=stdin, stdout=stdout)
    app = MeteorApp(
        root,
        stream=stream,
        approver=approver,
        session_info=session_info,
        state_dir=state_dir,
        notices=notices,
        config=config,
        base_config=base_config,
        keys_store=keys,
    )
    try:
        await app.run_async()
    finally:
        # 热切换创建、由界面拥有的模型栈在退出时统一关闭（调用方的初始栈不归界面关）。
        await app.aclose_owned_stacks()
    return 0
