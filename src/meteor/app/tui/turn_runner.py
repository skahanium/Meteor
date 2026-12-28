"""在 TUI 里跑一轮（M7-10 / M7-12）：不装 SIGINT 处理器（Ctrl-C 交给按键绑定），SIGTERM 照常装。

单独成模块：``app.py``（界面）与 ``entry.py``（入口）都要用它，放哪边都会形成导入环。
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable

from meteor.agent import RunResult
from meteor.agent.handle import AgentHandle
from meteor.app.turn import TurnSignals, install_signal_handler, run_turn_with_sigint

__all__ = ["run_tui_turn", "tui_signal_installer"]


def tui_signal_installer(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
    handler: Callable[[], None],
) -> Callable[[], None] | None:
    """TUI 的信号安装器：SIGINT **不装**，SIGTERM 照常装。

    Textual 接管终端后 Ctrl-C 是按键事件（``cancel_turn`` 绑定 → 协作取消），
    不再作为 SIGINT 到达；若仍装上 SIGINT 处理器，一次 Ctrl-C 会被当成"进程信号"
    直接强杀当前轮。SIGTERM 没有按键替代品（容器 / 服务环境的标准停止信号），
    必须照常映射为协作取消——否则进程被默认动作直接杀掉，当前轮留不下收尾事件。
    """
    if sig == signal.SIGINT:
        return None
    return install_signal_handler(loop, sig, handler)


async def run_tui_turn(agent: AgentHandle, *, controller: TurnSignals | None = None) -> RunResult:
    """在 TUI 里跑一轮：Ctrl-C 由 ``MeteorApp.action_cancel_turn`` 经同一个 ``TurnSignals``
    控制器处理（第一次协作取消、第二次强制中断），不走进程信号。"""
    return await run_turn_with_sigint(agent, installer=tui_signal_installer, controller=controller)
