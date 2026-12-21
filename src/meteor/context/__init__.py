"""上下文层：事件日志接缝与确定性上下文投影（ADR-0008 / 原则 2 / 原则 4）。

这一层回答两个问题：
1. 发生了什么？——由 append-only 的 ``EventLog`` 记录（M1 内存实现，M2 替换为落盘 JSONL）；
2. 模型这一轮该看到什么？——由 ``ContextAssembler`` 从日志确定性投影出 ``ModelRequest``。
"""

from meteor.context.assembler import (
    DEFAULT_IDENTITY_PROMPT,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.log import EventLog, InMemoryLog

__all__ = [
    "EventLog",
    "InMemoryLog",
    "DEFAULT_IDENTITY_PROMPT",
    "ContextAssembler",
    "DefaultContextAssembler",
]
