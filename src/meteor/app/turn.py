"""单轮执行辅助：把 Ctrl-C（SIGINT）映射为协作取消。

放在这里而不是 ``repl.py``，是为了让 JSON 模式与 CLI 单次模式也能复用同一套
取消语义，而不必为了一个信号处理函数去加载 ``prompt_toolkit``（见解耦地图）。
"""

from __future__ import annotations

import asyncio
import signal

from meteor.agent.handle import AgentHandle, RunResult
from meteor.agent.loop import run_agent

__all__ = ["run_turn_with_sigint"]


async def run_turn_with_sigint(agent: AgentHandle) -> RunResult:
    """运行一轮 ``run_agent``，期间把 Ctrl-C 映射为 ``agent.cancel.cancel()``。

    这样取消会走完整的协作取消路径：模型流关闭、子进程树被杀、未完成的
    ``tool_call_id`` 补齐配对结果——而不是让 ``KeyboardInterrupt`` 直接掀翻事件循环。
    """
    loop = asyncio.get_running_loop()
    installed = False

    def _on_sigint() -> None:
        agent.cancel.cancel("用户按下 Ctrl-C")

    if hasattr(signal, "SIGINT"):
        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            installed = True
        except (NotImplementedError, RuntimeError, ValueError):
            installed = False

    try:
        return await run_agent(agent)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGINT)
