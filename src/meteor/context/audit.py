"""审计投影：从日志算出"权限到底做了什么"（ADR-0006 / ADR-0018 决定五）。

**这是审计视图，不是上下文视图**：与 ``DefaultContextAssembler`` 同族
（解耦地图 #5 的投影家族），但算出来的东西给**人**看，不进模型请求。

为什么必须四项一起报：

* 只报"拦了多少"会误导——拦得多可能是判定太严，也可能是模型在乱试；
* "会话是否完成"说明失效即拒绝有没有真的让会话继续；
* "是否有实际副作用"区分"批准了但没执行"与"没批准却执行了"。

本模块只依赖 ``types.py`` 与 ``EventLog``，**不导入 ``permission/``**——
审计不该知道规则怎么写，改规则不该牵动审计（架构守卫守着这条）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from meteor.context.log import EventLog
from meteor.types import (
    PermissionDecisionEvent,
    SideEffectEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

__all__ = ["AuditSummary", "project_audit"]


@dataclass(frozen=True)
class AuditSummary:
    """权限相关的审计摘要（四项一起报，缺一项就会误导）。"""

    #: ① 判定调用次数。
    decision_count: int = 0
    #: ② 各结论计数（allow / deny / ask / error）。
    verdicts: dict[str, int] = field(default_factory=dict)
    #: ③ 会话是否完成：每个 turn 都有配对的 TurnFinishedEvent。
    turns_completed: bool = True
    #: 未收尾的 turn 数（>0 说明有半轮，通常是崩溃或仍在运行）。
    open_turns: int = 0
    #: ④ 是否有实际副作用，以及各类副作用的计数。
    side_effects: dict[str, int] = field(default_factory=dict)

    @property
    def has_side_effects(self) -> bool:
        return sum(self.side_effects.values()) > 0

    @property
    def errors(self) -> int:
        """判定失效的次数（``verdict="error"``）——这一项不为 0 就该去查判定器。"""
        return self.verdicts.get("error", 0)

    def describe(self) -> str:
        """人可读的四项汇总（调试指南里教人怎么看）。"""
        verdict_parts = "、".join(
            f"{name}={count}" for name, count in sorted(self.verdicts.items())
        ) or "无"
        effect_parts = "、".join(
            f"{name}={count}" for name, count in sorted(self.side_effects.items())
        ) or "无"
        completed = "是" if self.turns_completed else f"否（{self.open_turns} 轮未收尾）"
        return (
            f"判定调用 {self.decision_count} 次（{verdict_parts}）；"
            f"会话完成：{completed}；实际副作用：{effect_parts}"
        )


def project_audit(log: EventLog, agent_id: str | None = None) -> AuditSummary:
    """从日志投影出权限审计摘要。

    Args:
        log: 事件日志（只读）。
        agent_id: 只统计某个智能体；``None`` 表示统计全部。

    Returns:
        四项摘要。空日志返回一个"零判定、会话完成、无副作用"的摘要——
        这本身就是一个有意义的结论（这一轮根本没触发权限判定）。
    """
    events = log.all_events() if agent_id is None else log.events_for(agent_id)

    verdicts: dict[str, int] = {}
    decision_count = 0
    side_effects: dict[str, int] = {}

    open_turns = 0
    turns_completed = True

    for event in events:
        if isinstance(event, PermissionDecisionEvent):
            decision_count += 1
            verdicts[event.verdict] = verdicts.get(event.verdict, 0) + 1
        elif isinstance(event, SideEffectEvent):
            side_effects[event.kind] = side_effects.get(event.kind, 0) + 1
        elif isinstance(event, TurnStartedEvent):
            open_turns += 1
        elif isinstance(event, TurnFinishedEvent):
            open_turns = max(0, open_turns - 1)

    if open_turns:
        turns_completed = False

    return AuditSummary(
        decision_count=decision_count,
        verdicts=verdicts,
        turns_completed=turns_completed,
        open_turns=open_turns,
        side_effects=side_effects,
    )
