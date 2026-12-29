"""M2-4 恢复：读日志 → 重建句柄 → 投影校验。

最高验收标准是**恢复后投影等价**：多轮多工具会话落盘后由新进程读回，
投影出的 ``ModelRequest`` 与原进程逐字段相同。这条成立，
"日志是唯一事实来源"（ADR-0008）才不是一句口号。

其余用例覆盖 ``validate_log`` 能检出的每一类问题（各有独立用例）、
恢复后可继续对话且 ``seq`` 续接，以及恢复失败的三条路径。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, RecoveryError, restore_agent, run_agent
from meteor.context import FileSessionLog, InMemoryLog, validate_log
from meteor.context.assembler import DefaultContextAssembler
from meteor.model import ChatCompletionsProvider
from meteor.session import new_session
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpawnedEvent,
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

# --------------------------------------------------------------------------- #
# 手工事件构造（校验器是纯函数，不需要跑循环就能测）
# --------------------------------------------------------------------------- #


def _turn(turn_id: str = "t1", agent_id: str = "root") -> list[LogEvent]:
    return [
        TurnStartedEvent(agent_id=agent_id, turn_id=turn_id),
        UserMessageEvent(agent_id=agent_id, message=Message.user("读 a.py")),
    ]


def _close(turn_id: str = "t1", agent_id: str = "root") -> LogEvent:
    return TurnFinishedEvent(agent_id=agent_id, turn_id=turn_id, finish_reason="stop")


def _tool_roundtrip(call_id: str = "c1", agent_id: str = "root") -> list[LogEvent]:
    """一条完整的工具往返：提议 + 结果。"""
    call = ToolCallBlock(id=call_id, name="read_file", arguments_raw='{"path": "a.py"}')
    return [
        AssistantMessageEvent(
            agent_id=agent_id,
            message=Message.assistant("好的", tool_calls=(call,)),
            finish_reason="tool_calls",
        ),
        ToolResultEvent(
            agent_id=agent_id,
            name="read_file",
            result=ToolResultBlock(tool_call_id=call_id, content="x = 1"),
        ),
    ]


def _healthy() -> list[LogEvent]:
    """一份健康的多轮多工具日志。"""
    events: list[LogEvent] = []
    events.extend(_turn("t1"))
    events.extend(_tool_roundtrip("c1"))
    events.append(
        AssistantMessageEvent(
            agent_id="root", message=Message.assistant("读完了"), finish_reason="stop"
        )
    )
    events.append(_close("t1"))
    events.extend(_turn("t2"))
    events.extend(_tool_roundtrip("c2"))
    events.append(
        AssistantMessageEvent(
            agent_id="root", message=Message.assistant("又读完了"), finish_reason="stop"
        )
    )
    events.append(_close("t2"))
    return events


def _session(tmp_path: Path, *, model: str = "deepseek-chat") -> Any:
    """建一个会话：工作区与状态目录是**同级兄弟**。

    状态目录必须落在工作区之外——M2-3 的 ``_ensure_outside_workspace`` 会拒绝
    落在工作区之内的会话目录（宪法层硬约束）。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return new_session(
        model=model, workspace=workspace, state_dir=tmp_path / "state"
    )


def _stamp(events: list[LogEvent]) -> list[LogEvent]:
    """按日志规则分配 seq（模拟 append 后的结果）。"""
    log = InMemoryLog()
    return [log.append(event) for event in events]


# --------------------------------------------------------------------------- #
# validate_log：健康日志
# --------------------------------------------------------------------------- #


class TestValidateLogAcceptsHealthyLog:
    def test_healthy_log_reports_no_problems(self) -> None:
        assert validate_log(_stamp(_healthy())) == []

    def test_empty_log_reports_no_problems(self) -> None:
        """空日志（刚建会话还没说话）不是错误。"""
        assert validate_log([]) == []

    def test_healthy_multi_agent_log_passes(self) -> None:
        """子智能体的事件与父智能体交错时，血缘与配对仍然自洽。"""
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        events.append(
            AgentSpawnedEvent(agent_id="root", child_id="child", depth=1, max_depth=2)
        )
        child_turn = [
            TurnStartedEvent(agent_id="child", parent_id="root", turn_id="ct1"),
            UserMessageEvent(agent_id="child", parent_id="root", message=Message.user("子任务")),
            AssistantMessageEvent(
                agent_id="child", parent_id="root", message=Message.assistant("子回复"),
                finish_reason="stop",
            ),
            TurnFinishedEvent(
                agent_id="child", parent_id="root", turn_id="ct1", finish_reason="stop"
            ),
        ]
        events.extend(child_turn)
        events.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("汇总"), finish_reason="stop"
            )
        )
        events.append(_close("t1"))
        assert validate_log(_stamp(events)) == []


# --------------------------------------------------------------------------- #
# validate_log：seq 断号
# --------------------------------------------------------------------------- #


class TestValidateLogDetectsSeqGaps:
    def test_gap_is_reported_with_expected_and_actual(self) -> None:
        events = _stamp(_healthy())
        # 丢掉中间一条（模拟被手工删除）：seq 3 缺失，后续全部错位。
        broken = events[:2] + events[3:]
        problems = validate_log(broken)
        assert problems, "seq 断号必须被发现"
        assert any("seq 不连续" in item for item in problems)
        assert any("期望 3" in item for item in problems)

    def test_seq_not_starting_at_one_is_reported(self) -> None:
        events = _stamp(_healthy())
        broken = events[1:]
        problems = validate_log(broken)
        assert any("seq 不连续" in item and "期望 1" in item for item in problems)

    def test_duplicate_seq_is_reported(self) -> None:
        events = _stamp(_healthy())
        broken = list(events)
        broken.insert(2, broken[1])  # 同一条出现两次 → 序号 2 重复、后续错位
        problems = validate_log(broken)
        assert any("seq 不连续" in item for item in problems)


# --------------------------------------------------------------------------- #
# validate_log：悬空 tool_call_id
# --------------------------------------------------------------------------- #


class TestValidateLogDetectsDanglingToolCalls:
    def test_proposal_without_result_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw="{}")
        events.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("好的", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        events.append(_close("t1"))
        problems = validate_log(_stamp(events))
        assert len(problems) == 1
        assert "悬空 tool_call_id" in problems[0]
        assert "'c1'" in problems[0]

    def test_result_without_proposal_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        events.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="ghost", content="x"),
            )
        )
        events.append(_close("t1"))
        problems = validate_log(_stamp(events))
        assert any("孤儿工具结果" in item and "'ghost'" in item for item in problems)

    def test_pairing_is_scoped_per_agent(self) -> None:
        """同名 tool_call_id 出现在不同智能体里不算配对——不能跨智能体抵消。"""
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        call = ToolCallBlock(id="same", name="read_file", arguments_raw="{}")
        events.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("好的", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        # 子智能体用同名 id 返回结果：不能替 root 抵消悬空。
        events.append(
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="same", content="x"),
            )
        )
        events.append(_close("t1"))
        problems = validate_log(_stamp(events))
        assert any("悬空 tool_call_id" in item for item in problems)

    def test_duplicate_proposal_of_same_id_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw="{}")
        for _ in range(2):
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
                result=ToolResultBlock(tool_call_id="c1", content="x"),
            )
        )
        events.append(_close("t1"))
        problems = validate_log(_stamp(events))
        assert any("tool_call_id 重复" in item for item in problems)


# --------------------------------------------------------------------------- #
# validate_log：缺 TurnFinishedEvent
# --------------------------------------------------------------------------- #


class TestValidateLogDetectsUnpairedTurns:
    def test_missing_turn_finished_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        events.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("完了"), finish_reason="stop"
            )
        )
        # 没有 TurnFinishedEvent：崩溃常留下这种半轮。
        problems = validate_log(_stamp(events))
        assert len(problems) == 1
        assert "缺少 TurnFinishedEvent" in problems[0]
        assert "'t1'" in problems[0]

    def test_orphan_turn_finished_is_reported(self) -> None:
        events: list[LogEvent] = [_close("t1")]
        problems = validate_log(_stamp(events))
        assert any("孤立的 TurnFinishedEvent" in item for item in problems)

    def test_mismatched_turn_id_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        events.append(_close("t2"))
        problems = validate_log(_stamp(events))
        assert any("turn_id 不匹配" in item for item in problems)

    def test_new_turn_before_previous_closed_is_reported(self) -> None:
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        events.extend(_turn("t2"))
        events.append(_close("t2"))
        problems = validate_log(_stamp(events))
        assert any("turn 未收尾" in item for item in problems)


# --------------------------------------------------------------------------- #
# validate_log：血缘
# --------------------------------------------------------------------------- #


class TestValidateLogDetectsLineageProblems:
    def test_unknown_parent_is_reported(self) -> None:
        events: list[LogEvent] = [
            UserMessageEvent(agent_id="child", parent_id="ghost", message=Message.user("x")),
        ]
        problems = validate_log(_stamp(events))
        assert any("血缘断裂" in item and "'ghost'" in item for item in problems)

    def test_parent_appearing_later_is_reported(self) -> None:
        events: list[LogEvent] = [
            UserMessageEvent(agent_id="child", parent_id="root", message=Message.user("x")),
            UserMessageEvent(agent_id="root", message=Message.user("y")),
        ]
        problems = validate_log(_stamp(events))
        assert any("血缘倒置" in item for item in problems)

    def test_self_parent_is_reported(self) -> None:
        events: list[LogEvent] = [
            UserMessageEvent(agent_id="root", parent_id="root", message=Message.user("x")),
        ]
        problems = validate_log(_stamp(events))
        assert any("血缘自指" in item for item in problems)


# --------------------------------------------------------------------------- #
# validate_log：只报告不抛异常
# --------------------------------------------------------------------------- #


class TestValidateLogNeverRaises:
    def test_reports_all_problems_in_one_pass(self) -> None:
        """多个问题同时存在时一次报全，而不是遇到第一个就停。"""
        events: list[LogEvent] = []
        events.extend(_turn("t1"))
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw="{}")
        events.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("好的", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        events.append(
            UserMessageEvent(agent_id="orphan", parent_id="nowhere", message=Message.user("x"))
        )
        # 同时：悬空 tool_call_id + 缺 TurnFinishedEvent + 血缘断裂。
        problems = validate_log(_stamp(events))
        joined = "\n".join(problems)
        assert "悬空 tool_call_id" in joined
        assert "缺少 TurnFinishedEvent" in joined
        assert "血缘断裂" in joined

    def test_accepts_any_iterable(self) -> None:
        """接受生成器等一次性可迭代对象。"""
        assert validate_log(iter(_stamp(_healthy()))) == []


# --------------------------------------------------------------------------- #
# restore_agent：恢复后投影等价（M2 的最高验收标准）
# --------------------------------------------------------------------------- #


def _multi_turn_script() -> Any:
    """两轮、带工具调用与推理块的剧本（覆盖跨 turn 剥离与同 turn 保留）。"""
    return parse_replies(
        [
            {
                "reasoning": "先读 notes.md。",
                "tool_calls": [
                    {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                ],
            },
            {"reasoning": "读完了，汇总。", "text": "第一轮：牛奶、鸡蛋。"},
            {
                "reasoning": "再读一次。",
                "tool_calls": [
                    {"id": "c2", "name": "read_file", "arguments": {"path": "notes.md"}}
                ],
            },
            {"text": "第二轮：还是牛奶、鸡蛋。"},
        ]
    )


async def _run_two_turns(agent: AgentHandle) -> None:
    agent.add_user_message("第一问：读 notes.md")
    await run_agent(agent)
    agent.add_user_message("第二问：再读一次")
    await run_agent(agent)


class TestRestoreProjectionEquivalence:
    async def test_restored_projection_is_field_identical(self, tmp_path: Path) -> None:
        """多轮多工具会话 → 落盘 → 新进程读回 → 投影逐字段相同。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n鸡蛋\n", encoding="utf-8")
        state_dir = tmp_path / "state"

        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=state_dir
        )
        tool_specs = create_builtin_registry().specs()
        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=workspace)
        )

        with FakeModel(_multi_turn_script()) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=spec,
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                await _run_two_turns(agent)
                # 原进程在"此刻"会投影出的请求——恢复后必须逐字段相同。
                expected = DefaultContextAssembler().assemble(
                    log, "root", spec, tool_specs
                )
                log.close()

        # 新进程：同一个会话目录重新读回。
        restored = restore_agent(
            info,
            model=_NullModel(),
            tools=create_builtin_registry(),
            spec=spec,
        )
        try:
            actual = DefaultContextAssembler().assemble(
                restored.agent.log, "root", spec, tool_specs
            )
        finally:
            restored.close()

        assert actual == expected
        assert actual.messages == expected.messages
        assert actual.system == expected.system
        assert actual.cache_key == expected.cache_key
        # 确认这份投影确实非平凡：多轮、含工具结果、含推理块。
        assert len(actual.messages) >= 6
        assert any(message.tool_results for message in actual.messages)
        assert any(message.reasoning for message in actual.messages)

    async def test_restored_log_equals_original_events(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n", encoding="utf-8")
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )

        with FakeModel(_multi_turn_script()) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=workspace),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                await _run_two_turns(agent)
                original = log.all_events()
                log.close()

        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            assert restored.agent.log.all_events() == original
        finally:
            restored.close()


# --------------------------------------------------------------------------- #
# restore_agent：恢复后可继续对话，seq 续接
# --------------------------------------------------------------------------- #


class TestRestoreContinuesConversation:
    async def test_can_continue_and_seq_continues(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n", encoding="utf-8")
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )

        with FakeModel(_multi_turn_script()) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=workspace),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                await _run_two_turns(agent)
                last_seq = log.all_events()[-1].seq
                log.close()

        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            event = restored.agent.add_user_message("第三问")
            assert event.seq == last_seq + 1, "新事件必须接在已有最大 seq 之后"
            seqs = [e.seq for e in restored.agent.log.all_events()]
            assert seqs == sorted(set(seqs)), "seq 必须唯一且单调"
        finally:
            restored.close()

    async def test_continued_turn_sends_full_history_to_model(self, tmp_path: Path) -> None:
        """恢复后继续对话，模型确实看到完整历史（用假模型抓包验证）。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "notes.md").write_text("牛奶\n鸡蛋\n", encoding="utf-8")
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )

        first = _multi_turn_script()
        with FakeModel(first) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(info.events_path)
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="deepseek-chat",
                        boundary=Boundary(workspace=workspace),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                await _run_two_turns(agent)
                log.close()

        # 新进程恢复，再用假模型跑第三轮。
        third = parse_replies([{"text": "第三轮回答"}])
        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            with FakeModel(third) as fake2:
                async with ChatCompletionsProvider(base_url=fake2.base_url) as provider2:
                    restored.agent.model = provider2
                    restored.agent.add_user_message("第三问：之前读到的是什么？")
                    result = await run_agent(restored.agent)
                    captures = list(fake2.captures)
        finally:
            restored.close()

        assert result.text == "第三轮回答"
        sent = json.dumps(captures[0].request["messages"], ensure_ascii=False)
        assert "第一问" in sent, "恢复后的请求必须带着第一轮的用户输入"
        assert "第二问" in sent, "恢复后的请求必须带着第二轮的用户输入"
        assert "牛奶" in sent, "恢复后的请求必须带着工具结果"


# --------------------------------------------------------------------------- #
# restore_agent：失败路径
# --------------------------------------------------------------------------- #


class TestRestoreFailures:
    def test_missing_events_file_raises(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        with pytest.raises(RecoveryError, match="没有事件日志文件"):
            restore_agent(info, model=_NullModel(), tools=create_builtin_registry())

    def test_unknown_agent_id_raises_with_available_ids(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        log = FileSessionLog(info.events_path)
        for event in _stamp(_healthy()):
            log.append(event)
        log.close()

        with pytest.raises(RecoveryError) as exc_info:
            restore_agent(
                info, model=_NullModel(), tools=create_builtin_registry(), agent_id="nobody"
            )
        assert "nobody" in str(exc_info.value)
        assert "root" in str(exc_info.value)

    def test_strict_mode_rejects_dirty_log(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        log = FileSessionLog(info.events_path)
        for event in _stamp(_healthy()):
            log.append(event)
        log.close()
        # 制造一个悬空 tool_call_id：追加一条有提议无结果的助手消息。
        dirty = FileSessionLog(info.events_path, create=False)
        call = ToolCallBlock(id="dangling", name="read_file", arguments_raw="{}")
        dirty.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("好的", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        dirty.close()

        with pytest.raises(RecoveryError) as exc_info:
            restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        assert exc_info.value.problems
        assert any("悬空 tool_call_id" in item for item in exc_info.value.problems)

    def test_non_strict_mode_restores_dirty_log(self, tmp_path: Path) -> None:
        """strict=False 时照常恢复，把判断权交还调用方。"""
        info = _session(tmp_path)
        log = FileSessionLog(info.events_path)
        for event in _stamp(_healthy()):
            log.append(event)
        log.close()

        restored = restore_agent(
            info, model=_NullModel(), tools=create_builtin_registry(), strict=False
        )
        try:
            assert len(restored.agent.log.all_events()) == len(_healthy())
        finally:
            restored.close()

    def test_format_version_mismatch_is_not_masked_by_non_strict(self, tmp_path: Path) -> None:
        """真损坏（格式版本不匹配）不受 strict 影响——没有"带病继续"的选项。"""
        from meteor.context import LogFormatError

        info = _session(tmp_path)
        info.events_path.write_text(
            json.dumps({"__meteor__": "log_header", "version": 99, "created": "x"}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(LogFormatError):
            restore_agent(
                info, model=_NullModel(), tools=create_builtin_registry(), strict=False
            )


# --------------------------------------------------------------------------- #
# 恢复后的配置
# --------------------------------------------------------------------------- #


class TestRestoredConfiguration:
    def test_spec_defaults_to_session_metadata(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        info = new_session(
            model="deepseek-reasoner", workspace=workspace, state_dir=tmp_path / "state"
        )
        log = FileSessionLog(info.events_path)
        log.close()

        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            assert restored.agent.spec.model == "deepseek-reasoner", "model 必须来自 session.json"
            assert restored.agent.spec.boundary.workspace == workspace.resolve()
        finally:
            restored.close()

    def test_explicit_spec_wins(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        FileSessionLog(info.events_path).close()
        spec = AgentSpec(
            name="root", model="other-model", boundary=Boundary(workspace=tmp_path)
        )
        restored = restore_agent(
            info, model=_NullModel(), tools=create_builtin_registry(), spec=spec
        )
        try:
            assert restored.agent.spec.model == "other-model"
        finally:
            restored.close()


# --------------------------------------------------------------------------- #
# 辅助：恢复不需要真的调模型
# --------------------------------------------------------------------------- #


class _NullModel:
    """恢复阶段不调模型的占位实现（投影只读日志，不碰模型）。"""

    def stream(self, request: Any, cancel: Any) -> Any:  # pragma: no cover - 恢复不调用
        raise AssertionError("恢复阶段不应调用模型")

# --------------------------------------------------------------------------- #
# 自查补的回归用例
# --------------------------------------------------------------------------- #


class TestSessionIdIsNotAgentId:
    def test_session_id_comes_from_session_metadata(self, tmp_path: Path) -> None:
        """``RestoredAgent.session_id`` 必须是会话 id，不是智能体 id。

        多智能体日志里一个会话含多个智能体，两者混用会让 ``--resume`` 找错目录。
        """
        info = _session(tmp_path)
        FileSessionLog(info.events_path).close()
        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            assert restored.session_id == info.session_id
            assert restored.agent_id == "root"
            assert restored.session_id != restored.agent_id
        finally:
            restored.close()


class TestValidateLogAssumesOrderedInput:
    def test_out_of_order_input_is_reported_as_seq_gap(self) -> None:
        """校验假定输入按 ``seq`` 升序：乱序如实报成不连续，而不是替调用方排序。"""
        events = _stamp(_healthy())
        shuffled = [events[0], events[2], events[1], *events[3:]]
        problems = validate_log(shuffled)
        assert any("seq 不连续" in item for item in problems)

    def test_single_missing_event_reports_one_problem_not_a_cascade(self) -> None:
        """丢一条只报一处，不会因为后续全部错位而刷屏。"""
        log = InMemoryLog()
        events = [
            log.append(UserMessageEvent(agent_id="root", message=Message.user(f"m{i}")))
            for i in range(6)
        ]
        problems = validate_log(events[:2] + events[3:])
        assert len(problems) == 1
        assert "期望 3" in problems[0]


class TestTruncatedTailPolicy:
    def _with_half_line(self, tmp_path: Path) -> Any:
        info = _session(tmp_path)
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("完整的一条")))
        log.close()
        # 模拟写一行到一半被杀。
        with info.events_path.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 2, "mess')
        return info

    def test_half_line_is_accepted_by_default(self, tmp_path: Path) -> None:
        """默认接受：半行是崩溃的正常产物（ADR-0017），不算数据损坏。"""
        info = self._with_half_line(tmp_path)
        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            assert len(restored.agent.log.all_events()) == 1
            assert restored.warnings, "丢弃半行必须留痕"
            assert any("半行" in item for item in restored.warnings)
        finally:
            restored.close()

    def test_half_line_can_be_rejected(self, tmp_path: Path) -> None:
        """需要完整历史时传 allow_truncated_tail=False 拒绝恢复。"""
        info = self._with_half_line(tmp_path)
        with pytest.raises(RecoveryError, match="不完整"):
            restore_agent(
                info,
                model=_NullModel(),
                tools=create_builtin_registry(),
                allow_truncated_tail=False,
            )


class TestRestoredHandlePersists:
    def test_new_events_are_written_to_disk(self, tmp_path: Path) -> None:
        """恢复后继续对话，新事件真的落盘（不只是内存镜像）。"""
        info = _session(tmp_path)
        FileSessionLog(info.events_path).close()
        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        try:
            restored.agent.add_user_message("你好")
        finally:
            restored.close()

        lines = info.events_path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 2  # 日志头 + 一条用户消息
        assert json.loads(lines[-1])["type"] == "user_message"

    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        FileSessionLog(info.events_path).close()
        restored = restore_agent(info, model=_NullModel(), tools=create_builtin_registry())
        restored.close()
        restored.close()  # 重复关闭安全

    def test_context_manager_closes_log(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        FileSessionLog(info.events_path).close()
        with restore_agent(info, model=_NullModel(), tools=create_builtin_registry()) as agent:
            assert agent.id == "root"
        # 退出 with 之后日志已关闭：再追加必须报错，而不是静默丢数据。
        with pytest.raises(Exception):
            agent.log.append(UserMessageEvent(agent_id="root", message=Message.user("x")))


class TestRestoredStepCount:
    def test_restored_handle_preserves_historical_step_count(self, tmp_path: Path) -> None:
        """恢复后 handle.step 与 snapshot().step 必须接续历史步数，而不是归零。"""
        info = _session(tmp_path)
        log = FileSessionLog(info.events_path)
        for event in _stamp(_healthy()):
            log.append(event)
        log.close()

        # _healthy() 包含 4 条 AssistantMessageEvent（每轮工具提议 + 最终回答各 2 条）
        with restore_agent(
            info, model=_NullModel(), tools=create_builtin_registry()
        ) as agent:
            assert agent.step == 4
            assert agent.snapshot().step == 4
