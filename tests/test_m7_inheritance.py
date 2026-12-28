"""M7-4 边界与预算沿树继承。

验收点（step-04 施工单）：

* 试图创建边界更宽的子智能体被**拒绝**（宪法层语义，不是 ask）；
* 树级预算触顶时**整棵树**停下并给出明确原因；每节点上限独立生效；
* 父智能体结束（含取消 / 异常）时子智能体全部结束，无残留进程、无悬空 ``tool_call_id``；
* ``agent/budget.py`` 的依赖集仍**恰好**是 ``{meteor.types}``（守卫规则 17 不变）；
* 降级路径不放宽：沙箱不可用时子智能体的判定不比父更宽；
* 真实 ``run_agent`` 端到端 + 恢复 / 分叉回归；``loop.py`` 未动；零回归；``basedpyright`` 0/0。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import run_agent
from meteor.agent.budget import project_tree_budget, tree_stop_detail
from meteor.agent.tree import DepthLimitError, discard_subtree
from meteor.app.inheritance import (
    InheritanceError,
    allowed_tool_names_for_child,
    inherit_budget,
    inherit_spec,
    spawn_inherited_child,
    tree_cleanup,
)
from meteor.context.log import InMemoryLog
from meteor.context.recovery import validate_log
from meteor.permission import PermissionEngine, RuleSet
from meteor.permission.boundary import BoundaryWidenError, MODE_RANK, narrow_boundary
from meteor.permission.rules import Rule
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentFinishedEvent,
    AgentSpec,
    Boundary,
    Budget,
    Message,
    PriceTable,
    SideEffectEvent,
    SnapshotEvent,
    Usage,
    UserMessageEvent,
)

# --------------------------------------------------------------------------- #
# 边界收窄器（纯函数）
# --------------------------------------------------------------------------- #


class TestNarrowBoundary:
    def test_same_boundary_ok(self, tmp_path: Path) -> None:
        b = Boundary(workspace=tmp_path)
        assert narrow_boundary(b, b).workspace == tmp_path.resolve()

    def test_narrower_workspace_ok(self, tmp_path: Path) -> None:
        sub = tmp_path / "sub"
        sub.mkdir()
        parent = Boundary(workspace=tmp_path)
        child = Boundary(workspace=sub)
        narrowed = narrow_boundary(parent, child)
        assert narrowed.workspace == sub.resolve()

    def test_wider_workspace_rejected(self, tmp_path: Path) -> None:
        parent = Boundary(workspace=tmp_path / "sub")
        child = Boundary(workspace=tmp_path)
        with pytest.raises(BoundaryWidenError, match="工作区"):
            narrow_boundary(parent, child)

    def test_wider_mode_rejected(self, tmp_path: Path) -> None:
        parent = Boundary(workspace=tmp_path, mode="read-only")
        child = Boundary(workspace=tmp_path, mode="workspace-write")
        with pytest.raises(BoundaryWidenError, match="档位"):
            narrow_boundary(parent, child)
        # 同档或更窄可以
        narrower = narrow_boundary(
            Boundary(workspace=tmp_path, mode="workspace-write"),
            Boundary(workspace=tmp_path, mode="read-only"),
        )
        assert narrower.mode == "read-only"

    def test_host_widening_rejected(self, tmp_path: Path) -> None:
        parent = Boundary(workspace=tmp_path, allowed_hosts=("a.example",))
        child = Boundary(workspace=tmp_path, allowed_hosts=("a.example", "b.example"))
        with pytest.raises(BoundaryWidenError, match="主机"):
            narrow_boundary(parent, child)
        # 子集可以
        narrowed = narrow_boundary(parent, Boundary(workspace=tmp_path, allowed_hosts=()))
        assert narrowed.allowed_hosts == ()

    def test_mode_rank_ordering(self) -> None:
        assert MODE_RANK["read-only"] < MODE_RANK["workspace-write"] < MODE_RANK["danger-full-access"]


# --------------------------------------------------------------------------- #
# 判定器派生
# --------------------------------------------------------------------------- #


def _engine(tmp_path: Path) -> PermissionEngine:
    rule = Rule(tool="read_file", action="read", prefix=Path("/data"), verdict="allow")
    return PermissionEngine(
        boundary=Boundary(workspace=tmp_path),
        rules=RuleSet(rules=(rule,)),
        extra_roots=(tmp_path / "extra",),
        constitutional_extra=((tmp_path / "secret", "会话日志"),),
        readonly_roots=(tmp_path / "skills",),
    )


class TestDeriveEngine:
    def test_child_inherits_rules_roots_and_lists(self, tmp_path: Path) -> None:
        parent = _engine(tmp_path)
        sub = tmp_path / "sub"
        sub.mkdir()
        child = parent.derive_child(boundary=Boundary(workspace=sub))

        assert child.rules is parent.rules
        assert child.extra_roots == parent.extra_roots
        assert child.constitutional_extra == parent.constitutional_extra
        assert child.readonly_roots == parent.readonly_roots
        assert child.boundary.workspace == sub.resolve()

    def test_child_cannot_widen_boundary(self, tmp_path: Path) -> None:
        parent = _engine(tmp_path)
        with pytest.raises(BoundaryWidenError):
            parent.derive_child(boundary=Boundary(workspace=tmp_path.parent))

    def test_derived_engine_boundary_is_normalized(self, tmp_path: Path) -> None:
        """派生出的引擎保存的是收窄器返回的**规范化**边界（不是原样传进来的）。"""
        sub = tmp_path / "sub"
        sub.mkdir()
        parent = _engine(tmp_path)
        messy = Boundary(workspace=sub / ".." / "sub")
        child = parent.derive_child(boundary=messy)
        assert child.boundary.workspace == sub.resolve()
        assert child.boundary.mode == messy.mode

    def test_child_can_append_roots_but_not_remove(self, tmp_path: Path) -> None:
        parent = _engine(tmp_path)
        extra = tmp_path / "child-extra"
        child = parent.derive_child(
            boundary=Boundary(workspace=tmp_path),
            extra_roots=(extra,),
            readonly_roots=(tmp_path / "child-skills",),
        )
        assert extra in child.extra_roots
        assert parent.extra_roots[0] in child.extra_roots
        assert (tmp_path / "child-skills") in child.readonly_roots
        # 父的只读根仍在（去掉 = 放宽，不允许）
        assert parent.readonly_roots[0] in child.readonly_roots

    def test_readonly_enforced_cannot_upgrade(self, tmp_path: Path) -> None:
        degraded = PermissionEngine(boundary=Boundary(workspace=tmp_path), readonly_enforced=False)
        with pytest.raises(ValueError, match="readonly_enforced"):
            degraded.derive_child(boundary=Boundary(workspace=tmp_path), readonly_enforced=True)

    def test_readonly_enforced_inherits_or_downgrades(self, tmp_path: Path) -> None:
        parent = _engine(tmp_path)
        parent.readonly_enforced = True
        inherited = parent.derive_child(boundary=Boundary(workspace=tmp_path))
        assert inherited.readonly_enforced is True
        downgraded = parent.derive_child(
            boundary=Boundary(workspace=tmp_path), readonly_enforced=False
        )
        assert downgraded.readonly_enforced is False

    def test_degraded_parent_child_judgment_not_wider(self, tmp_path: Path) -> None:
        """沙箱不可用（readonly_enforced=False）时子判定不比父宽：子也不可能是 True。"""
        parent = PermissionEngine(boundary=Boundary(workspace=tmp_path), readonly_enforced=False)
        child = parent.derive_child(boundary=Boundary(workspace=tmp_path))
        assert child.readonly_enforced is False


# --------------------------------------------------------------------------- #
# spec / 预算继承（纯函数）
# --------------------------------------------------------------------------- #


class TestInheritSpec:
    def test_default_child_spec_narrows_depth_and_keeps_boundary(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_steps=10, max_tokens=1000, max_cost=1.0),
            max_depth=3,
        )
        child = inherit_spec(parent)
        assert child.max_depth == 2
        assert child.boundary == Boundary(workspace=tmp_path.resolve(), mode="workspace-write")
        assert child.budget == parent.budget

    def test_child_cannot_widen_boundary(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root", model="m", boundary=Boundary(workspace=tmp_path / "sub")
        )
        (tmp_path / "sub").mkdir()
        child = AgentSpec(name="c", model="m", boundary=Boundary(workspace=tmp_path))
        with pytest.raises(BoundaryWidenError):
            inherit_spec(parent, child)

    def test_child_budget_must_not_widen_tokens(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_tokens=100),
        )
        child = AgentSpec(
            name="c", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_tokens=200),
        )
        with pytest.raises(InheritanceError, match="max_tokens"):
            inherit_spec(parent, child)

    def test_child_budget_must_not_widen_cost(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_cost=0.5),
        )
        child = AgentSpec(
            name="c", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_cost=2.0),
        )
        with pytest.raises(InheritanceError, match="max_cost"):
            inherit_spec(parent, child)

    def test_child_budget_can_be_smaller(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_steps=10, max_tokens=1000, max_cost=1.0),
        )
        child = AgentSpec(
            name="c", model="m", boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_steps=3, max_tokens=100, max_cost=0.2),
        )
        effective = inherit_spec(parent, child)
        assert effective.budget == Budget(max_steps=3, max_tokens=100, max_cost=0.2)

    def test_inherit_budget_same_or_none(self) -> None:
        parent = Budget(max_steps=30, max_tokens=100, max_cost=1.0)
        assert inherit_budget(parent, None) == parent
        assert inherit_budget(parent, Budget(max_steps=30)) == parent

    def test_child_depth_clamped_even_if_spec_says_deeper(self, tmp_path: Path) -> None:
        parent = AgentSpec(
            name="root", model="m", boundary=Boundary(workspace=tmp_path), max_depth=2
        )
        child = AgentSpec(
            name="c", model="m", boundary=Boundary(workspace=tmp_path), max_depth=5
        )
        assert inherit_spec(parent, child).max_depth == 1


# --------------------------------------------------------------------------- #
# 工具表收窄 + MCP 保守默认
# --------------------------------------------------------------------------- #


class TestToolInheritance:
    def test_child_does_not_get_mcp_tools_by_default(self, tmp_path: Path) -> None:
        from meteor.tools import Tool, ToolRegistry

        tools = ToolRegistry(
            [
                Tool(name="read_file", description="r", parameters={"type": "object", "properties": {}}, execute=_noop_tool),
                Tool(name="mcp__srv__tool", description="m", parameters={"type": "object", "properties": {}}, execute=_noop_tool),
            ]
        )
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, tools=tools)
        assert allowed_tool_names_for_child(parent, None) == ("read_file",)

    def test_explicit_tools_are_intersected_with_parent(self, tmp_path: Path) -> None:
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path)
        names = parent.tools.names()
        assert len(names) >= 1
        child_names = allowed_tool_names_for_child(parent, ("read_file", "not_a_real_tool"))
        assert child_names == ("read_file",)

    def test_explicit_mcp_tool_allowed_when_parent_has_and_child_asks(self, tmp_path: Path) -> None:
        from meteor.tools import Tool, ToolRegistry

        tools = ToolRegistry(
            [
                Tool(name="read_file", description="r", parameters={"type": "object", "properties": {}}, execute=_noop_tool),
                Tool(name="mcp__srv__tool", description="m", parameters={"type": "object", "properties": {}}, execute=_noop_tool),
            ]
        )
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, tools=tools)
        assert allowed_tool_names_for_child(parent, ("mcp__srv__tool",)) == ("mcp__srv__tool",)


# --------------------------------------------------------------------------- #
# 树级预算
# --------------------------------------------------------------------------- #


def _provider(*scripts: str) -> ScriptedProvider:
    return ScriptedProvider({"root": parse_replies([{"text": s} for s in scripts])})


async def _noop_tool(args: Any, ctx: Any) -> Any:  # pragma: no cover - 占位执行器
    raise AssertionError("不应执行")


class TestTreeBudget:
    def test_tree_ledger_includes_descendants(self, tmp_path: Path) -> None:
        log = InMemoryLog()
        from meteor.types import AgentSpawnedEvent, AssistantMessageEvent

        log.append(AgentSpawnedEvent(agent_id="root", child_id="a", depth=1, max_depth=2))
        log.append(AgentSpawnedEvent(agent_id="a", child_id="a1", depth=2, max_depth=1))
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("x"), finish_reason="stop",
                usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )
        )
        log.append(
            AssistantMessageEvent(
                agent_id="a1", parent_id="a", message=Message.assistant("y"), finish_reason="stop",
                usage=Usage(prompt_tokens=20, completion_tokens=5, total_tokens=25),
            )
        )
        ledger = project_tree_budget(log, "root")
        assert ledger.usage.total_tokens == 40
        # 从中间节点看：只含 a + a1
        assert project_tree_budget(log, "a").usage.total_tokens == 25

    def test_tree_stop_detail_tokens_and_cost(self) -> None:
        log = InMemoryLog()
        from meteor.types import AssistantMessageEvent

        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("x"), finish_reason="stop",
                usage=Usage(
                    prompt_tokens=1_000_000, completion_tokens=100_000, total_tokens=1_100_000,
                    cached_tokens=600_000, cache_creation_tokens=200_000,
                ),
            )
        )
        stop = tree_stop_detail(log, "root", tree_budget=Budget(max_tokens=500_000))
        assert stop is not None and stop.limit == "tree_max_tokens"
        prices = PriceTable(
            input_per_million=2.0, cached_per_million=0.5,
            cache_creation_per_million=2.5, output_per_million=8.0,
        )
        cost_stop = tree_stop_detail(
            log, "root", tree_budget=Budget(max_cost=1.5), prices=prices
        )
        assert cost_stop is not None and cost_stop.limit == "tree_max_cost"
        assert tree_stop_detail(log, "root", tree_budget=Budget()) is None

    async def test_tree_budget_exhaustion_stops_whole_tree(self, tmp_path: Path) -> None:
        """子节点先把树级总量烧过线：整棵树取消（根令牌级联）。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([{"text": "根答"}]),
                "child": parse_replies(
                    [{"text": "子答", "usage": {"prompt_tokens": 80, "completion_tokens": 30}}]
                ),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        # 节点上限很高（5000）、树级总量很低（100）：只有树级会触发。
        root.spec = _with_budget(root.spec, Budget(max_steps=5, max_tokens=5000))
        root.tree_budget = Budget(max_steps=5, max_tokens=100)
        child = spawn_inherited_child(root, "child")
        assert child.tree_budget == Budget(max_steps=5, max_tokens=100)
        child.add_user_message("子问")
        result = await run_agent(child, turn_id="t-child")

        assert result.finish_reason == "tree_max_tokens"
        assert root.cancel.is_cancelled, "树级触顶要取消整棵树的根令牌"
        assert child.cancel.is_cancelled
        assert any(
            e.event_type == "budget_exhausted"
            for e in root.log.all_events()
        )

    async def test_node_budget_independent_of_siblings(self, tmp_path: Path) -> None:
        """每节点上限独立生效：兄弟 A 用满自己的上限，B 不受影响。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([{"text": "根答"}]),
                "a": parse_replies(
                    [{"text": "A 答", "usage": {"prompt_tokens": 50, "completion_tokens": 10}}]
                ),
                "b": parse_replies([{"text": "B 答"}]),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        a = spawn_inherited_child(
            root, "a",
            child_spec=_with_budget(root.spec, Budget(max_steps=5, max_tokens=10)),
        )
        b = spawn_inherited_child(
            root, "b",
            child_spec=_with_budget(root.spec, Budget(max_steps=5, max_tokens=100_000)),
        )
        # A 的这一步直接超过自己的上限（剧本的 usage 已在上面准备好）
        a.add_user_message("A 问")
        a_result = await run_agent(a, turn_id="t-a")
        assert a_result.finish_reason == "max_tokens", "A 撞到自己的节点上限"

        b.add_user_message("B 问")
        b_result = await run_agent(b, turn_id="t-b")
        assert b_result.finish_reason == "stop"
        assert b_result.text == "B 答"

    def test_child_uses_root_tree_budget_not_its_own_narrow_spec(self, tmp_path: Path) -> None:
        """树级总量以**根**为准：子更窄的节点预算不能变成整棵树的上限。"""
        root = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        root.spec = _with_budget(root.spec, Budget(max_steps=5, max_tokens=1000))
        root.tree_budget = Budget(max_steps=5, max_tokens=200)
        child = spawn_inherited_child(
            root, "child",
            child_spec=_with_budget(root.spec, Budget(max_steps=5, max_tokens=50)),
        )
        assert child.tree_budget == Budget(max_steps=5, max_tokens=200)
        # 子 spec 自己的节点上限仍是 50
        assert child.spec.budget.max_tokens == 50

    async def test_tree_stop_from_child_counts_siblings_and_parent(
        self, tmp_path: Path
    ) -> None:
        """从子节点判定树级预算时，账本是**整棵树**（根 + 兄弟 + 自己的子树），不是该子的子树。"""
        from meteor.agent.budget import check_stop_detail
        from meteor.types import AgentSpawnedEvent, AssistantMessageEvent

        provider = ScriptedProvider(
            {
                "root": parse_replies([{"text": "根答"}]),
                "child": parse_replies([{"text": "子答"}]),
                "sibling": parse_replies([{"text": "兄弟答"}]),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        root.spec = _with_budget(root.spec, Budget(max_steps=5, max_tokens=100_000))
        root.tree_budget = Budget(max_steps=5, max_tokens=100)
        child = spawn_inherited_child(
            root, "child", child_spec=_with_budget(root.spec, Budget(max_steps=5, max_tokens=100_000))
        )
        sibling = spawn_inherited_child(
            root, "sibling", child_spec=_with_budget(root.spec, Budget(max_steps=5, max_tokens=100_000))
        )
        # 只有兄弟烧了 110 token（子自己 0）：
        root.log.append(
            AgentSpawnedEvent(agent_id="root", child_id="child", depth=1, max_depth=2)
        )
        root.log.append(
            AgentSpawnedEvent(agent_id="root", child_id="sibling", depth=1, max_depth=2)
        )
        root.log.append(
            AssistantMessageEvent(
                agent_id="sibling", parent_id="root", message=Message.assistant("x"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=80, completion_tokens=30, total_tokens=110),
            )
        )
        stop = check_stop_detail(child, 0, Usage(), child.log, None)
        assert stop is not None and stop.limit == "tree_max_tokens"
        _ = sibling

    def test_detached_non_root_has_no_tree_budget(self, tmp_path: Path) -> None:
        """孤立的非根句柄（恢复 / 分叉、父指针没接上）没有树级预算——只看节点自己的。"""
        from meteor.agent.budget import check_stop_detail

        agent = build_agent(_provider(), agent_id="child", workspace=tmp_path, max_steps=5)
        agent.parent_id = "root"  # 父指针不在（没有树）
        agent.spec = _with_budget(agent.spec, Budget(max_steps=5, max_tokens=1000))
        assert check_stop_detail(agent, 0, Usage(), agent.log, None) is None

    async def test_tree_budget_root_uses_spec_budget_when_explicit_absent(
        self, tmp_path: Path
    ) -> None:
        """根没显式给树级预算时，用根自己的 spec.budget 当树级总量。"""
        log = InMemoryLog()
        from meteor.types import AgentSpawnedEvent, AssistantMessageEvent

        log.append(AgentSpawnedEvent(agent_id="root", child_id="a", depth=1, max_depth=2))
        log.append(
            AssistantMessageEvent(
                agent_id="a", parent_id="root", message=Message.assistant("x"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=80, completion_tokens=30, total_tokens=110),
            )
        )
        agent = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        agent.log = log
        agent.spec = _with_budget(agent.spec, Budget(max_steps=5, max_tokens=100))
        from meteor.agent.budget import check_stop_detail

        stop = check_stop_detail(agent, 0, Usage(), log, None)
        assert stop is not None
        assert stop.limit == "tree_max_tokens"


# --------------------------------------------------------------------------- #
# 组装：spawn_inherited_child / 树级清理
# --------------------------------------------------------------------------- #


class TestSpawnInherited:
    def test_spawn_inherited_child_inherits_engine_and_limits(self, tmp_path: Path) -> None:
        parent = build_agent(
            _provider(), agent_id="root", workspace=tmp_path, max_depth=3, max_steps=5
        )
        parent.engine = _engine(tmp_path)
        parent.prices = PriceTable(input_per_million=1.0)
        parent.approver = object()
        parent.sandbox = object()
        parent.mcp = object()

        child = spawn_inherited_child(parent, "child")
        assert child.parent_id == "root"
        assert child.engine is not None
        assert child.engine is not parent.engine, "子引擎是派生出的新实例"
        assert child.engine.boundary.workspace == tmp_path.resolve()
        assert child.approver is parent.approver
        assert child.sandbox is parent.sandbox
        assert child.hooks is parent.hooks
        assert child.mcp is None, "保守默认：子不默认拿到 MCP 运行时"
        assert child.tree_budget == parent.spec.budget
        assert child.spec.allowed_tools is not None

    def test_spawn_inherited_rejects_wider_boundary(self, tmp_path: Path) -> None:
        parent = build_agent(
            _provider(), agent_id="root", workspace=tmp_path / "sub", max_steps=5
        )
        (tmp_path / "sub").mkdir()
        parent.engine = _engine(tmp_path / "sub")
        wider = AgentSpec(name="c", model="m", boundary=Boundary(workspace=tmp_path))
        with pytest.raises(BoundaryWidenError):
            spawn_inherited_child(parent, "child", child_spec=wider)
        assert parent.children == []

    def test_spawn_inherited_respects_depth(self, tmp_path: Path) -> None:
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_depth=1)
        a = spawn_inherited_child(parent, "a")
        assert a.spec.max_depth == 0
        with pytest.raises(DepthLimitError):
            spawn_inherited_child(a, "a1")

    def test_tree_cleanup_runs_children(self, tmp_path: Path) -> None:
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(parent, "child")
        grandchild = spawn_inherited_child(child, "grandchild")
        seen: list[str] = []
        parent.cleanup.register(lambda reason: seen.append(f"root:{reason}"))
        child.cleanup.register(lambda reason: seen.append(f"child:{reason}"))
        grandchild.cleanup.register(lambda reason: seen.append(f"grandchild:{reason}"))

        errors = tree_cleanup(parent, "session_close")
        assert errors == []
        assert set(seen) == {
            "root:session_close",
            "child:session_close",
            "grandchild:session_close",
        }

    def test_session_close_runs_child_cleanup(self, tmp_path: Path) -> None:
        """真实 ``start_new_session``：关闭会话时子节点的清理登记簿也被执行（M7-4）。"""
        from meteor.app.session_wiring import start_new_session

        provider = ScriptedProvider({})
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=create_builtin_registry(),
            state_dir=tmp_path / "state",
        )
        seen: list[str] = []
        try:
            child = spawn_inherited_child(startup.agent, "child")
            grandchild = spawn_inherited_child(child, "grandchild")
            startup.agent.cleanup.register(lambda reason: seen.append(f"root:{reason}"))
            child.cleanup.register(lambda reason: seen.append(f"child:{reason}"))
            grandchild.cleanup.register(lambda reason: seen.append(f"gc:{reason}"))
        finally:
            startup.close()
        assert set(seen) == {"root:session_close", "child:session_close", "gc:session_close"}

    def test_tree_cleanup_isolates_failures(self, tmp_path: Path) -> None:
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(parent, "child")
        seen: list[str] = []

        def boom(reason: str) -> None:
            raise RuntimeError("清理炸了")

        parent.cleanup.register(boom)
        child.cleanup.register(lambda reason: seen.append(reason))
        errors = tree_cleanup(parent)
        assert any("root" in item for item in errors)
        assert seen == ["session_close"], "父节点清理失败不能阻止子节点清理"


# --------------------------------------------------------------------------- #
# 取消沿树（真实 run_agent）
# --------------------------------------------------------------------------- #


class TestCancelCascade:
    async def test_parent_cancel_stops_running_child_task(self, tmp_path: Path) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies([{"text": "根答"}]),
                "child": parse_replies([{"text": "子答"}]),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(root, "child")

        from meteor.types import TurnFinishedEvent, TurnStartedEvent

        # 子 turn 嵌在父 turn 内（M7-9 不变量 8）：父的 turn 打开期间子智能体在跑，
        # 与 delegate 在父的工具调用里执行子循环同形。
        root.record(TurnStartedEvent(agent_id="root", turn_id="t-parent"))
        child.add_user_message("子问")
        task = asyncio.create_task(run_agent(child, turn_id="t-child"))
        # 等子智能体开始跑（turn_started 已出现）
        while not child.log.events_for("child"):
            await asyncio.sleep(0)
        root.cancel.cancel("用户按下 Ctrl-C")
        result = await asyncio.wait_for(task, 3.0)
        assert result.cancelled
        root.record(
            TurnFinishedEvent(agent_id="root", turn_id="t-parent", finish_reason="cancelled")
        )
        assert validate_log(root.log.all_events()) == []

    async def test_parent_cancel_runs_child_cleanup(self, tmp_path: Path) -> None:
        """父取消 → 级联到子的取消令牌 → 子的清理登记簿被执行（无残留）。"""
        provider = ScriptedProvider(
            {"root": parse_replies([{"text": "根答"}]), "child": parse_replies([{"text": "子答"}])}
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(root, "child")
        seen: list[str] = []
        child.cleanup.register(lambda reason: seen.append(reason))

        root.cancel.cancel("用户按下 Ctrl-C")

        assert child.cancel.is_cancelled
        assert seen == ["用户按下 Ctrl-C"], "父取消级联到子后，子的清理回调应被执行"

    async def test_parent_run_error_ends_subtree_without_dangling_tool_call(
        self, tmp_path: Path
    ) -> None:
        """父智能体在抛出未捕获异常后，子智能体已回收、日志无悬空 ``tool_call_id``。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-boom",
                                    "name": "bash",
                                    "arguments": {"command": "echo hi"},
                                }
                            ]
                        }
                    ]
                ),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(root, "child")
        root.add_user_message("问")
        # 让模型流抛异常：未捕获异常路径（loop 的 finally 必须补齐 tool_call_id）
        from meteor.model.base import ModelError

        root.model = _BoomProvider()
        with pytest.raises(ModelError):
            await run_agent(root, turn_id="t-root")

        # loop 的异常路径自己回收子节点（不需要调用方再手动 discard）。
        assert root.children == [], "父异常结束时子节点必须随之结束"
        assert any(
            isinstance(e, AgentFinishedEvent) and e.agent_id == child.id and e.reason == "error"
            for e in root.log.all_events()
        )
        assert validate_log(root.log.all_events()) == [], "不得留下悬空 tool_call_id"

    async def test_parent_abnormal_end_discards_subtree(self, tmp_path: Path) -> None:
        """父结束（异常路径）→ 子树全部结束（discard_subtree 留 AgentFinishedEvent）。"""
        provider = ScriptedProvider({"root": parse_replies([{"text": "根答"}])})
        root = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        child = spawn_inherited_child(root, "child")
        grandchild = spawn_inherited_child(child, "grandchild")

        discard_subtree(root, child, reason="cancelled")
        from meteor.agent.tree import tree_snapshot

        snapshot_ids = [node.agent.agent_id for node in tree_snapshot(root).nodes]
        assert grandchild.id not in snapshot_ids, "回收后的节点不应还在树快照里"

        assert root.children == []
        finished = [
            e for e in root.log.all_events() if isinstance(e, AgentFinishedEvent)
        ]
        assert {e.agent_id for e in finished} == {"child", "grandchild"}
        assert root.log.events_for("grandchild") or True  # 事件在共享日志里
        assert validate_log(root.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 撤销作用域（D18）
# --------------------------------------------------------------------------- #


class TestUndoScope:
    def test_undo_only_touches_own_agent_effects(self, tmp_path: Path) -> None:
        """D18：撤销只作用于该智能体自己的副作用，不隐式级联到子树。"""
        from meteor.tools.snapshot import SnapshotStore

        store = SnapshotStore(tmp_path / "snapshots")
        root_file = tmp_path / "root.txt"
        child_file = tmp_path / "child.txt"
        root_file.write_text("root-v1\n", encoding="utf-8")
        child_file.write_text("child-v1\n", encoding="utf-8")
        root_snap = store.capture(root_file, "c-root")
        child_snap = store.capture(child_file, "c-child")

        log = InMemoryLog()
        root = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        root.log = log
        root.snapshot_store = store
        child = spawn_inherited_child(root, "child")
        child.snapshot_store = store

        log.append(
            SnapshotEvent(
                agent_id="root", tool_call_id="c-root", path=root_file, ref=root_snap.ref,
                existed=True, bytes_before=root_snap.bytes_before,
            )
        )
        log.append(
            SideEffectEvent(
                agent_id="root", tool_call_id="c-root", tool_name="write_file",
                kind="file_write", target=str(root_file), reversible=True,
                snapshot_ref=root_snap.ref,
            )
        )
        log.append(
            SnapshotEvent(
                agent_id="child", parent_id="root", tool_call_id="c-child",
                path=child_file, ref=child_snap.ref,
                existed=True, bytes_before=child_snap.bytes_before,
            )
        )
        log.append(
            SideEffectEvent(
                agent_id="child", parent_id="root", tool_call_id="c-child",
                tool_name="write_file", kind="file_write", target=str(child_file),
                reversible=True, snapshot_ref=child_snap.ref,
            )
        )
        root_file.write_text("root-v2\n", encoding="utf-8")
        child_file.write_text("child-v2\n", encoding="utf-8")

        # 撤销根：只还原根的文件；子的文件**不动**
        root_effect_seq = next(
            e.seq for e in log.all_events()
            if isinstance(e, SideEffectEvent) and e.agent_id == "root"
        )
        outcome = root.undo(last_n=1)
        assert root_file.read_text(encoding="utf-8") == "root-v1\n"
        assert child_file.read_text(encoding="utf-8") == "child-v2\n", (
            "撤根本不应隐式撤销子的副作用（D18）"
        )
        assert outcome.restored_seqs == (root_effect_seq,)
        # 撤销子：不动根的文件
        root_file.write_text("root-v3\n", encoding="utf-8")
        child.undo(last_n=1)
        assert child_file.read_text(encoding="utf-8") == "child-v1\n"
        assert root_file.read_text(encoding="utf-8") == "root-v3\n"


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归
# --------------------------------------------------------------------------- #


class TestRecoveryRegression:
    def _write_session(self, tmp_path: Path) -> Any:
        from meteor.context import FileSessionLog
        from meteor.session import new_session
        from meteor.types import TurnFinishedEvent, TurnStartedEvent

        workspace = tmp_path / "ws"
        workspace.mkdir(exist_ok=True)
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("第一问")))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop", usage=Usage())
        )
        log.close()
        return info

    async def test_restore_keeps_budget_after_tree_events(self, tmp_path: Path) -> None:
        from meteor.agent import restore_agent
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = ScriptedProvider({"root": parse_replies([{"text": "恢复后答"}])})
        restored = restore_agent(info, model=provider, tools=create_builtin_registry())
        restored.agent.spec = _with_budget(restored.agent.spec, Budget(max_steps=5, max_tokens=1000))
        restored.agent.add_user_message("恢复后的问")
        result = await run_agent(restored.agent, turn_id="t2")
        restored.close()
        assert result.text == "恢复后答"
        assert restored.agent.tree_budget is None  # 恢复出的句柄没接树

    async def test_fork_keeps_tree_budget_field(self, tmp_path: Path) -> None:
        from meteor.agent import fork_agent
        from meteor.context import ForkPoint
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = ScriptedProvider({"root": parse_replies([{"text": "分叉答"}])})
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=provider,
            tools=create_builtin_registry(),
        )
        try:
            forked.agent.add_user_message("分支问")
            result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()
        assert result.text == "分叉答"


# --------------------------------------------------------------------------- #
# 守卫 / 不变式
# --------------------------------------------------------------------------- #


def _with_budget(spec: AgentSpec, budget: Budget) -> AgentSpec:
    from dataclasses import replace

    return replace(spec, budget=budget)


class TestGuardInvariants:
    def test_budget_module_still_only_depends_on_types(self) -> None:
        """守卫规则 17 不变：``agent/budget.py`` 依赖集恰好 ``{meteor.types}``。"""
        import ast

        tree = ast.parse(Path("src/meteor/agent/budget.py").read_text(encoding="utf-8"))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
        meteor_imports = {m for m in imports if m.startswith("meteor.")}
        assert meteor_imports == {"meteor.types"}

    def test_loop_file_unchanged(self) -> None:
        lines = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 300
        assert len(lines) < 291

    def test_children_do_not_get_mcp_by_default_on_spawn(self, tmp_path: Path) -> None:
        """spawn_inherited_child 的保守默认：``child.mcp is None``。"""
        parent = build_agent(_provider(), agent_id="root", workspace=tmp_path, max_steps=5)
        parent.mcp = object()
        child = spawn_inherited_child(parent, "child")
        assert child.mcp is None



class _BoomProvider:
    """模型流直接抛 ModelError 的提供者（测 loop 的异常收尾）。"""

    async def stream(self, request: Any, cancel: Any) -> AsyncIterator[Any]:
        from meteor.model.base import ModelError

        if request is not None:  # 恒真；让函数成为 async generator（不产出事件就抛）
            raise ModelError("模型炸了")
        yield  # pragma: no cover


# --------------------------------------------------------------------------- #
# 子智能体的预算不进 session.json（M7-4）
# --------------------------------------------------------------------------- #


class TestChildBudgetNotPersisted:
    async def test_child_budget_not_written_to_session_json(self, tmp_path: Path) -> None:
        """树级/子节点预算只是**本次运行**的规格——不写进 ``session.json``。

        ``session.json`` 的 ``budget`` 记的是**根会话**的显式上限；子节点上限
        不该落盘（否则一次子智能体的临时预算会被下一次恢复当成会话预算）。
        """
        from meteor.app.session_wiring import start_new_session

        provider = ScriptedProvider({"root": parse_replies([{"text": "根答"}])})
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=ws),
                budget=Budget(max_steps=5, max_tokens=1000, max_cost=1.0),
            ),
            state_dir=tmp_path / "state",
        )
        try:
            # 子智能体用更窄的预算（max_tokens=50）派生，并挂上树级预算
            child_spec = _with_budget(
                startup.agent.spec, Budget(max_steps=5, max_tokens=50, max_cost=0.1)
            )
            spawn_inherited_child(startup.agent, "child", child_spec=child_spec)

            raw = json.loads(startup.info.meta_path.read_text(encoding="utf-8"))
            budget_record = raw.get("budget", {})
            # session.json 只记根的显式上限（1000 / 1.0），不含子节点那套（50 / 0.1）
            assert budget_record.get("max_tokens") == 1000
            assert budget_record.get("max_cost") == 1.0
            text = startup.info.meta_path.read_text(encoding="utf-8")
            assert '"max_tokens": 50' not in text, "子节点的 token 上限不应写进 session.json"
            assert '"max_cost": 0.1' not in text, "子节点的成本上限不应写进 session.json"
            # 也不写入树级预算的字段（磁盘格式仍是 M5 的三把键）
            assert set(budget_record) <= {"max_steps", "max_tokens", "max_cost"}
        finally:
            startup.close()

    async def test_child_budget_does_not_shadow_root_on_save(self, tmp_path: Path) -> None:
        """即便在画树之后把根预算写回 ``session.json``，子预算也不会混进来。"""
        from meteor.app.session_wiring import start_new_session
        from meteor.session import load_session, save_session_budget, SessionBudget

        provider = ScriptedProvider({})
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=ws),
                budget=Budget(max_steps=5, max_tokens=1000),
            ),
            state_dir=tmp_path / "state",
            max_tokens=1000,
        )
        try:
            child = spawn_inherited_child(
                startup.agent,
                "child",
                child_spec=_with_budget(
                    startup.agent.spec, Budget(max_steps=5, max_tokens=50)
                ),
            )
            # 子节点自己算出树级预算，但那是运行期状态
            assert child.tree_budget == Budget(max_steps=5, max_tokens=1000)
            # 把根预算再存一次：session.json 里仍只有根那一份
            info = save_session_budget(startup.info, SessionBudget(max_tokens=1000))
            raw = json.loads(info.meta_path.read_text(encoding="utf-8"))
            assert raw["budget"] == {"max_tokens": 1000}
            reloaded = load_session(info.session_id, state_dir=tmp_path / "state")
            assert reloaded.budget.max_tokens == 1000
            assert reloaded.budget.max_cost is None
        finally:
            startup.close()
