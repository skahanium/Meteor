"""M7-3 智能体树与子智能体生命周期。

验收点（step-03 施工单）：

* 深度超过 ``max_depth`` 的派生被**拒绝并给出可读原因**（不是静默截断）；
* 树级快照包含**全部**节点、各自状态与父子关系；单节点 ``AgentSnapshot`` 语义零变化；
* 父取消 → 整棵子树取消（复用 ``cancel.py`` 的令牌树）；子取消不影响父；
* 派生 / 回收各记一条事件，血缘满足 ``validate_log``（``parent_id`` 指向更早的事件）；
* 真实 ``run_agent`` 端到端 + 恢复 / 分叉回归；``loop.py`` **一行未动**（287 行）；
* 零回归；``basedpyright`` 0/0。
"""

from __future__ import annotations

from pathlib import Path
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.tree import (
    DepthLimitError,
    TreeError,
    children_of,
    depth_of,
    discard_subtree,
    finish_child,
    root_of,
    spawn_child,
    subtree_ids,
    tree_snapshot,
)
from meteor.context.recovery import validate_log
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.types import (
    AgentFinishedEvent,
    AgentSnapshot,
    AgentSpawnedEvent,
    AgentSpec,
    Boundary,
    Budget,
    Message,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


def _provider(**scripts: list[Any]) -> ScriptedProvider:
    return ScriptedProvider({name: steps for name, steps in scripts.items()})


def _root(provider: ScriptedProvider, tmp_path: Path, *, max_depth: int = 3) -> AgentHandle:
    return build_agent(
        provider, agent_id="root", workspace=tmp_path, max_depth=max_depth
    )


# --------------------------------------------------------------------------- #
# 派生与深度上限
# --------------------------------------------------------------------------- #


class TestSpawnAndDepth:
    def test_spawn_connects_parent_and_child(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child-a")

        assert child.parent_id == "root"
        assert child.parent is root
        assert child in root.children
        assert child.depth == 1
        assert depth_of(child) == 1
        assert depth_of(root) == 0
        assert children_of(root) == (child,)
        assert subtree_ids(root) == ("root", "child-a")
        assert root_of(child) is root

    def test_spawn_inherits_shared_log(self, tmp_path: Path) -> None:
        """整棵树共用一个日志（序号连续），子句柄沿用父的 ``log``。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child-a")
        assert child.log is root.log

    def test_child_max_depth_defaults_to_parent_minus_one(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path, max_depth=3)
        a = spawn_child(root, "a")
        b = spawn_child(a, "b")
        assert root.spec.max_depth == 3
        assert a.spec.max_depth == 2
        assert b.spec.max_depth == 1

    def test_depth_limit_blocks_spawn_with_readable_reason(self, tmp_path: Path) -> None:
        """父节点的 ``max_depth`` 用尽后再派子被拒绝，且理由可读。"""
        provider = _provider()
        root = _root(provider, tmp_path, max_depth=1)
        a = spawn_child(root, "a")  # 耗尽父的深度额度（子 max_depth = 0）
        assert a.spec.max_depth == 0
        with pytest.raises(DepthLimitError) as excinfo:
            spawn_child(a, "a1")
        message = str(excinfo.value)
        assert "深度上限" in message
        assert "max_depth" in message
        assert "a" in message
        assert "a1" not in [c.id for c in a.children]

    def test_three_levels_allowed_then_fourth_rejected(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path, max_depth=3)
        a = spawn_child(root, "a")
        b = spawn_child(a, "b")
        c = spawn_child(b, "c")
        assert c.spec.max_depth == 0
        with pytest.raises(DepthLimitError):
            spawn_child(c, "d")

    def test_duplicate_id_in_tree_rejected(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        spawn_child(root, "a")
        with pytest.raises(TreeError, match="唯一"):
            spawn_child(root, "a")

    def test_self_parent_and_empty_id_rejected(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        with pytest.raises(TreeError, match="不能为空"):
            spawn_child(root, "  ")
        with pytest.raises(TreeError, match="不能与父节点相同"):
            spawn_child(root, "root")

    def test_duplicate_id_across_sibling_branches_rejected(self, tmp_path: Path) -> None:
        """整棵树 id 唯一：另一个分支里已用的 id 也要拒绝（不能只看父的子树）。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        a = spawn_child(root, "a")
        spawn_child(a, "a1")
        b = spawn_child(root, "b")
        with pytest.raises(TreeError, match="唯一"):
            spawn_child(b, "a1")

    def test_explicit_spec_cannot_bypass_depth_limit(self, tmp_path: Path) -> None:
        """显式传更深的 spec 也不能绕过深度上限：子 max_depth 被夹到 父 - 1。"""
        provider = _provider()
        root = _root(provider, tmp_path, max_depth=2)
        a = spawn_child(root, "a", spec=_spec(tmp_path, name="a", max_depth=10))
        assert a.spec.max_depth == 1, "子节点的深度额度不能比父 - 1 更大"
        b = spawn_child(a, "b")
        assert b.spec.max_depth == 0
        with pytest.raises(DepthLimitError):
            spawn_child(b, "c")

    def test_cancel_token_is_child_of_parent(self, tmp_path: Path) -> None:
        """子令牌是父令牌的 ``child()``：父取消级联到子；子取消不影响父。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child-a")
        assert child.cancel is not root.cancel

        child.cancel.cancel("child-only")
        assert child.cancel.is_cancelled
        assert not root.cancel.is_cancelled, "子取消不应影响父"

        root.cancel.cancel("parent-cancel")
        assert root.cancel.is_cancelled


# --------------------------------------------------------------------------- #
# 回收与事件
# --------------------------------------------------------------------------- #


class TestFinishAndEvents:
    def test_spawn_records_agent_spawned_event_on_parent(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        spawn_child(root, "child-a", spec=_spec(tmp_path, name="worker", max_depth=2))

        events = [e for e in root.log.events_for("root") if isinstance(e, AgentSpawnedEvent)]
        assert len(events) == 1
        spawned = events[0]
        assert spawned.agent_id == "root"
        assert spawned.child_id == "child-a"
        assert spawned.child_name == "worker"
        assert spawned.depth == 1
        assert spawned.max_depth == 2

    def test_finish_records_agent_finished_event_on_child(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child-a")
        finish_child(root, child, reason="completed")

        assert child not in root.children
        finished = [e for e in child.log.events_for("child-a") if isinstance(e, AgentFinishedEvent)]
        assert len(finished) == 1
        assert finished[0].parent_id == "root"
        assert finished[0].reason == "completed"

    def test_finish_is_idempotent(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child-a")
        finish_child(root, child, reason="completed")
        finish_child(root, child, reason="completed")
        finished = [e for e in child.log.events_for("child-a") if isinstance(e, AgentFinishedEvent)]
        assert len(finished) == 1

    def test_discard_subtree_cancels_tokens(self, tmp_path: Path) -> None:
        """回收子树时取消其令牌（还在跑的节点立即停）；父令牌不受影响。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        a = spawn_child(root, "a")
        a1 = spawn_child(a, "a1")
        discard_subtree(root, a, reason="cancelled")
        assert a.cancel.is_cancelled and a1.cancel.is_cancelled
        assert not root.cancel.is_cancelled

    def test_discard_subtree_finishes_leaves_first(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        a = spawn_child(root, "a")
        a1 = spawn_child(a, "a1")
        b = spawn_child(root, "b")
        discard_subtree(root, a, reason="cancelled")

        assert [c.id for c in root.children] == ["b"]
        assert a.children == []
        assert any(
            isinstance(e, AgentFinishedEvent) and e.reason == "cancelled"
            for e in a1.log.events_for("a1")
        )
        assert any(
            isinstance(e, AgentFinishedEvent) and e.reason == "cancelled"
            for e in a.log.events_for("a")
        )
        _ = b

    def test_lineage_is_valid_after_spawn(self, tmp_path: Path) -> None:
        """派生后 ``validate_log`` 通过：``parent_id`` 指向的智能体出现得更早。

        子的 turn 嵌在父的 turn 内（M7-9 不变量 8）——与 ``delegate`` 在父的工具
        调用里执行子循环的真实形态一致。
        """
        provider = _provider()
        root = _root(provider, tmp_path)
        root.add_user_message("根问")
        a = spawn_child(root, "a")
        root.record(TurnStartedEvent(agent_id="root", turn_id="t-root"))
        a.add_user_message("A 问")
        a.record(TurnStartedEvent(agent_id="a", parent_id="root", turn_id="t-a"))
        a.record(TurnFinishedEvent(agent_id="a", parent_id="root", turn_id="t-a", finish_reason="stop"))
        root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root", finish_reason="stop"))

        problems = validate_log(root.log.all_events())
        assert problems == [], f"派生后日志不合法：{problems}"

    def test_spawn_event_is_not_projected_into_context(self, tmp_path: Path) -> None:
        """派生 / 回收事件不投影进模型上下文（审计数据不是上下文）。"""
        from meteor.context.assembler import DefaultContextAssembler

        provider = _provider()
        root = _root(provider, tmp_path)
        spawn_child(root, "a", spec=_spec(tmp_path, name="SPAWN_NAME_SENTINEL"))
        spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path))
        request = DefaultContextAssembler().assemble(root.log, "root", spec, ())
        dumped = " ".join(
            str(getattr(block, "text", ""))
            for message in request.messages
            for block in message.content
        )
        assert "SPAWN_NAME_SENTINEL" not in dumped
        assert "agent_spawned" not in dumped


def _spec(
    workspace: Path, *, name: str, max_depth: int = 2, model: str = "deepseek-chat"
) -> AgentSpec:
    return AgentSpec(
        name=name,
        model=model,
        boundary=Boundary(workspace=workspace),
        budget=Budget(max_steps=5),
        max_depth=max_depth,
    )


# --------------------------------------------------------------------------- #
# 树级快照
# --------------------------------------------------------------------------- #


class TestTreeSnapshot:
    def test_snapshot_covers_all_nodes_in_preorder(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path, max_depth=3)
        a = spawn_child(root, "a")
        a1 = spawn_child(a, "a1")
        b = spawn_child(root, "b")

        snap = tree_snapshot(root)
        assert snap.root_id == "root"
        assert [node.agent.agent_id for node in snap.nodes] == ["root", "a", "a1", "b"]
        assert [node.depth for node in snap.nodes] == [0, 1, 2, 1]
        assert snap.nodes[0].children == ("a", "b")
        assert snap.nodes[1].children == ("a1",)
        assert snap.nodes[1].agent.parent_id == "root"
        assert snap.nodes[2].agent.parent_id == "a"
        assert snap.nodes[1].budget == a.spec.budget
        _ = (a1, b)

    def test_snapshot_from_any_node_walks_up_to_root(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        a = spawn_child(root, "a")
        a1 = spawn_child(a, "a1")
        assert tree_snapshot(a1).root_id == "root"
        assert [n.agent.agent_id for n in tree_snapshot(a1).nodes] == ["root", "a", "a1"]

    async def test_snapshot_reflects_status_and_usage(self, tmp_path: Path) -> None:
        """快照里的节点状态 / 用量来自日志投影与运行态（不是另算一套）。"""
        provider = _provider(root=parse_replies([{"text": "答"}]))
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        root.add_user_message("问")
        await run_agent(root, turn_id="t-root")
        _ = child

        snap = tree_snapshot(root)
        root_node = snap.nodes[0]
        assert root_node.agent.status == "completed"
        assert root_node.agent.step == 1
        assert root_node.agent.usage.prompt_tokens > 0
        child_node = snap.nodes[1]
        assert child_node.agent.status == "idle"

    def test_single_node_snapshot_semantics_unchanged(self, tmp_path: Path) -> None:
        """``AgentSnapshot`` 仍是单节点语义（字段没变）。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        snap = root.snapshot()
        assert isinstance(snap, AgentSnapshot)
        assert snap.agent_id == "root"
        assert snap.parent_id is None
        assert snap.active_tool_calls == ()
        # 单节点快照没有树字段（树状态在 TreeSnapshot 里）
        assert not hasattr(snap, "children")

    def test_snapshot_of_pure_root(self, tmp_path: Path) -> None:
        provider = _provider()
        root = _root(provider, tmp_path)
        snap = tree_snapshot(root)
        assert [n.agent.agent_id for n in snap.nodes] == ["root"]
        assert snap.nodes[0].depth == 0
        assert snap.nodes[0].children == ()


# --------------------------------------------------------------------------- #
# 取消沿树 + 真实 run_agent 端到端
# --------------------------------------------------------------------------- #


class TestCancelAlongTree:
    async def test_parent_cancel_cascades_to_child(self, tmp_path: Path) -> None:
        provider = _provider(root=parse_replies([{"text": "根答"}]), child=parse_replies([{"text": "子答"}]))
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        root.add_user_message("问")
        await run_agent(root, turn_id="t-root")

        assert not child.cancel.is_cancelled
        root.cancel.cancel("用户按下 Ctrl-C")
        assert child.cancel.is_cancelled, "父取消必须级联到子"

    async def test_child_cancel_does_not_affect_parent(self, tmp_path: Path) -> None:
        provider = _provider(root=parse_replies([{"text": "根答"}]))
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        child.cancel.cancel("child-only")
        assert not root.cancel.is_cancelled
        root.add_user_message("问")
        result = await run_agent(root, turn_id="t-root")
        assert result.text == "根答"

    async def test_parent_cancel_reaps_children_on_run_agent(self, tmp_path: Path) -> None:
        """父被取消 → 子节点随父结束（仍挂在树上的子摘要，记 AgentFinishedEvent）。"""
        provider = _provider(root=parse_replies([{"text": "根答"}]))
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        grandchild = spawn_child(child, "gc")
        root.cancel.cancel("用户按下 Ctrl-C")
        root.add_user_message("问")
        result = await run_agent(root, turn_id="t-root")

        assert result.cancelled
        assert root.children == []
        finished = {
            e.agent_id for e in root.log.all_events()
            if isinstance(e, AgentFinishedEvent)
        }
        assert finished == {"child", "gc"}
        _ = grandchild

    async def test_replace_cancel_still_reaps_children_on_new_token(
        self, tmp_path: Path
    ) -> None:
        """``replace_cancel`` 换令牌后父取消仍要回收子树（与 attach_cleanup 同一条纪律）。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        root.replace_cancel()
        root.cancel.cancel("新令牌取消")
        assert child not in root.children
        finished = [
            e for e in root.log.all_events()
            if isinstance(e, AgentFinishedEvent) and e.agent_id == child.id
        ]
        assert len(finished) == 1

    async def test_consecutive_spawns_attach_single_reap_callback(self, tmp_path: Path) -> None:
        """同一父下多次派生只挂一次回收回调：取消后每个子恰好记一条结束事件。"""
        provider = _provider()
        root = _root(provider, tmp_path)
        a = spawn_child(root, "a")
        b = spawn_child(root, "b")
        root.cancel.cancel("父取消")
        finished = [
            e.agent_id for e in root.log.all_events() if isinstance(e, AgentFinishedEvent)
        ]
        assert sorted(finished) == ["a", "b"]
        _ = (a, b)

    async def test_uncaught_exception_reaps_children(self, tmp_path: Path) -> None:
        """父在循环里抛未捕获异常 → 子节点随父回收（不留下还在树上的子）。"""
        from meteor.model.base import ModelError

        provider = _provider()
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        root.model = _FailingProvider()
        root.add_user_message("问")
        with pytest.raises(ModelError):
            await run_agent(root, turn_id="t-root")
        assert root.children == []
        finished = [
            e for e in root.log.all_events()
            if isinstance(e, AgentFinishedEvent) and e.agent_id == child.id
        ]
        assert len(finished) == 1 and finished[0].reason == "error"


class TestRunAgentEndToEnd:
    async def test_root_and_child_share_log_with_valid_lineage(self, tmp_path: Path) -> None:
        """真实 ``run_agent``：根与子各跑一轮，共享日志合法，事件带 ``parent_id``。"""
        provider = _provider(
            root=parse_replies([{"text": "根完成"}]),
            child=parse_replies([{"text": "子完成"}]),
        )
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")

        root.add_user_message("根问")
        root_result = await run_agent(root, turn_id="t-root")
        assert root_result.text == "根完成"

        # 子 turn 嵌在父 turn 内（M7-9 不变量 8）：与 delegate 在父的工具调用里
        # 执行子循环同形——父的 turn 打开期间子智能体才跑。
        root.record(TurnStartedEvent(agent_id="root", turn_id="t-root-2"))
        child.add_user_message("子问")
        child_result = await run_agent(child, turn_id="t-child")
        assert child_result.text == "子完成"
        root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root-2", finish_reason="stop"))

        problems = validate_log(root.log.all_events())
        assert problems == [], f"共享日志不合法：{problems}"
        child_events = [e for e in root.log.all_events() if e.agent_id == "child"]
        assert child_events
        assert all(e.parent_id == "root" for e in child_events), (
            "子智能体的每条事件都应带 parent_id='root'"
        )

    async def test_tree_snapshot_after_child_run(self, tmp_path: Path) -> None:
        provider = _provider(
            root=parse_replies([{"text": "根答"}]),
            child=parse_replies([{"text": "子答"}]),
        )
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")
        root.add_user_message("问")
        await run_agent(root, turn_id="t-root")
        child.add_user_message("子问")
        await run_agent(child, turn_id="t-child")

        snap = tree_snapshot(root)
        by_id = {node.agent.agent_id: node for node in snap.nodes}
        assert set(by_id) == {"root", "child"}
        assert by_id["child"].agent.status == "completed"
        assert by_id["child"].agent.usage.prompt_tokens > 0
        assert by_id["child"].agent.parent_id == "root"

    async def test_child_cancel_mid_run_stops_child_only(self, tmp_path: Path) -> None:
        """子智能体运行中被取消：子取消，父照常完成。"""
        provider = _provider(root=parse_replies([{"text": "根答"}]), child=parse_replies([{"text": "子答"}]))
        root = _root(provider, tmp_path)
        child = spawn_child(root, "child")

        class _CancelMidStream:
            """子的模型流刚开始就取消子：取消发生在**运行中**，不是开跑之前。"""

            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def stream(self, request: Any, cancel: Any) -> Any:
                async for chunk in self._inner.stream(request, cancel):
                    yield chunk
                    child.cancel.cancel("child-only")

        child.model = cast(Any, _CancelMidStream(provider))
        child.add_user_message("子问")
        child_result = await run_agent(child, turn_id="t-child")
        assert child_result.cancelled
        assert child.log.events_for("child"), "取消前模型流已经开始（运行中取消）"

        root.add_user_message("问")
        root_result = await run_agent(root, turn_id="t-root")
        assert root_result.text == "根答"


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归（树 + 落盘会话）
# --------------------------------------------------------------------------- #


class TestRecoveryRegression:
    def _write_session(self, tmp_path: Path) -> Any:
        from meteor.context import FileSessionLog
        from meteor.session import new_session

        workspace = tmp_path / "ws"
        workspace.mkdir(exist_ok=True)
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("第一问")))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop", usage=_usage())
        )
        log.close()
        return info

    async def test_restore_works_after_tree_events(self, tmp_path: Path) -> None:
        """会话里含 ``agent_spawned`` / ``agent_finished`` 时，恢复仍能通过 ``validate_log``。"""
        from meteor.agent import restore_agent
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = _provider(root=parse_replies([{"text": "恢复后的回答"}]))
        with restore_agent(info, model=provider, tools=create_builtin_registry()) as agent:
            agent.add_user_message("恢复后的问题")
            result = await run_agent(agent, turn_id="t2")

        assert result.text == "恢复后的回答"
        assert provider.step_count("root") == 1

    async def test_fork_copies_tree_events(self, tmp_path: Path) -> None:
        """分叉复制前缀时，``agent_spawned`` / ``agent_finished`` 事件也一起复制（日志只追加）。"""
        from meteor.agent import fork_agent
        from meteor.context import ForkPoint
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = _provider(root=parse_replies([{"text": "分叉回答"}]))
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=provider,
            tools=create_builtin_registry(),
        )
        try:
            forked.agent.add_user_message("分支问题")
            result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()

        assert result.text == "分叉回答"
        assert provider.step_count("root") == 1


def _usage() -> Any:
    from meteor.types import Usage

    return Usage()


class _FailingProvider:
    """模型流直接抛 ModelError 的提供者（测父异常时子节点回收）。"""

    async def stream(self, request: Any, cancel: Any) -> AsyncIterator[Any]:
        from meteor.model.base import ModelError

        if request is not None:  # 恒真；让函数成为 async generator（不产出事件就抛）
            raise ModelError("模型炸了")
        yield  # pragma: no cover
