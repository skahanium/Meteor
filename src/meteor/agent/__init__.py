"""智能体层：运行句柄、轻量事件流、状态快照与核心循环 run_agent。

按原则 1 与原则 6：
* ``loop.py`` 控制在一屏可读（≤ 300 行），只负责循环编排；
* 智能体是循环的参数（``run_agent(agent: AgentHandle)``），单智能体只是树里只有一个节点。
"""

from meteor.agent.events import EventListener, EventStream, build_snapshot
from meteor.agent.fork import ForkedAgent, fork_agent
from meteor.agent.handle import AgentHandle, RunResult
from meteor.agent.loop import run_agent
from meteor.agent.recovery import RecoveryError, RestoredAgent, restore_agent
from meteor.agent.undo import (
    UndoError,
    UndoFailure,
    UndoOutcome,
    UndoPlan,
    UndoTarget,
    apply_undo,
    describe_undo_outcome,
    plan_undo,
)

__all__ = [
    "EventListener",
    "EventStream",
    "build_snapshot",
    "AgentHandle",
    "RunResult",
    "run_agent",
    "restore_agent",
    "fork_agent",
    "ForkedAgent",
    "RecoveryError",
    "RestoredAgent",
    "UndoError",
    "UndoFailure",
    "UndoOutcome",
    "UndoPlan",
    "UndoTarget",
    "plan_undo",
    "apply_undo",
    "describe_undo_outcome",
]
