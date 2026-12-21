"""JSON 模式前端（ADR-0011 第二个消费者）。

只通过订阅 ``EventStream`` 工作，把每条事件按 ``to_dict()`` 序列化为一行 JSONL
写到输出流并立即刷新，不触碰核心循环的任何内部状态。

本模块刻意不导入 ``meteor.app.repl``：JSON 模式常用于 CI、管道与脚本环境，
不应为此加载 ``prompt_toolkit``。
"""

from __future__ import annotations

import json
import sys
from typing import TextIO

from meteor.agent.handle import AgentHandle, RunResult
from meteor.app.turn import run_turn_with_sigint
from meteor.model.base import ModelError
from meteor.types import AgentEvent

__all__ = ["JsonEventWriter", "run_json_mode"]


class JsonEventWriter:
    """事件流 → JSONL 行的纯消费者。"""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = sys.stdout if stream is None else stream

    def __call__(self, event: AgentEvent) -> None:
        line = json.dumps(event.to_dict(), ensure_ascii=False)
        self._stream.write(line + "\n")
        self._stream.flush()


async def run_json_mode(
    agent: AgentHandle,
    prompt: str,
    *,
    stream: TextIO | None = None,
) -> tuple[int, RunResult | None]:
    """执行单次任务并将全部事件以 JSONL 输出。

    Returns:
        ``(exit_code, result)``：0 表示正常完成，130 表示取消，1 表示模型错误。
    """
    writer = JsonEventWriter(stream=stream)
    unsubscribe = agent.events.add_listener(writer)
    try:
        agent.add_user_message(prompt)
        try:
            result = await run_turn_with_sigint(agent)
        except ModelError:
            return 1, None
        return (130 if result.cancelled else 0), result
    finally:
        unsubscribe()
