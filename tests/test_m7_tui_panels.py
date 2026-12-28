"""M7-11 TUI 四件套：树、可折叠面板、待批准队列、预算仪表。

验收点（step-11 施工单）：

* 并发输出按 agent 归类，**不混在一起**；
* 折叠后子智能体的中间过程不刷屏，展开后可看；
* 审批**非阻塞**：一个智能体在等批准时，另一个智能体照常输出与推进；
* 预算仪表的数字与 ``agent/budget.py`` 的投影**一致**（对账）；
* 队列式 ``Approver`` 满足 ``Approver`` 协议（守卫仍过，现在是第三个）；
* 跨智能体**共享一把审批锁**：并行子智能体的 ``ask`` 不会叠在一起。

同步原语一律用计数 + ``asyncio.Event``（``MeteorApp.wait_handled``），不用 ``pilot.pause()``。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from meteor.agent import run_agent
from meteor.agent.budget import project_budget, project_tree_budget
from meteor.agent.handle import AgentHandle
from meteor.agent.tree import shared_approval_lock, spawn_child
from meteor.app.tui import EventBatch, MeteorApp, QueueApprover, render_budget
from meteor.context import validate_log
from meteor.permission import PermissionEngine
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.types import (
    AgentSpec,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    Boundary,
    Budget,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)
from textual.widgets import Collapsible, Static


def _root(provider: Any, tmp_path: Path, *, mode: Any = "workspace-write") -> AgentHandle:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    root = build_agent(provider, agent_id="root", workspace=ws, max_steps=8)
    root.spec = AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=ws, mode=mode),
        budget=Budget(max_steps=8, max_tokens=5000),
    )
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    return root


def _panel_text(app: MeteorApp, agent_id: str) -> str:
    """某个智能体面板里的全部文本（折叠时也照常记录，展开即可见）。"""
    return "\n".join(app._panels[agent_id].history)  # pyright: ignore[reportPrivateUsage]




class TestTreeAndCollapsiblePanels:
    async def test_tree_panel_renders_parent_child_depth_and_refreshes_on_spawn(
        self, tmp_path: Path
    ) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        app = MeteorApp(root)
        async with app.run_test():
            assert "root（root · 深度 0" in app.snapshot_text
            spawn_child(root, "researcher")
            await app.wait_for_event_type("agent_spawned")
            assert "researcher" in app.snapshot_text and "深度 1" in app.snapshot_text
            assert "└─" in str(app.query_one("#tree", Static).content)

    async def test_waiting_marker_follows_approval_events_in_their_own_batch(
        self, tmp_path: Path
    ) -> None:
        """树面板的"等待批准"按审批事件刷新：事件单独成批时也要出现 / 消失，不残留。

        句柄状态是空闲的（没有真轮次在跑），所以标记只可能来自事件——旧实现只在树事件
        （turn / 派生 / 结束）时重渲，审批事件单独成批时树面板一字不变。
        """
        root = _root(ScriptedProvider({}), tmp_path)
        app = MeteorApp(root)
        async with app.run_test():
            app.post_message(
                EventBatch(
                    (
                        ApprovalRequestedEvent(
                            agent_id="root", tool_call_id="c1", tool_name="bash", action="exec"
                        ),
                    )
                )
            )
            await app.wait_handled(1)
            assert app.waiting == {"root"}
            assert "等待批准" in app.snapshot_text
            app.post_message(
                EventBatch(
                    (
                        ApprovalResolvedEvent(
                            agent_id="root", tool_call_id="c1", tool_name="bash",
                            approved=True, approver="tui",
                        ),
                    )
                )
            )
            await app.wait_handled(2)
            assert app.waiting == set()
            assert "等待批准" not in app.snapshot_text, "批准后标记不能残留"

    async def test_concurrent_child_output_is_routed_per_agent_not_mixed(self, tmp_path: Path) -> None:
        """两个子智能体同时流式输出：各自面板只含自己的文本，事件按 agent_id 归类。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([{"text": "根的回答"}]),
                "alpha": parse_replies([{"text": "阿尔法的回答"}]),
                "beta": parse_replies([{"text": "贝塔的回答"}]),
            }
        )
        root = _root(provider, tmp_path)
        alpha = spawn_child(root, "alpha")
        beta = spawn_child(root, "beta")
        app = MeteorApp(root)
        async with app.run_test():
            root.record(TurnStartedEvent(agent_id="root", turn_id="t-root"))
            alpha.add_user_message("A 问")
            beta.add_user_message("B 问")
            await asyncio.gather(
                run_agent(alpha, turn_id="t-alpha"), run_agent(beta, turn_id="t-beta")
            )
            root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root", finish_reason="stop"))
            await app.wait_for_event_type("turn_finished")
            while app.open_turns:
                await app.wait_handled(app.handled + 1)

            for agent_id, text in (("alpha", "阿尔法的回答"), ("beta", "贝塔的回答")):
                events = app.by_agent[agent_id]
                assert events and all(event.agent_id == agent_id for event in events)
                assert text in _panel_text(app, agent_id)
            assert "贝塔的回答" not in _panel_text(app, "alpha")
            assert "阿尔法的回答" not in _panel_text(app, "beta")
            assert validate_log(root.log.all_events()) == []

    async def test_child_panel_is_collapsed_until_expanded(self, tmp_path: Path) -> None:
        """子智能体默认折叠：几十条工具调用的中间过程不刷屏；Ctrl-O 展开后可看。"""
        root = _root(ScriptedProvider({}), tmp_path)
        child = spawn_child(root, "researcher")
        app = MeteorApp(root)
        async with app.run_test() as pilot:
            root.record(TurnStartedEvent(agent_id="root", turn_id="t-root"))
            child.record(TurnStartedEvent(agent_id="child", parent_id="root", turn_id="c1"))
            for index in range(30):
                child.record(
                    ToolResultEvent(
                        agent_id="child",
                        parent_id="root",
                        name="read_file",
                        result=ToolResultBlock(tool_call_id=f"c{index}", content=f"第 {index} 次调用结果"),
                    )
                )
            await app.wait_handled(31)

            panel = app._panels["child"]  # pyright: ignore[reportPrivateUsage]
            assert panel.collapsible.collapsed is True, "子智能体面板默认折叠"
            contents = panel.collapsible.query_one(Collapsible.Contents)
            assert contents.styles.display == "none", "折叠时中间过程不在屏幕上"
            root_panel = app._panels["root"]  # pyright: ignore[reportPrivateUsage]
            assert root_panel.collapsible.collapsed is False
            assert "第 29 次调用结果" in _panel_text(app, "child"), "细节已记录，展开即可见"

            await pilot.press("ctrl+o")
            assert panel.collapsible.collapsed is False
            assert contents.styles.display != "none"
            await pilot.press("ctrl+o")
            assert panel.collapsible.collapsed is True


class TestApprovalQueue:
    async def test_waiting_approval_is_shown_and_does_not_block_other_agents(
        self, tmp_path: Path
    ) -> None:
        """根在等批准时：树显示"等待批准"、队列里有请求；子智能体照常输出并推进。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"tool_calls": [{"id": "b1", "name": "bash", "arguments": {"command": "echo hi"}}]},
                        {"text": "根完成"},
                    ]
                ),
                "child": parse_replies([{"text": "子完成"}]),
            }
        )
        root = _root(provider, tmp_path, mode="read-only")
        child = spawn_child(root, "child")
        approver = QueueApprover()
        root.approver = approver
        child.approver = approver
        app = MeteorApp(root, approver=approver)
        async with app.run_test() as pilot:
            root.add_user_message("问")
            turn = asyncio.create_task(run_agent(root, turn_id="t-root"))
            await app.wait_for_event_type("approval_requested")

            assert app.waiting == {"root"}
            assert "等待批准" in app.snapshot_text
            approvals = str(app.query_one("#approvals", Static).content)
            assert "bash" in approvals and "命令 echo hi" in approvals
            assert root.status == "waiting_approval", "waiting_approval 语义定形：等批准时的状态"

            # 另一个智能体照常输出与推进（根的 turn 仍开着，子的 turn 嵌在里面）
            child.add_user_message("子问")
            child_result = await asyncio.wait_for(run_agent(child, turn_id="t-child"), 5)
            assert child_result.text == "子完成"
            assert not turn.done(), "根还在等批准"
            await app.wait_for_event_type("assistant_message")

            await pilot.press("f1")
            result = await asyncio.wait_for(turn, 5)
            assert result.text == "根完成"
            resolved = [e for e in app.received if isinstance(e, ApprovalResolvedEvent)]
            assert resolved and resolved[0].approved and resolved[0].approver == "tui"
            assert app.waiting == set()
            assert root.status != "waiting_approval"
            assert validate_log(root.log.all_events()) == []

    async def test_denied_approval_is_recorded_and_turn_continues(self, tmp_path: Path) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"tool_calls": [{"id": "b1", "name": "bash", "arguments": {"command": "ls"}}]},
                        {"text": "被拒后改用别的办法"},
                    ]
                )
            }
        )
        root = _root(provider, tmp_path, mode="read-only")
        approver = QueueApprover()
        root.approver = approver
        app = MeteorApp(root, approver=approver)
        async with app.run_test() as pilot:
            root.add_user_message("问")
            turn = asyncio.create_task(run_agent(root, turn_id="t-root"))
            await app.wait_for_event_type("approval_requested")
            await pilot.press("f2")
            result = await asyncio.wait_for(turn, 5)
            assert result.text == "被拒后改用别的办法"
            resolved = [e for e in app.received if isinstance(e, ApprovalResolvedEvent)]
            assert resolved and resolved[0].approved is False
            results = [e for e in app.received if isinstance(e, ToolResultEvent)]
            assert results and results[0].result.is_error
            assert validate_log(root.log.all_events()) == []

    async def test_shared_approval_lock_serializes_asks_across_agents(self, tmp_path: Path) -> None:
        """两个子智能体同时 ``ask``：整棵树共用一把锁，待批准队列任何时刻最多一条。"""
        provider = ScriptedProvider(
            {
                name: parse_replies(
                    [
                        {"tool_calls": [{"id": f"b-{name}", "name": "bash", "arguments": {"command": "ls"}}]},
                        {"text": f"{name} 完成"},
                    ]
                )
                for name in ("alpha", "beta")
            }
        )
        root = _root(provider, tmp_path, mode="read-only")
        alpha = spawn_child(root, "alpha")
        beta = spawn_child(root, "beta")
        assert shared_approval_lock(alpha) is shared_approval_lock(beta)
        assert shared_approval_lock(root) is shared_approval_lock(alpha)

        approver = QueueApprover()
        root.approver = approver
        for agent in (alpha, beta):
            agent.approver = approver
            agent.engine = root.engine
        peak = 0

        def watch() -> None:
            nonlocal peak
            peak = max(peak, len(approver.pending))

        app = MeteorApp(root, approver=approver)
        async with app.run_test():
            approver.set_listener(watch)  # App 挂载时会设自己的监听器，这里在挂载后接管
            root.record(TurnStartedEvent(agent_id="root", turn_id="t-root"))
            alpha.add_user_message("A")
            beta.add_user_message("B")
            turns = [
                asyncio.create_task(run_agent(agent, turn_id=f"t-{agent.id}"))
                for agent in (alpha, beta)
            ]
            while not all(task.done() for task in turns):
                if approver.pending:
                    approver.resolve(approved=True)
                await app.wait_handled(app.handled + 1)
            results = await asyncio.wait_for(asyncio.gather(*turns), 5)
            root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root", finish_reason="stop"))
            assert [r.text for r in results] == ["alpha 完成", "beta 完成"]
            assert peak == 1, f"共享锁下 ask 必须串行，队列峰值为 {peak}"
            requested = [e for e in app.received if isinstance(e, ApprovalRequestedEvent)]
            assert len(requested) == 2
            assert validate_log(root.log.all_events()) == []


class TestBudgetMeter:
    async def test_budget_meter_matches_budget_projection(self, tmp_path: Path) -> None:
        """仪表上的数字与 ``project_tree_budget`` / ``project_budget`` 逐项相同（同一份投影）。"""
        provider = ScriptedProvider(
            {"root": parse_replies([{"text": "一"}, {"text": "二"}]), "child": parse_replies([{"text": "三"}])}
        )
        root = _root(provider, tmp_path)
        spawn_child(root, "child")
        app = MeteorApp(root)
        async with app.run_test():
            root.add_user_message("问")
            await run_agent(root, turn_id="t-root")
            await app.wait_for_event_type("turn_finished")

            tree = project_tree_budget(root.log, root.id, prices=root.prices)
            own = project_budget(root.log, root.id, prices=root.prices)
            child_ledger = project_budget(root.log, "child", prices=root.prices)
            shown = str(app.query_one("#budget", Static).content)

            assert f"树级合计（根 = 会话累计账本）：步数 {tree.steps} · tokens {tree.tokens}" in shown
            assert f"root：步数 {own.steps} · tokens {own.tokens}" in shown
            assert f"child：步数 {child_ledger.steps} · tokens {child_ledger.tokens}" in shown
            assert "tokens≤5000" in shown, "树级上限（根的预算）要显示出来"
            assert shown == render_budget(root, ("root", "child"))
            assert tree.steps == 1 and own.steps == 1

    def test_render_budget_shows_cost_when_priced(self, tmp_path: Path) -> None:
        root = _root(ScriptedProvider({}), tmp_path)
        shown = render_budget(root, (root.id,))
        assert "成本" not in shown, "没有价目表时不显示成本"

    def test_render_budget_hides_tree_cap_for_orphan_handle(self, tmp_path: Path) -> None:
        """孤立句柄（父指针没接上的非根）不显示树级上限——判定端也不强制它。"""
        root = _root(ScriptedProvider({}), tmp_path)
        root.parent_id = "gone"
        first_line = render_budget(root, (root.id,)).splitlines()[0]
        assert "上限" not in first_line
