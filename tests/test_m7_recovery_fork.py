"""M7-9 多智能体的恢复与分叉。

验收点（step-09 施工单）：

* 恢复后子智能体事件的 ``parent_id`` 正确，父链上的判定与钩子照常生效（不是裸句柄）；
* 分叉保留**整棵树**（子智能体事件不被 ``agent_id`` 过滤掉），新分支血缘自洽；
* 违反任一加强不变量的日志被拒绝并给出可读原因；
* 旧日志（无 ``parent_id`` 的单智能体日志）继续可恢复；
* 真实 ``run_agent`` 端到端 + 恢复 / 分叉回归。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import RecoveryError, fork_agent, restore_agent, run_agent
from meteor.agent.delegate import make_delegate_tool
from meteor.agent.private_dirs import private_dir_for
from meteor.agent.tree import attach_child, spawn_child
from meteor.app.session_wiring import resume_session, start_new_session, undo_session
from meteor.cancel import CancelToken
from meteor.context import FileSessionLog, ForkPoint, InMemoryLog, validate_log
from meteor.context.fork import ForkError, ForkView, root_agent_id
from meteor.context.log import read_events_readonly
from meteor.hooks.base import HookOutcome, HookRegistry
from meteor.permission import PermissionEngine
from meteor.session import SessionInfo, new_session
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentFinishedEvent,
    AgentSpawnedEvent,
    AgentSpec,
    Boundary,
    Budget,
    HookEvent,
    HookKind,
    HookPayload,
    HookPoint,
    LogEvent,
    Message,
    ModelRequest,
    TextDelta,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


def _delegate_call(task: str, name: str) -> dict[str, Any]:
    return {
        "tool_calls": [
            {
                "id": f"c-{name}",
                "name": "delegate",
                "arguments": {"spec": {"name": name}, "task": task},
            }
        ]
    }


def _tools() -> Any:
    return create_builtin_registry(extra_tools=(make_delegate_tool(),))


def _root_spec(ws: Path) -> AgentSpec:
    return AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=ws),
        budget=Budget(max_steps=10),
    )


async def _delegate_session(tmp_path: Path, *, turns: int = 1) -> tuple[SessionInfo, Path]:
    """真实 ``run_agent``：根每轮 ``delegate`` 一个子智能体（名字互不相同），落盘后关闭。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    names = ["researcher", "writer", "reviewer"]
    root_replies: list[dict[str, Any]] = []
    for index in range(turns):
        root_replies.append(_delegate_call(f"任务 {index + 1}", names[index]))
        root_replies.append({"text": f"第 {index + 1} 轮答"})
    provider = ScriptedProvider(
        {
            "root": parse_replies(root_replies),
            **{
                name: parse_replies([{"text": f"{name} 结论"}])
                for name in names[:turns]
            },
        }
    )
    startup = start_new_session(
        model="deepseek-chat",
        workspace=ws,
        provider=provider,
        tools=_tools(),
        spec=_root_spec(ws),
        state_dir=tmp_path / "state",
    )
    try:
        for index in range(turns):
            startup.agent.add_user_message(f"第 {index + 1} 问")
            result = await run_agent(startup.agent, turn_id=f"t{index + 1}")
            assert result.text == f"第 {index + 1} 轮答"
    finally:
        startup.close()
    return startup.info, ws


def _stamp(events: Sequence[LogEvent]) -> list[LogEvent]:
    """按日志规则分配 seq（模拟 append 后的结果）。"""
    log = InMemoryLog()
    return [log.append(event) for event in events]


def _write_log(tmp_path: Path, events: Sequence[LogEvent]) -> SessionInfo:
    """按日志规则落盘一份手搓的多智能体日志（校验器与恢复的拒绝路径用）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    info = new_session(
        model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
    )
    log = FileSessionLog(info.events_path)
    for event in events:
        log.append(event)
    log.close()
    return info


def _turn(agent_id: str, turn_id: str, parent_id: str | None = None) -> list[LogEvent]:
    return [
        TurnStartedEvent(agent_id=agent_id, parent_id=parent_id, turn_id=turn_id),
        UserMessageEvent(agent_id=agent_id, parent_id=parent_id, message=Message.user("问")),
        TurnFinishedEvent(
            agent_id=agent_id, parent_id=parent_id, turn_id=turn_id, finish_reason="stop"
        ),
    ]


def _healthy_tree_events() -> list[LogEvent]:
    """一份健康的多智能体日志：子的 turn 嵌在父的 turn 内，子已结束。"""
    return [
        TurnStartedEvent(agent_id="root", turn_id="t1"),
        UserMessageEvent(agent_id="root", message=Message.user("根问")),
        AgentSpawnedEvent(agent_id="root", child_id="child", child_name="子", depth=1, max_depth=2),
        *_turn("child", "c1", parent_id="root"),
        AgentFinishedEvent(agent_id="child", parent_id="root", reason="completed"),
        TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
    ]


class _RecordingHook:
    """记录自己被谁触发的观察型钩子。"""

    def __init__(self, seen: list[str]) -> None:
        self._seen = seen

    @property
    def name(self) -> str:
        return "recording"

    @property
    def point(self) -> HookPoint:
        return "before_request"

    @property
    def kind(self) -> HookKind:
        return "observer"

    async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
        self._seen.append(payload.agent_id)
        return HookOutcome()


class _GatedProvider:
    """流式模型桩：吐一小段文本后停住，直到取消令牌被取消（协作取消的确定性用例）。"""

    async def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[Any]:
        yield TextDelta(text="开始")
        while not cancel.is_cancelled:
            await asyncio.sleep(0)
        cancel.raise_if_cancelled()


# --------------------------------------------------------------------------- #
# 恢复：保留 parent_id 与父链装配
# --------------------------------------------------------------------------- #


class TestRestoreKeepsLineageAndAssembly:
    async def test_restored_tree_keeps_parent_id_and_assembles_parent_chain(
        self, tmp_path: Path
    ) -> None:
        """恢复不再返回裸句柄：整棵树按血缘重建，判定 / 审批 / 沙箱 / 钩子 / MCP 沿树装配。"""
        info, ws = await _delegate_session(tmp_path)
        engine = PermissionEngine(boundary=Boundary(workspace=ws))
        approver, sandbox, mcp = object(), object(), object()
        hooks = HookRegistry()

        restored = restore_agent(
            info,
            model=ScriptedProvider({}),
            tools=_tools(),
            engine=engine,
            approver=approver,
            sandbox=sandbox,
            hooks=hooks,
            mcp=mcp,
        )
        try:
            root = restored.agent
            child = restored.handles["researcher"]
            assert set(restored.handles) == {"root", "researcher"}
            assert root.parent_id is None and root.parent is None and root.depth == 0
            assert child.parent_id == "root", "恢复出的子智能体必须保留 parent_id"
            assert child.parent is root and child.depth == 1
            # 父链装配：根用调用方的判定器，子从父引擎派生（收窄到自己的私有目录）
            assert root.engine is engine
            assert child.engine is not None and child.engine is not engine
            assert child.engine.boundary.write_root == private_dir_for(ws, "researcher")
            assert child.approver is approver
            assert child.sandbox is sandbox
            assert child.hooks is hooks
            assert child.mcp is mcp, "MCP 运行时共享、不拥有：恢复的树沿用同一份"
            # 已结束的子智能体只接血缘指针，不挂回 children（不是活动子树）
            assert all(item is not child for item in root.children)
            assert child.parent is root
            # 恢复后子写的事件带正确的 parent_id，日志仍然合法
            child.add_user_message("再问一次")
            assert child.log.events_for("researcher")[-1].parent_id == "root"
            assert validate_log(root.log.all_events()) == []
        finally:
            restored.close()

    async def test_restored_root_cancel_does_not_refinish_historical_child(
        self, tmp_path: Path
    ) -> None:
        """已结束的子智能体不是活动子树：根取消时不能再给它补一条 agent_finished。"""
        info, ws = await _delegate_session(tmp_path)
        restored = restore_agent(
            info, model=ScriptedProvider({}), tools=_tools(), engine=PermissionEngine(
                boundary=Boundary(workspace=ws)
            ),
        )
        try:
            before = sum(
                1
                for event in restored.agent.log.all_events()
                if isinstance(event, AgentFinishedEvent) and event.agent_id == "researcher"
            )
            assert before == 1
            restored.agent.cancel.cancel("用户按下 Ctrl-C")
            after = [
                event
                for event in restored.agent.log.all_events()
                if isinstance(event, AgentFinishedEvent) and event.agent_id == "researcher"
            ]
            assert len(after) == before, "历史子节点不能被当成活动子树重复回收"
        finally:
            restored.close()

    async def test_restore_child_directly_derives_from_parent_chain(self, tmp_path: Path) -> None:
        """直接恢复子智能体：parent_id / parent / depth 正确，判定器是目标自己那个，
        钩子在恢复出的子智能体上照常触发且记带 parent_id。"""
        info, ws = await _delegate_session(tmp_path)
        child_engine = PermissionEngine(
            boundary=Boundary(workspace=ws, write_root=private_dir_for(ws, "researcher"))
        )
        approver, mcp = object(), object()
        seen: list[str] = []
        hooks = HookRegistry()
        hooks.register(_RecordingHook(seen))
        provider = ScriptedProvider({"researcher": parse_replies([{"text": "子继续"}])})

        restored = restore_agent(
            info,
            model=provider,
            tools=_tools(),
            agent_id="researcher",
            engine=child_engine,
            approver=approver,
            hooks=hooks,
            mcp=mcp,
        )
        try:
            child = restored.agent
            root = restored.handles["root"]
            assert child.id == "researcher" and child.parent_id == "root"
            assert child.parent is root and child.depth == 1
            assert child.engine is child_engine
            assert root.engine is None, "根只是血缘脚手架，不拿目标那个收窄过的判定器"
            assert child.approver is approver and child.hooks is hooks and child.mcp is mcp
            assert child.spec.max_depth == 2 and child.spec.name == "researcher"
            assert child.spec.boundary.write_root == private_dir_for(ws, "researcher")
            # 恢复出的子智能体能继续对话；子的 turn 嵌在父的 turn 内
            root.record(TurnStartedEvent(agent_id="root", turn_id="t-resume"))
            child.add_user_message("继续")
            result = await run_agent(child, turn_id="t-child-resume")
            root.record(TurnFinishedEvent(agent_id="root", turn_id="t-resume", finish_reason="stop"))
            assert result.text == "子继续"
            assert seen == ["researcher"], "钩子要在恢复出的子智能体上触发"
            hook_events = [
                event
                for event in child.log.all_events()
                if isinstance(event, HookEvent)
            ]
            assert hook_events and all(event.parent_id == "root" for event in hook_events)
            assert validate_log(child.log.all_events()) == []
        finally:
            restored.close()

    async def test_restore_attaches_to_live_parent_handle(self, tmp_path: Path) -> None:
        """``parent=`` 把恢复出的子接到现存的父句柄上：血缘必须一致，装配从父继承。"""
        info, ws = await _delegate_session(tmp_path)
        provider = ScriptedProvider({})
        live_root = build_agent(provider, agent_id="root", workspace=ws, tools=_tools())
        live_root.engine = PermissionEngine(boundary=Boundary(workspace=ws))
        live_root.approver = object()

        restored = restore_agent(
            info, model=provider, tools=_tools(), agent_id="researcher", parent=live_root
        )
        try:
            child = restored.agent
            assert child.parent is live_root and child.parent_id == "root" and child.depth == 1
            assert child.engine is not None and child.engine is not live_root.engine
            assert child.approver is live_root.approver
            assert all(item is not child for item in live_root.children), "已结束的子不挂回 children"
            assert set(restored.handles) == {"root", "researcher"}, "父以上的链由调用方持有，不重建"
            assert restored.handles["root"] is live_root, "handles 里的父句柄不能被脚手架覆盖"
        finally:
            restored.close()

        with pytest.raises(RecoveryError, match="不一致"):
            restore_agent(
                info,
                model=provider,
                tools=_tools(),
                agent_id="researcher",
                parent=build_agent(provider, agent_id="someone-else", workspace=ws),
            )
        with pytest.raises(RecoveryError, match="根智能体"):
            restore_agent(
                info, model=provider, tools=_tools(), agent_id="root", parent=live_root
            )

    async def test_resume_session_wires_child_from_lineage(self, tmp_path: Path) -> None:
        """接线层入口：恢复子智能体时规格按日志血缘重建（私有目录 / 深度额度），装配参数转发。"""
        info, ws = await _delegate_session(tmp_path)
        engine = PermissionEngine(boundary=Boundary(workspace=ws))
        hooks = HookRegistry()
        startup = resume_session(
            info.session_id,
            provider=ScriptedProvider({}),
            tools=_tools(),
            agent_id="researcher",
            state_dir=tmp_path / "state",
            engine=engine,
            hooks=hooks,
        )
        try:
            child = startup.agent
            assert child.parent_id == "root" and child.depth == 1
            assert child.spec.boundary.write_root == private_dir_for(ws, "researcher")
            assert child.spec.max_depth == 2
            assert child.engine is engine and child.hooks is hooks
        finally:
            startup.close()

    async def test_restored_child_can_continue_without_a_manual_parent_turn(
        self, tmp_path: Path
    ) -> None:
        """恢复出的子智能体直接续写（不手工包一层父 turn）：父链托管边界，日志仍然合法。

        续写时所有 turn 都已收尾——没有托管边界的话，新写的子 turn 不嵌在任何祖先 turn 里，
        会话此后再也无法严格恢复（公开入口 ``resume_session(agent_id=…)`` 必然踩到）。
        """
        info, _ws = await _delegate_session(tmp_path)
        provider = ScriptedProvider({"researcher": parse_replies([{"text": "子继续"}])})
        restored = restore_agent(
            info, model=provider, tools=_tools(), agent_id="researcher"
        )
        try:
            child = restored.agent
            child.add_user_message("继续")
            result = await run_agent(child, turn_id="t-child-resume")
            assert result.text == "子继续"
            events = child.log.all_events()
            assert validate_log(events) == []
            opened = [
                event
                for event in events
                if isinstance(event, TurnStartedEvent) and event.turn_id.startswith("host-")
            ]
            assert [event.agent_id for event in opened] == ["root"], "根 → 父各开一个托管边界"
            closed = [
                event
                for event in events
                if isinstance(event, TurnFinishedEvent) and event.finish_reason == "host"
            ]
            assert [event.agent_id for event in closed] == ["root"], "托管边界在子 turn 之后收尾"
        finally:
            restored.close()
        # 再恢复一次（严格）必须成功——会话没有被写成无法恢复的样子
        again = restore_agent(
            info, model=ScriptedProvider({}), tools=_tools(), agent_id="researcher"
        )
        again.close()

    async def test_delegated_child_turn_does_not_open_host_turns(self, tmp_path: Path) -> None:
        """正常委派（祖先 turn 开着）不多记任何事件。"""
        info, _ws = await _delegate_session(tmp_path)
        events, _warnings = read_events_readonly(info.events_path)
        assert not [
            event
            for event in events
            if isinstance(event, TurnStartedEvent) and event.turn_id.startswith("host-")
        ]

    async def test_host_turns_close_when_the_resumed_turn_is_cancelled(
        self, tmp_path: Path
    ) -> None:
        """续写被协作取消：托管边界照样收尾，日志仍然合法（不留交叉收尾 / 半轮）。"""
        info, _ws = await _delegate_session(tmp_path)
        restored = restore_agent(
            info, model=_GatedProvider(), tools=_tools(), agent_id="researcher"
        )
        try:
            child = restored.agent
            child.add_user_message("继续")
            turn = asyncio.create_task(run_agent(child, turn_id="t-cancel"))
            for _ in range(50):
                await asyncio.sleep(0)
            child.cancel.cancel("测试取消")
            result = await asyncio.wait_for(turn, 5)
            assert result.cancelled is True
            assert validate_log(child.log.all_events()) == []
        finally:
            restored.close()

    async def test_resumed_child_keeps_the_session_budget(self, tmp_path: Path) -> None:
        """恢复子智能体时预算沿用会话记录（脚手架与子句柄都是），不悄悄落回默认值。"""
        info, _ws = await _delegate_session(tmp_path)
        assert info.budget.max_steps == 10, "前提：会话记录钉住了 max_steps=10"
        startup = resume_session(
            info.session_id,
            provider=ScriptedProvider({}),
            tools=_tools(),
            agent_id="researcher",
            state_dir=tmp_path / "state",
        )
        try:
            assert startup.agent.spec.budget.max_steps == 10
        finally:
            startup.close()

    async def test_undo_session_for_child_keeps_parent_id(self, tmp_path: Path) -> None:
        """离线撤销子智能体：追加的事件带父指针，日志仍然合法。"""
        info, _ws = await _delegate_session(tmp_path)
        undo_session(info, last_n=1, agent_id="researcher")
        events, _warnings = read_events_readonly(info.events_path)
        assert validate_log(events) == [], "非根智能体追加的事件必须带 parent_id"


# --------------------------------------------------------------------------- #
# 分叉：保留整棵树
# --------------------------------------------------------------------------- #


class TestForkKeepsWholeTree:
    async def test_fork_copies_child_events_and_rebuilds_lineage(self, tmp_path: Path) -> None:
        """分叉复制整棵树的前缀（子事件不被过滤），新分支续写后血缘仍自洽。"""
        info, _ws = await _delegate_session(tmp_path, turns=2)
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=ScriptedProvider({"root": parse_replies([{"text": "分支答"}])}),
            tools=_tools(),
        )
        try:
            events = forked.agent.log.all_events()
            child_events = [event for event in events if event.agent_id == "researcher"]
            assert child_events, "子智能体的事件必须一起复制进新分支"
            assert all(event.parent_id == "root" for event in child_events)
            assert not [event for event in events if event.agent_id == "writer"], (
                "第 2 轮才派生的子智能体不在前缀里"
            )
            assert validate_log(events) == []
            assert forked.agent.parent_id is None
            assert forked.handles["researcher"].parent_id == "root"
            assert forked.handles["researcher"].parent is forked.agent
            # 新分支续写：根写的事件 parent_id 为空，整份日志仍然合法
            forked.agent.add_user_message("分支问")
            result = await run_agent(forked.agent, turn_id="t-fork")
            assert result.text == "分支答"
            assert forked.agent.log.all_events()[-2].parent_id is None
            assert validate_log(forked.agent.log.all_events()) == []
        finally:
            forked.close()

    def test_readonly_fork_view_rebuilds_tree_and_stays_readonly(self, tmp_path: Path) -> None:
        info, _ws = _delegate_session_sync(tmp_path, turns=2)
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=ScriptedProvider({}),
            tools=_tools(),
            new_session=False,
        )
        assert forked.session is None
        assert isinstance(forked.agent.log, ForkView)
        assert forked.handles["researcher"].parent_id == "root"
        with pytest.raises(NotImplementedError):
            forked.agent.add_user_message("视图不能写")

    def test_user_message_index_defaults_to_root_and_can_anchor_on_agent(
        self, tmp_path: Path
    ) -> None:
        """子的任务提示也是 UserMessageEvent：默认只数根的；显式锚定到子会切进父 turn 而被拒。"""
        info, _ws = _delegate_session_sync(tmp_path, turns=2)
        source, _warnings = read_events_readonly(info.events_path)
        users = [event for event in source if isinstance(event, UserMessageEvent)]
        assert [event.agent_id for event in users] == ["root", "researcher", "root", "writer"]

        prefix = ForkPoint.before_user_message(2).resolve(source)
        assert validate_log(prefix) == [], "按根的第 2 条消息切：前缀是完整的第一轮"
        assert not [event for event in prefix if event.agent_id == "writer"]

        anchored = ForkPoint.before_user_message(1, agent_id="researcher")
        assert "researcher" in anchored.describe()
        with pytest.raises(ForkError, match="不干净") as exc_info:
            fork_agent(
                info,
                anchored,
                model=ScriptedProvider({}),
                tools=_tools(),
            )
        assert "researcher" in str(exc_info.value)

    def test_fork_point_validation(self) -> None:
        with pytest.raises(ForkError, match="agent_id 只能与 user_message_index 搭配"):
            ForkPoint(up_to_seq=3, agent_id="researcher")
        with pytest.raises(ForkError, match="不能为空"):
            ForkPoint.before_user_message(1, agent_id="   ")
        assert ForkPoint.before_user_message(2).describe() == "第 2 条用户消息之前"
        assert root_agent_id([]) is None
        assert root_agent_id([UserMessageEvent(agent_id="main", message=Message.user("x"))]) == "main"


def _delegate_session_sync(tmp_path: Path, *, turns: int = 1) -> tuple[SessionInfo, Path]:
    """同步包装：非异步用例也要一份真实的 delegate 会话日志。"""
    import asyncio

    return asyncio.run(_delegate_session(tmp_path, turns=turns))


# --------------------------------------------------------------------------- #
# validate_log：多智能体加强不变量（拒绝并给出可读原因）
# --------------------------------------------------------------------------- #


class TestStrengthenedInvariants:
    def _assert_rejected(
        self, tmp_path: Path, events: Sequence[LogEvent], *needles: str
    ) -> None:
        problems = validate_log(_stamp(events))
        joined = "\n".join(problems)
        for needle in needles:
            assert needle in joined, f"缺少可读原因 {needle!r}，实际：{joined}"
        info = _write_log(tmp_path, events)
        with pytest.raises(RecoveryError) as exc_info:
            restore_agent(info, model=ScriptedProvider({}), tools=_tools())
        for needle in needles:
            assert needle in str(exc_info.value)
        # 非严格模式照常恢复，把问题留给调用方
        lenient = restore_agent(info, model=ScriptedProvider({}), tools=_tools(), strict=False)
        try:
            assert lenient.problems and any(needle in item for item in lenient.problems for needle in needles)
        finally:
            lenient.close()

    def test_healthy_tree_log_passes(self, tmp_path: Path) -> None:
        events = _healthy_tree_events()
        assert validate_log(_stamp(events)) == []
        info = _write_log(tmp_path, events)
        restored = restore_agent(info, model=ScriptedProvider({}), tools=_tools())
        try:
            assert restored.agent.parent_id is None
            assert restored.handles["child"].parent_id == "root"
        finally:
            restored.close()

    def test_non_root_agent_must_carry_parent_id(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="child", depth=1, max_depth=2),
            UserMessageEvent(agent_id="child", message=Message.user("缺父指针")),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ]
        self._assert_rejected(tmp_path, events, "非根智能体缺少 parent_id", "agent=child")

    def test_two_parentless_agents_are_rejected(self, tmp_path: Path) -> None:
        events = [*_turn("root", "t1"), *_turn("worker", "w1")]
        self._assert_rejected(tmp_path, events, "非根智能体缺少 parent_id", "一棵树只有一个根")

    def test_inconsistent_parent_pointer_is_rejected(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="child", depth=1, max_depth=2),
            UserMessageEvent(agent_id="child", parent_id="root", message=Message.user("a")),
            UserMessageEvent(agent_id="child", parent_id="ghost", message=Message.user("b")),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ]
        self._assert_rejected(tmp_path, events, "parent_id 不一致")

    def test_lineage_cycle_is_rejected(self, tmp_path: Path) -> None:
        events = [
            UserMessageEvent(agent_id="root", message=Message.user("根")),
            UserMessageEvent(agent_id="b", parent_id="root", message=Message.user("b")),
            UserMessageEvent(agent_id="root", parent_id="b", message=Message.user("又")),
        ]
        self._assert_rejected(tmp_path, events, "血缘成环", "root -> b -> root")

    def test_depth_beyond_max_depth_is_rejected(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="c1", depth=1, max_depth=0),
            UserMessageEvent(agent_id="c1", parent_id="root", message=Message.user("c1")),
            TurnStartedEvent(agent_id="c1", parent_id="root", turn_id="c1"),
            AgentSpawnedEvent(agent_id="c1", child_id="c2", depth=2, max_depth=0),
            UserMessageEvent(agent_id="c2", parent_id="c1", message=Message.user("c2")),
            TurnFinishedEvent(agent_id="c1", parent_id="root", turn_id="c1", finish_reason="stop"),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ]
        self._assert_rejected(tmp_path, events, "深度超过 max_depth", "已到上限")

    def test_depth_record_must_match_lineage_chain(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="c1", depth=4, max_depth=0),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ]
        self._assert_rejected(tmp_path, events, "深度不一致", "计算是 1")

    def test_max_depth_param_rejects_deeper_tree(self, tmp_path: Path) -> None:
        events = _healthy_tree_events()
        assert validate_log(_stamp(events), max_depth=1) == []
        problems = validate_log(_stamp(events), max_depth=0)
        assert any("深度超过 max_depth" in item and "depth=1" in item for item in problems)

    def test_child_turn_outside_parent_turn_is_rejected(self, tmp_path: Path) -> None:
        events = [
            *_turn("root", "t0"),
            AgentSpawnedEvent(agent_id="root", child_id="child", depth=1, max_depth=2),
            *_turn("child", "c1", parent_id="root"),
        ]
        self._assert_rejected(tmp_path, events, "子 turn 没有嵌在父 turn 内", "agent=child")

    def test_crossed_turns_are_rejected(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            TurnStartedEvent(agent_id="child", parent_id="root", turn_id="c1"),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
            TurnFinishedEvent(agent_id="child", parent_id="root", turn_id="c1", finish_reason="stop"),
        ]
        self._assert_rejected(tmp_path, events, "turn 交叉收尾")

    def test_sibling_turns_interleaved_inside_parent_turn_are_allowed(self, tmp_path: Path) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="a", depth=1, max_depth=2),
            AgentSpawnedEvent(agent_id="root", child_id="b", depth=1, max_depth=2),
            TurnStartedEvent(agent_id="a", parent_id="root", turn_id="a1"),
            TurnStartedEvent(agent_id="b", parent_id="root", turn_id="b1"),
            TurnFinishedEvent(agent_id="a", parent_id="root", turn_id="a1", finish_reason="stop"),
            TurnFinishedEvent(agent_id="b", parent_id="root", turn_id="b1", finish_reason="stop"),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ]
        assert validate_log(_stamp(events)) == []


# --------------------------------------------------------------------------- #
# 旧日志兼容 + 树接线
# --------------------------------------------------------------------------- #


class TestLegacyLogAndTreeWiring:
    def test_single_agent_log_without_parent_id_still_restores(self, tmp_path: Path) -> None:
        events = [*_turn("root", "t1"), *_turn("root", "t2")]
        assert validate_log(_stamp(events)) == []
        info = _write_log(tmp_path, events)
        restored = restore_agent(info, model=ScriptedProvider({}), tools=_tools())
        try:
            assert restored.agent.parent_id is None
            assert list(restored.handles) == ["root"]
            assert restored.problems == ()
        finally:
            restored.close()

    def test_empty_log_restores_single_root(self, tmp_path: Path) -> None:
        info = _write_log(tmp_path, [])
        restored = restore_agent(info, model=ScriptedProvider({}), tools=_tools())
        try:
            assert list(restored.handles) == ["root"]
        finally:
            restored.close()

    def test_attach_child_is_idempotent(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        provider = ScriptedProvider({})
        root = build_agent(provider, agent_id="root", workspace=ws)
        child = spawn_child(root, "child")
        attach_child(root, child)
        assert [item.id for item in root.children] == ["child"]
        assert child.parent is root and child.depth == 1
