"""单轮执行辅助：把 Ctrl-C / SIGTERM 映射为协作取消（M5-7 信号升级）。

放在这里而不是 ``repl.py``，是为了让 JSON 模式与 CLI 单次模式也能复用同一套
取消语义，而不必为了一个信号处理函数去加载 ``prompt_toolkit``（见解耦地图）。

三条信号纪律：

* 第一次 SIGINT → 协作取消（模型流关闭、子进程树被杀、未完成的 ``tool_call_id`` 补齐）；
* **二次 SIGINT → 强制中断**：升级取消原因并取消当前轮任务，让忽略协作取消的工具
  也被打断——仍走 ``run_agent`` 的取消收尾路径，事件成对、不留下悬空调用；
* SIGTERM 也映射为协作取消（容器/服务环境里的标准停止信号）。
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable

from meteor.agent.handle import AgentHandle, RunResult
from meteor.agent.loop import run_agent

__all__ = [
    "run_turn_with_sigint",
    "TurnSignals",
    "SignalInstaller",
    "CTRL_C_REASON",
    "FORCE_CANCEL_REASON",
    "SIGTERM_REASON",
]

CTRL_C_REASON = "用户按下 Ctrl-C"
FORCE_CANCEL_REASON = "强制中断"
SIGTERM_REASON = "SIGTERM"

#: 安装一个信号处理器并返回卸载函数；装不上返回 ``None``（如 Windows / 非主线程）。
SignalInstaller = Callable[
    [asyncio.AbstractEventLoop, "signal.Signals", Callable[[], None]],
    Callable[[], None] | None,
]


class TurnSignals:
    """一轮的 SIGINT / SIGTERM 处理器（独立成对象，测试可直接调用而不依赖真信号）。

    * 第一次 SIGINT 触发协作取消；
    * 第二次 SIGINT 升级为强制中断：先更新取消原因（供事件如实记录），再取消当前轮任务，
      打断不响应协作取消的工具；循环的 ``CancelledError`` 分支完成配对收尾并正常返回。
    """

    def __init__(self, agent: AgentHandle) -> None:
        self.agent = agent
        self._pressed = False
        self._forced = False
        self._task: asyncio.Task[RunResult] | None = None

    def bind_task(self, task: asyncio.Task[RunResult]) -> None:
        self._task = task

    def sigint(self) -> None:
        if self._pressed or self.agent.cancel.is_cancelled:
            # 已经取消过（含 SIGTERM 先到）：这一次 Ctrl-C 直接升级为强制中断。
            self.force()
            return
        self._pressed = True
        self.agent.cancel.cancel(CTRL_C_REASON)

    def sigterm(self) -> None:
        self.agent.cancel.cancel(SIGTERM_REASON)

    def force(self) -> None:
        if self._forced:
            return
        self._forced = True
        self._pressed = True
        if self.agent.cancel.is_cancelled:
            self.agent.cancel.escalate(FORCE_CANCEL_REASON)
        else:
            self.agent.cancel.cancel(FORCE_CANCEL_REASON)
        task = self._task
        if task is not None and not task.done():
            task.cancel()


def _install_signal_handler(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
    handler: Callable[[], None],
) -> Callable[[], None] | None:
    try:
        loop.add_signal_handler(sig, handler)
    except (NotImplementedError, RuntimeError, ValueError):
        return None

    def remove() -> None:
        loop.remove_signal_handler(sig)

    return remove


async def run_turn_with_sigint(
    agent: AgentHandle,
    *,
    installer: SignalInstaller | None = None,
) -> RunResult:
    """运行一轮 ``run_agent``，期间把 Ctrl-C / SIGTERM 映射为协作取消。

    ``installer`` 可注入（端到端测试用它捕获 handler，手动触发信号而不发给真实进程）。
    """
    loop = asyncio.get_running_loop()
    controller = TurnSignals(agent)
    install = installer if installer is not None else _install_signal_handler
    removers: list[Callable[[], None]] = []
    for sig, handler in (
        (signal.SIGINT, controller.sigint),
        (signal.SIGTERM, controller.sigterm),
    ):
        remove = install(loop, sig, handler)
        if remove is not None:
            removers.append(remove)

    try:
        current = asyncio.create_task(run_agent(agent))
        controller.bind_task(current)
        return await current
    finally:
        for remove in removers:
            remove()
