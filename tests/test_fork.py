"""M2-5 分叉：从某条事件起投影另一条路径。

三条关键纪律各有专项断言：
1. **分叉后的投影与"在原日志上截断到该点"逐字段相同**；
2. **分叉写入不修改原日志**（文件内容哈希前后一致）；
3. ``ForkView.append()`` 抛 ``NotImplementedError``——视图不能写。

另有：分叉点越界报清晰错误、分叉出的新会话可再恢复可再分叉、
以及"截断在 turn 中间会被拒绝"（否则会留下悬空 tool_call_id）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, fork_agent, restore_agent, run_agent
from meteor.context import FileSessionLog, ForkError, ForkPoint, ForkView, validate_log
from meteor.context.assembler import DefaultContextAssembler
from meteor.context.log import InMemoryLog
from meteor.model import ChatCompletionsProvider
from meteor.session import new_session
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    LogEvent,
    Message,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


class _NullModel:
    """分叉/投影阶段不调模型的占位实现。"""

    def stream(self, request: Any, cancel: Any) -> Any:  # pragma: no cover
        raise AssertionError("分叉阶段不应调用模型")


def _stamp(events: list[LogEvent]) -> list[LogEvent]:
    log = InMemoryLog()
    return [log.append(event) for event in events]


def _two_turns() -> list[LogEvent]:
    """两轮各带一次工具往返的健康日志（手工构造，便于精确控制分叉点）。

    顺序与真实循环一致：``add_user_message()`` 在 ``run_agent()`` **之前**调用，
    所以是 ``user_message`` → ``turn_started`` → … → ``turn_finished``。
    """
    events: list[LogEvent] = []
    for turn, call_id, text in (("t1", "c1", "第一轮答"), ("t2", "c2", "第二轮答")):
        events.append(UserMessageEvent(agent_id="root", message=Message.user(f"{turn} 问")))
        events.append(TurnStartedEvent(agent_id="root", turn_id=turn))
        call = ToolCallBlock(id=call_id, name="read_file", arguments_raw='{"path": "a.py"}')
        events.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("好的", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        events.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id=call_id, content="x = 1"),
            )
        )
        events.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant(text), finish_reason="stop"
            )
        )
        events.append(
            TurnFinishedEvent(agent_id="root", turn_id=turn, finish_reason="stop")
        )
    return _stamp(events)


def _write_session(tmp_path: Path, events: list[LogEvent]) -> Any:
    """建一个会话并写入事件，返回 SessionInfo。"""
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


def _spec(info: Any) -> AgentSpec:
    return AgentSpec(
        name="root", model=info.model, boundary=Boundary(workspace=info.workspace)
    )


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# ForkPoint：解析分叉点
# --------------------------------------------------------------------------- #


class TestForkPointResolution:
    def test_at_seq_keeps_events_up_to_seq(self) -> None:
        events = _two_turns()
        point = ForkPoint.at_seq(3)
        prefix = point.resolve(events)
        assert [e.seq for e in prefix] == [1, 2, 3]

    def test_before_first_user_message_is_empty(self) -> None:
        """``--fork-at 1``：第一次提问之前分叉，新会话不含第一次任务的任何事件。"""
        events = _two_turns()
        assert ForkPoint.before_user_message(1).resolve(events) == ()

    def test_before_second_user_message_cuts_first_turn(self) -> None:
        events = _two_turns()
        prefix = ForkPoint.before_user_message(2).resolve(events)
        # 第一轮完整保留（第一问 → turn_finished），第二轮一条不留。
        assert [e.seq for e in prefix] == [1, 2, 3, 4, 5, 6]
        assert all(
            not (isinstance(e, UserMessageEvent) and e.message.text == "t2 问")
            for e in prefix
        )
        assert validate_log(prefix) == []

    def test_cut_leaves_a_clean_prefix(self) -> None:
        """按用户消息切出的前缀必须干净：能直接继续对话。"""
        events = _two_turns()
        prefix = ForkPoint.before_user_message(2).resolve(events)
        assert not any(isinstance(e, TurnStartedEvent) and e.turn_id == "t2" for e in prefix)
        assert validate_log(prefix) == [], "前缀必须干净，能直接继续对话"

    def test_empty_point_resolves_to_nothing(self) -> None:
        assert ForkPoint().resolve(_two_turns()) == ()

    def test_describe_is_human_readable(self) -> None:
        assert "seq<=3" in ForkPoint.at_seq(3).describe()
        assert "第 2 条用户消息之前" in ForkPoint.before_user_message(2).describe()
        assert ForkPoint().describe() == "空历史"


class TestForkPointBounds:
    def test_seq_beyond_max_raises_with_actual_max(self) -> None:
        events = _two_turns()
        max_seq = events[-1].seq
        with pytest.raises(ForkError) as exc_info:
            ForkPoint.at_seq(max_seq + 1).resolve(events)
        assert str(max_seq) in str(exc_info.value)
        assert "越界" in str(exc_info.value)

    def test_user_message_index_beyond_count_raises(self) -> None:
        events = _two_turns()
        with pytest.raises(ForkError) as exc_info:
            ForkPoint.before_user_message(3).resolve(events)
        assert "只有 2 条用户消息" in str(exc_info.value)

    def test_empty_log_with_any_point_raises(self) -> None:
        with pytest.raises(ForkError, match="越界"):
            ForkPoint.at_seq(1).resolve([])

    def test_negative_seq_rejected_at_construction(self) -> None:
        with pytest.raises(ForkError, match="不能为负"):
            ForkPoint(up_to_seq=-1)

    def test_user_message_index_must_start_at_one(self) -> None:
        with pytest.raises(ForkError, match="从 1 起"):
            ForkPoint(user_message_index=0)

    def test_both_locators_rejected(self) -> None:
        with pytest.raises(ForkError, match="二选一"):
            ForkPoint(up_to_seq=1, user_message_index=1)


# --------------------------------------------------------------------------- #
# ForkView：只读视图
# --------------------------------------------------------------------------- #


class TestForkViewIsReadOnly:
    def test_append_raises_not_implemented(self) -> None:
        view = ForkView(_two_turns())
        with pytest.raises(NotImplementedError, match="只读"):
            view.append(UserMessageEvent(agent_id="root", message=Message.user("x")))

    def test_append_error_mentions_fork_agent(self) -> None:
        view = ForkView(_two_turns())
        with pytest.raises(NotImplementedError) as exc_info:
            view.append(UserMessageEvent(agent_id="root", message=Message.user("x")))
        assert "fork_agent" in str(exc_info.value)

    def test_read_side_matches_prefix(self) -> None:
        events = _two_turns()
        view = ForkView(events, up_to_seq=3)
        assert [e.seq for e in view.all_events()] == [1, 2, 3]
        assert len(view) == 3
        assert view.events_for("root") == view.all_events()
        assert view.events_for("nobody") == ()

    def test_view_does_not_mutate_source_events(self) -> None:
        events = _two_turns()
        before = list(events)
        ForkView(events, up_to_seq=2)
        assert events == before

    def test_up_to_seq_beyond_max_raises(self) -> None:
        events = _two_turns()
        with pytest.raises(ForkError, match="越界"):
            ForkView(events, up_to_seq=events[-1].seq + 1)


# --------------------------------------------------------------------------- #
# 核心验收：投影等价 + 原日志不动
# --------------------------------------------------------------------------- #


class TestForkProjectionEquivalence:
    def test_forked_projection_equals_truncated_original(self, tmp_path: Path) -> None:
        """分叉后的投影与"在原日志上截断到该点"逐字段相同。"""
        events = _two_turns()
        info = _write_session(tmp_path, events)
        spec = _spec(info)
        tools = create_builtin_registry()
        tool_specs = tools.specs()
        point = ForkPoint.before_user_message(2)

        with fork_agent(
            info, point, model=_NullModel(), tools=tools, spec=spec
        ) as agent:
            forked = DefaultContextAssembler().assemble(
                agent.log, "root", spec, tool_specs
            )

        # 参照：直接在原事件上截断再投影。
        expected = DefaultContextAssembler().assemble(
            ForkView(point.resolve(events)), "root", spec, tool_specs
        )

        assert forked == expected
        assert forked.messages == expected.messages
        assert forked.system == expected.system
        assert forked.cache_key == expected.cache_key

    def test_forked_projection_drops_everything_after_point(self, tmp_path: Path) -> None:
        events = _two_turns()
        info = _write_session(tmp_path, events)
        spec = _spec(info)
        tools = create_builtin_registry()
        with fork_agent(
            info, ForkPoint.before_user_message(2), model=_NullModel(), tools=tools, spec=spec
        ) as agent:
            request = DefaultContextAssembler().assemble(
                agent.log, "root", spec, tools.specs()
            )
        texts = [message.text for message in request.messages]
        assert "t1 问" in texts
        assert "t2 问" not in texts
        assert "第二轮答" not in texts


class TestForkDoesNotTouchOriginal:
    def test_original_log_bytes_unchanged(self, tmp_path: Path) -> None:
        """分叉写入不修改原日志文件（内容哈希断言）。"""
        info = _write_session(tmp_path, _two_turns())
        before = _hash(info.events_path)

        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        try:
            forked.agent.add_user_message("新分支上的提问")
        finally:
            forked.close()

        assert _hash(info.events_path) == before, "原日志必须一字不动"

    def test_original_still_readable_and_unchanged_after_fork(self, tmp_path: Path) -> None:
        events = _two_turns()
        info = _write_session(tmp_path, events)
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        forked.close()

        with FileSessionLog(info.events_path, create=False) as reopened:
            assert reopened.all_events() == tuple(events)

    def test_source_with_half_line_is_not_repaired(self, tmp_path: Path) -> None:
        """源日志有尾部半行时，分叉**不能**顺手修它——分叉只是读，没被授权改。

        ``FileSessionLog`` 打开即修复半行（会截断文件），所以分叉必须走只读路径。
        """
        info = _write_session(tmp_path, _two_turns())
        with info.events_path.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "mess')
        before = _hash(info.events_path)
        size_before = info.events_path.stat().st_size

        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        try:
            assert forked.copied_events > 0
            assert any("残行" in item for item in forked.warnings), "半行必须留痕"
        finally:
            forked.close()

        assert _hash(info.events_path) == before, "源日志必须一字不动（含半行）"
        assert info.events_path.stat().st_size == size_before

    def test_fork_writes_to_new_session_directory(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        try:
            assert forked.session is not None
            assert forked.session.session_id != info.session_id
            assert forked.session.path != info.path
            assert forked.session_id == forked.session.session_id
        finally:
            forked.close()


# --------------------------------------------------------------------------- #
# 不干净的分叉点被拒绝
# --------------------------------------------------------------------------- #


class TestUncleanForkPointRejected:
    def test_cut_inside_turn_is_rejected(self, tmp_path: Path) -> None:
        """截断在 turn 中间会留下悬空 tool_call_id，必须拒绝。"""
        events = _two_turns()
        info = _write_session(tmp_path, events)
        # 真实形态下 seq=4 是第一轮的工具调用提议，seq=5 才是它的结果。
        with pytest.raises(ForkError) as exc_info:
            fork_agent(
                info,
                ForkPoint.at_seq(4),
                model=_NullModel(),
                tools=create_builtin_registry(),
            )
        message = str(exc_info.value)
        assert "不干净" in message
        assert "悬空 tool_call_id" in message
        assert "before_user_message" in message

    def test_rejected_fork_leaves_no_session_directory(self, tmp_path: Path) -> None:
        """校验发生在建目录之前：失败不留半成品会话。"""
        info = _write_session(tmp_path, _two_turns())
        state_root = info.path.parent
        before = sorted(p.name for p in state_root.iterdir())
        with pytest.raises(ForkError):
            fork_agent(
                info,
                ForkPoint.at_seq(4),
                model=_NullModel(),
                tools=create_builtin_registry(),
            )
        assert sorted(p.name for p in state_root.iterdir()) == before

    def test_cut_at_turn_boundary_is_accepted(self, tmp_path: Path) -> None:
        """落在 turn 边界（turn_finished 之后）可以分叉。"""
        info = _write_session(tmp_path, _two_turns())
        forked = fork_agent(
            info,
            ForkPoint.at_seq(6),  # 第一轮 turn_finished
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        try:
            assert forked.copied_events == 6
        finally:
            forked.close()


# --------------------------------------------------------------------------- #
# 新会话可再恢复、可再分叉
# --------------------------------------------------------------------------- #


class TestViewModeCannotAppend:
    def test_view_mode_rejects_new_events(self, tmp_path: Path) -> None:
        """只读视图上继续对话必须报错，而不是静默丢数据。"""
        info = _write_session(tmp_path, _two_turns())
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
            new_session=False,
        )
        with pytest.raises(NotImplementedError, match="只读"):
            forked.agent.add_user_message("视图上继续")


class TestForkedSessionIsFirstClass:
    def test_forked_session_can_be_restored(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        assert forked.session is not None
        new_info = forked.session
        forked.close()

        restored = restore_agent(new_info, model=_NullModel(), tools=create_builtin_registry())
        try:
            assert len(restored.agent.log.all_events()) == 6
            assert restored.session_id == new_info.session_id
        finally:
            restored.close()

    def test_forked_session_can_be_forked_again(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        first = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        assert first.session is not None
        first_info = first.session
        first.close()

        second = fork_agent(
            first_info,
            ForkPoint.before_user_message(1),
            model=_NullModel(),
            tools=create_builtin_registry(),
        )
        try:
            assert second.copied_events == 0, "从空历史分叉"
            assert second.session is not None
            assert second.session.session_id != first_info.session_id
        finally:
            second.close()

    def test_forked_events_equal_source_prefix(self, tmp_path: Path) -> None:
        events = _two_turns()
        info = _write_session(tmp_path, events)
        point = ForkPoint.before_user_message(2)
        forked = fork_agent(
            info, point, model=_NullModel(), tools=create_builtin_registry()
        )
        try:
            copied = forked.agent.log.all_events()
            expected = point.resolve(events)
            assert [e.to_dict() for e in copied] == [e.to_dict() for e in expected]
        finally:
            forked.close()


# --------------------------------------------------------------------------- #
# 只读视图模式（new_session=False）
# --------------------------------------------------------------------------- #


class TestViewModeDoesNotPersist:
    def test_view_mode_returns_no_session(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
            new_session=False,
        )
        assert forked.session is None
        assert forked.session_id is None
        assert isinstance(forked.agent.log, ForkView)
        forked.close()  # 无操作

    def test_view_mode_creates_no_directory(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        state_root = info.path.parent
        before = sorted(p.name for p in state_root.iterdir())
        fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
            new_session=False,
        ).close()
        assert sorted(p.name for p in state_root.iterdir()) == before

    def test_view_mode_projection_matches_persisted_fork(self, tmp_path: Path) -> None:
        info = _write_session(tmp_path, _two_turns())
        spec = _spec(info)
        tools = create_builtin_registry()
        point = ForkPoint.before_user_message(2)

        view_fork = fork_agent(
            info, point, model=_NullModel(), tools=tools, spec=spec, new_session=False
        )
        disk_fork = fork_agent(info, point, model=_NullModel(), tools=tools, spec=spec)
        try:
            a = DefaultContextAssembler().assemble(
                view_fork.agent.log, "root", spec, tools.specs()
            )
            b = DefaultContextAssembler().assemble(
                disk_fork.agent.log, "root", spec, tools.specs()
            )
            assert a == b
        finally:
            disk_fork.close()


# --------------------------------------------------------------------------- #
# 端到端：真实跑一轮 → 分叉 → 新分支继续
# --------------------------------------------------------------------------- #


class TestForkEndToEnd:
    async def test_real_loop_log_forks_at_second_user_message(self, tmp_path: Path) -> None:
        """真实跑两轮 → 从第 2 条用户消息分叉 → 新分支保留完整第一轮、不含第二轮。

        这条用例锁死"夹具与真实循环一致"：真实日志里 ``add_user_message()``
        在 ``run_agent()`` 之前调用，所以用户消息写在本轮 ``turn_started`` 之前。
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n", encoding="utf-8")
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ]
                },
                {"text": "第一轮答"},
                {"text": "第二轮答"},
            ]
        )
        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=workspace)
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=spec,
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                agent.add_user_message("第一问")
                await run_agent(agent)
                agent.add_user_message("第二问")
                await run_agent(agent)
                log.close()

        before = _hash(info.events_path)
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
            spec=spec,
        )
        try:
            assert _hash(info.events_path) == before, "原日志一字不动"
            events = forked.agent.log.all_events()
            texts = [e.message.text for e in events if isinstance(e, UserMessageEvent)]
            assert texts == ["第一问"], "只保留第一轮的用户消息"
            assert validate_log(events) == [], "分叉出的前缀必须干净"
            assert any(
                isinstance(e, ToolResultEvent) and "牛奶" in e.result.content for e in events
            ), "第一轮的工具结果必须保留"
        finally:
            forked.close()

    async def test_fork_from_first_user_message_is_empty(self, tmp_path: Path) -> None:
        """``--fork-at 1``：新会话不含第一次任务之后的任何事件。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n", encoding="utf-8")
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ]
                },
                {"text": "第一轮答"},
            ]
        )
        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=workspace)
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=spec,
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                agent.add_user_message("第一问")
                await run_agent(agent)
                log.close()

        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=_NullModel(),
            tools=create_builtin_registry(),
            spec=spec,
        )
        try:
            assert forked.copied_events == 0
            assert forked.agent.log.all_events() == ()
        finally:
            forked.close()


class TestForkedStepCount:
    def test_forked_handle_preserves_prefix_step_count(self, tmp_path: Path) -> None:
        """分叉后的 handle.step 与 snapshot().step 反映前缀里的历史助手步数。"""
        info = _write_session(tmp_path, _two_turns())
        # 第一轮有 2 条 AssistantMessageEvent（工具调用 + 最终回答）
        with fork_agent(
            info,
            ForkPoint.before_user_message(2),
            model=_NullModel(),
            tools=create_builtin_registry(),
        ) as agent:
            assert agent.step == 2
            assert agent.snapshot().step == 2
