"""单轮执行辅助：把 Ctrl-C / SIGTERM 映射为协作取消（M5-7 信号升级）。

放在这里而不是某个前端里，是为了让 JSON 模式、CLI 单次模式与 TUI 都能复用同一套
取消语义（TUI 把 Ctrl-C 当按键事件，经 ``controller`` 注入走同一套两态逻辑），
而不必为了一个信号处理函数去加载任何前端库（见解耦地图）。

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
from meteor.cancel import CancelError
from meteor.types import AssistantMessageEvent, TurnStartedEvent, Usage

__all__ = [
    "run_turn_with_sigint",
    "TurnSignals",
    "SignalInstaller",
    "install_signal_handler",
    "CTRL_C_REASON",
    "FORCE_CANCEL_REASON",
    "SIGTERM_REASON",
]

CTRL_C_REASON = "用户按下 Ctrl-C"
FORCE_CANCEL_REASON = "强制中断"
SIGTERM_REASON = "SIGTERM"

#: 安装一个信号处理器并返回卸载函数；装不上返回 ``None``（如 Windows / 非主线程）。
SignalInstaller = Callable[
    [asyncio.AbstractEventLoop, signal.Signals, Callable[[], None]],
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


def install_signal_handler(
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
    controller: TurnSignals | None = None,
) -> RunResult:
    """运行一轮 ``run_agent``，期间把 Ctrl-C / SIGTERM 映射为协作取消。

    ``installer`` 可注入（端到端测试用它捕获 handler，手动触发信号而不发给真实进程）。
    ``controller`` 可注入（TUI 用：Textual 把 Ctrl-C 当按键事件交给自己的绑定，
    再调用这个控制器的 ``sigint()``——与信号路径共用同一套两态逻辑，M7-12）。
    """
    loop = asyncio.get_running_loop()
    signals = controller if controller is not None else TurnSignals(agent)
    install = installer if installer is not None else install_signal_handler
    removers: list[Callable[[], None]] = []
    for sig, handler in (
        (signal.SIGINT, signals.sigint),
        (signal.SIGTERM, signals.sigterm),
    ):
        remove = install(loop, sig, handler)
        if remove is not None:
            removers.append(remove)

    try:
        current = asyncio.create_task(run_agent(agent))
        signals.bind_task(current)
        return await current
    except CancelError:
        # 取消**之后**才抛出的 CancelError 会穿出 ``run_agent``（钩子在 ``before_request``
        # 上看到令牌已取消就 ``raise_if_cancelled()`` 是正当行为，M6-7）：令牌确实已取消时
        # 收敛成"本轮取消"，前端不必各自再兜一层。令牌没取消却抛出 CancelError 的，照常
        # 向上抛——不把钩子自己的 bug 伪装成取消。
        if not agent.cancel.is_cancelled:
            raise
        turn_id, steps, usage = _unfinished_turn_facts(agent)
        return RunResult(
            turn_id=turn_id, text="", finish_reason="cancelled",
            steps=steps, usage=usage, cancelled=True,
        )
    finally:
        for remove in removers:
            remove()


def _unfinished_turn_facts(agent: AgentHandle) -> tuple[str, int, Usage]:
    """从日志还原那一轮的 ``(turn_id, 模型请求数, 用量)``。

    ``abort_unfinished_turn`` 已经为它补齐了收尾事件，但 ``run_agent`` 里的局部变量
    （``turn_steps`` / ``turn_usage``）随异常一起丢了——**如实从日志算**，不编数字：
    步数 = 那一轮里助手消息的条数，用量 = 它们的 usage 之和。
    """
    events = agent.log.events_for(agent.id)
    start = -1
    turn_id = ""
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if isinstance(event, TurnStartedEvent):
            start, turn_id = index, event.turn_id
            break
    if start < 0:
        return "", 0, Usage()

    steps = 0
    usage = Usage()
    for event in events[start + 1 :]:
        if isinstance(event, AssistantMessageEvent):
            steps += 1
            usage = usage + event.usage
    return turn_id, steps, usage
