"""M3-8 审计投影：记账四项一起报（ADR-0006）。

只报"拦了多少"会误导——拦得多可能是判定太严，也可能是模型在乱试。
所以四项必须一起看：判定次数、各结论、会话是否完成、是否有实际副作用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from meteor.context import InMemoryLog, project_audit
from meteor.types import (
    PermissionDecisionEvent,
    SideEffectEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)


def decision(verdict: str, seq: int = 0, **extra: Any) -> PermissionDecisionEvent:
    return PermissionDecisionEvent(
        agent_id="root", seq=seq, tool_call_id=f"c{seq}", tool_name="read_file",
        action="read", verdict=cast(Any, verdict), reason="r", **extra,
    )


def effect(kind: str, seq: int = 0) -> SideEffectEvent:
    return SideEffectEvent(
        agent_id="root", seq=seq, tool_call_id=f"c{seq}", tool_name="write_file",
        kind=cast(Any, kind), target="/tmp/x",
    )


class TestFourItems:
    def test_empty_log_is_a_meaningful_answer(self) -> None:
        """零判定、会话完成、无副作用——这本身就是结论（这轮没触发判定）。"""
        summary = project_audit(InMemoryLog())
        assert summary.decision_count == 0
        assert summary.verdicts == {}
        assert summary.turns_completed is True
        assert summary.has_side_effects is False

    def test_counts_each_verdict_separately(self) -> None:
        log = InMemoryLog()
        for v in ("allow", "allow", "deny", "ask", "error"):
            log.append(decision(v))
        summary = project_audit(log)
        assert summary.decision_count == 5
        assert summary.verdicts == {"allow": 2, "deny": 1, "ask": 1, "error": 1}
        assert summary.errors == 1

    def test_side_effects_are_counted_by_kind(self) -> None:
        log = InMemoryLog()
        log.append(effect("file_write"))
        log.append(effect("file_write"))
        log.append(effect("process_spawn"))
        summary = project_audit(log)
        assert summary.side_effects == {"file_write": 2, "process_spawn": 1}
        assert summary.has_side_effects is True

    def test_unfinished_turn_is_reported(self) -> None:
        """半轮通常是崩溃——审计必须能看出来。"""
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        summary = project_audit(log)
        assert summary.turns_completed is False
        assert summary.open_turns == 1

    def test_completed_turns_are_reported(self) -> None:
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        summary = project_audit(log)
        assert summary.turns_completed is True
        assert summary.open_turns == 0

    def test_agent_filter_only_counts_that_agent(self) -> None:
        log = InMemoryLog()
        log.append(PermissionDecisionEvent(
            agent_id="child", tool_call_id="c1", tool_name="bash",
            action="exec", verdict="allow", reason="r",
        ))
        log.append(PermissionDecisionEvent(
            agent_id="root", tool_call_id="c2", tool_name="bash",
            action="exec", verdict="deny", reason="r",
        ))
        assert project_audit(log, agent_id="root").verdicts == {"deny": 1}
        assert project_audit(log, agent_id="child").verdicts == {"allow": 1}
        assert project_audit(log).decision_count == 2


class TestMisleadingPartialReports:
    """只报一项会误导——这几条用例说明为什么必须四项一起报。"""

    def test_many_denials_without_completion_is_not_success(self) -> None:
        """拦了很多，但会话没完成——这不是"安全"，这是"坏了"。"""
        log = InMemoryLog()
        for _ in range(10):
            log.append(decision("error"))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        summary = project_audit(log)
        assert summary.decision_count == 10
        assert summary.turns_completed is False, "只看'拦了多少'会以为一切正常"

    def test_approved_but_no_side_effect_means_nothing_happened(self) -> None:
        """批准了但没有副作用事件 = 操作没真的执行。"""
        log = InMemoryLog()
        log.append(decision("ask", approver="terminal"))
        summary = project_audit(log)
        assert summary.verdicts.get("ask") == 1
        assert summary.has_side_effects is False

    def test_side_effect_without_decision_is_suspicious(self) -> None:
        """有副作用却没有判定记录——说明有什么绕过了管道。"""
        log = InMemoryLog()
        log.append(effect("file_write"))
        summary = project_audit(log)
        assert summary.decision_count == 0
        assert summary.has_side_effects is True


class TestDescribe:
    def test_describe_mentions_all_four(self) -> None:
        log = InMemoryLog()
        log.append(decision("allow"))
        log.append(effect("file_write"))
        text = project_audit(log).describe()
        assert "判定调用 1 次" in text
        assert "allow=1" in text
        assert "会话完成：是" in text
        assert "file_write=1" in text

    def test_describe_empty(self) -> None:
        text = project_audit(InMemoryLog()).describe()
        assert "判定调用 0 次" in text
        assert "无" in text


class TestLayerDiscipline:
    def test_audit_does_not_import_permission(self) -> None:
        """审计不该知道规则怎么写——改规则不该牵动审计（ADR-0018 决定五）。"""
        import ast
        source = Path("src/meteor/context/audit.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("meteor.permission"), (
                    f"context/audit.py 不应导入 {node.module}"
                )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("meteor.permission")
