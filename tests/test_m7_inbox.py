"""M7-6 inbox 与消息：转向、子返回与血缘补齐。

验收点（step-06 施工单）：

* 转向消息插进**当前这一轮**（不是等下一轮），且不破坏 ``tool_call_id`` 配对；
* 子智能体的返回进父的 inbox，父能看到但不进子的上下文；
* ``loop.py`` ≤ 291 行（余量 4 行，一条用例守着）；
* 标记 / 清扫 / 活锁事件带上正确的 ``parent_id``，``validate_log`` 的血缘不变量仍过；
* 取消与 steering 的竞态有一格（取消优先，不吞掉取消）；
* 恢复 / 分叉回归；零回归；``basedpyright`` 0/0。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import (
    AgentHandle,
    drain_steering,
    has_pending,
    maybe_compact,
    run_agent,
)
from meteor.cancel import CancelToken
from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.log import InMemoryLog
from meteor.context.marks import mark_context
from meteor.context.recovery import validate_log
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import Tool, ToolContext, ToolRegistry
from meteor.tools.context_control import make_mark_context_tool, make_sweep_context_tool
from meteor.types import (
    AssistantMessageEvent,
    Boundary,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    HarnessMessageEvent,
    InboxMessage,
    Message,
    SweepRequestedEvent,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


def _raw_messages(provider: ScriptedProvider, agent_id: str) -> list[str]:
    """该 agent 收到的每次请求里全部消息的可见文本（含工具结果）。"""
    out: list[str] = []
    for item in provider.requests.get(agent_id, []):
        for message in item.request.messages:
            out.append(message.text)
            for block in message.tool_results:
                out.append(block.content)
    return out


# --------------------------------------------------------------------------- #
# AgentHandle.inbox / drain_steering
# --------------------------------------------------------------------------- #


class TestInboxAndDrain:
    def test_steer_appends_to_inbox_and_rejects_empty(self, tmp_path: Path) -> None:
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        message = agent.steer("换个方向")
        assert message == InboxMessage(kind="steering", text="换个方向")
        assert list(agent.inbox) == [message]
        with pytest.raises(ValueError, match="不能为空"):
            agent.steer("   ")

    def test_drain_steering_records_user_message_and_delivers_child_return(
        self, tmp_path: Path
    ) -> None:
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.steer("用户转向")
        agent.deliver_child_return("child-a", "child result text")

        inserted = drain_steering(agent)

        assert not agent.inbox
        assert [type(e) for e in inserted] == [UserMessageEvent, HarnessMessageEvent]
        user_event = inserted[0]
        assert isinstance(user_event, UserMessageEvent)
        assert user_event.agent_id == "root"
        assert user_event.parent_id is None
        assert user_event.message.text == "用户转向"
        harness = inserted[1]
        assert isinstance(harness, HarnessMessageEvent)
        assert harness.agent_id == "root"
        assert "child-a" in harness.message.text
        assert "child result text" in harness.message.text

    def test_drain_steering_is_fifo_and_idempotent(self, tmp_path: Path) -> None:
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.steer("第一条")
        agent.steer("第二条")
        first = drain_steering(agent)
        assert [e.message.text for e in first if isinstance(e, UserMessageEvent)] == [
            "第一条",
            "第二条",
        ]
        assert drain_steering(agent) == ()
        assert len(agent.log.events_for("root")) == 2

    def test_child_return_only_projects_into_parent_context(self, tmp_path: Path) -> None:
        """子返回落成父的事件（HarnessMessageEvent），不会进子的上下文。"""
        log = InMemoryLog()
        provider = ScriptedProvider({})
        root = build_agent(provider, agent_id="root", workspace=tmp_path, logs=log)
        child = build_agent(
            provider, agent_id="child", parent_id="root", workspace=tmp_path, logs=log
        )
        child.add_user_message("子在跑")

        root.deliver_child_return("child", "CHILD_RESULT_TEXT")
        drain_steering(root)

        root_projection = DefaultContextAssembler().assemble(
            log, "root", root.spec, ()
        )
        child_projection = DefaultContextAssembler().assemble(
            log, "child", child.spec, ()
        )
        assert any("CHILD_RESULT_TEXT" in m.text for m in root_projection.messages)
        assert not any("CHILD_RESULT_TEXT" in m.text for m in child_projection.messages)

    def test_drain_skips_duplicate_child_return_already_in_delegate_result(
        self, tmp_path: Path
    ) -> None:
        """子返回已经是 delegate 工具结果时不重复插 HarnessMessageEvent。"""
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.add_user_message("任务")
        agent.record(
            ToolResultEvent(
                agent_id="root",
                name="delegate",
                result=ToolResultBlock(tool_call_id="c-d", content="result:\n子结论"),
            )
        )
        agent.deliver_child_return("child", "result:\n子结论")
        inserted = drain_steering(agent)
        assert inserted == ()
        assert not agent.inbox

    def test_drain_matches_delegate_result_by_child_id_when_text_truncated(
        self, tmp_path: Path
    ) -> None:
        """工具结果被截断时文本不一致，但 metadata 的 child_id 仍能认出是同一份返回。"""
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.add_user_message("任务")
        agent.record(
            ToolResultEvent(
                agent_id="root",
                name="delegate",
                result=ToolResultBlock(
                    tool_call_id="c-d",
                    content="result:\n子结论…[已截断]",
                    metadata={"child_id": "child-x"},
                ),
            )
        )
        agent.deliver_child_return("child-x", "result:\n子结论\n\nevidence:\n- （无）")
        inserted = drain_steering(agent)
        assert inserted == ()
        assert not agent.inbox

    def test_has_pending_ignores_duplicate_child_return(self, tmp_path: Path) -> None:
        """只剩已重复的子返回时 has_pending 为假——循环不必为此再请求模型。"""
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.record(
            ToolResultEvent(
                agent_id="root",
                name="delegate",
                result=ToolResultBlock(
                    tool_call_id="c-d",
                    content="result:\n子结论",
                    metadata={"child_id": "child-x"},
                ),
            )
        )
        agent.deliver_child_return("child-x", "result:\n子结论")
        assert has_pending(agent) is False
        agent.steer("真转向")
        assert has_pending(agent) is True

    def test_drain_does_not_consume_when_cancelled(self, tmp_path: Path) -> None:
        """取消优先：已取消的令牌下不消费 inbox、不写入转向消息。"""
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.steer("取消之后的转向")
        agent.deliver_child_return("child", "子返回")
        agent.cancel.cancel("用户取消")

        assert drain_steering(agent) == ()
        assert len(agent.inbox) == 2, "取消时不应吞掉 inbox 里的消息"
        assert not agent.log.events_for("root")

    def test_maybe_compact_skips_assembler_without_hook(self, tmp_path: Path) -> None:
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.assembler = DefaultContextAssembler()  # type: ignore[assignment]
        assert maybe_compact(agent) is False


# --------------------------------------------------------------------------- #
# 真实 run_agent：转向插进当前这一轮
# --------------------------------------------------------------------------- #


class TestSteeringEndToEnd:
    async def test_steering_is_inserted_into_current_turn_not_next_turn(
        self, tmp_path: Path
    ) -> None:
        """模型调工具期间用户转向：转向消息进入当前轮的下一次请求，且只开一个 turn。"""
        captured: list[AgentHandle] = []

        async def steer_tool_fn(args: dict[str, Any], ctx: ToolContext) -> Any:
            assert ctx.agent is not None
            captured.append(ctx.agent)
            ctx.agent.steer("改成先查 b.txt")
            return __import__("meteor.tools.base", fromlist=["ToolResult"]).ToolResult(
                content="已收到转向"
            )

        steer_tool = Tool(
            name="steer_me",
            description="测试用：执行时把一条转向放进收件箱",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            execute=steer_tool_fn,
        )
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-1",
                                    "name": "steer_me",
                                    "arguments": {},
                                }
                            ]
                        },
                        {"text": "按转向完成了。"},
                    ]
                )
            }
        )
        tools = ToolRegistry((steer_tool,))
        agent = build_agent(
            provider, agent_id="root", workspace=tmp_path, tools=tools, max_steps=5
        )
        agent.add_user_message("原本的任务")

        result = await run_agent(agent, turn_id="t1")

        assert result.text == "按转向完成了。"
        assert result.turn_id == "t1"
        assert result.steps == 2, "转向后在同一轮里再请求一次模型"
        assert len(captured) == 1 and captured[0] is agent

        events = agent.log.events_for("root")
        starts = [e for e in events if isinstance(e, TurnStartedEvent)]
        finishes = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert len(starts) == 1 and len(finishes) == 1, "转向不能另开一轮"
        user_events = [e for e in events if isinstance(e, UserMessageEvent)]
        assert [e.message.text for e in user_events] == ["原本的任务", "改成先查 b.txt"]
        # 转向消息出现在第一轮工具结果之后（同轮内），且在第二次请求里出现
        tool_result_seq = next(e.seq for e in events if isinstance(e, ToolResultEvent))
        steer_seq = next(
            e.seq for e in user_events if e.message.text == "改成先查 b.txt"
        )
        assert steer_seq > tool_result_seq
        assert any("改成先查 b.txt" in text for text in _raw_messages(provider, "root"))
        assert validate_log(agent.log.all_events()) == []

    async def test_steering_does_not_break_tool_call_id_pairing(self, tmp_path: Path) -> None:
        """一批并行工具调用期间插入转向：结果仍按原序配对，没有悬空 id。"""

        async def steer_tool_fn(args: dict[str, Any], ctx: ToolContext) -> Any:
            assert ctx.agent is not None
            ctx.agent.steer("并行期间插一句")
            return __import__("meteor.tools.base", fromlist=["ToolResult"]).ToolResult(
                content="ok"
            )

        steer_tool = Tool(
            name="steer_me",
            description="测试用",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            execute=steer_tool_fn,
        )
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {"id": "c-a", "name": "steer_me", "arguments": {}},
                                {"id": "c-b", "name": "steer_me", "arguments": {}},
                            ]
                        },
                        {"text": "完成"},
                    ]
                )
            }
        )
        agent = build_agent(
            provider,
            agent_id="root",
            workspace=tmp_path,
            tools=ToolRegistry((steer_tool,)),
            max_steps=5,
        )
        agent.add_user_message("并行任务")

        result = await run_agent(agent, turn_id="t1")

        assert result.text == "完成"
        events = agent.log.events_for("root")
        results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [e.result.tool_call_id for e in results] == ["c-a", "c-b"]
        assert validate_log(agent.log.all_events()) == []
        # 两条转向在工具结果之后、下一次助手消息之前
        steer_seq = min(
            e.seq
            for e in events
            if isinstance(e, UserMessageEvent) and e.message.text == "并行期间插一句"
        )
        second_assistant_seq = sorted(
            e.seq for e in events if isinstance(e, AssistantMessageEvent)
        )[1]
        assert max(e.seq for e in results) < steer_seq < second_assistant_seq

    async def test_steering_after_model_stops_continues_same_turn(
        self, tmp_path: Path
    ) -> None:
        """模型已说完但 inbox 里有转向：不结束本轮，先落转向再请求模型。"""
        inner = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"text": "第一段回答"},
                        {"text": "看到转向后的回答"},
                    ]
                )
            }
        )
        holder: dict[str, AgentHandle] = {}

        class _SteerAfterFirstReply:
            """第一次回复返回前把一条转向排进智能体 inbox（模拟"模型刚说完，用户插话"）。"""

            async def stream(self, request: Any, cancel: Any) -> AsyncIterator[Any]:
                async for event in inner.stream(request, cancel):
                    yield event
                if "root" in holder and "等等，还有这一句" not in "\n".join(
                    _raw_messages(inner, "root")
                ):
                    holder["root"].steer("等等，还有这一句")

        provider = _SteerAfterFirstReply()
        agent = build_agent(
            provider,
            agent_id="root",
            workspace=tmp_path,
            max_steps=5,
        )
        holder["root"] = agent
        agent.add_user_message("第一问")

        result = await run_agent(agent, turn_id="t1")

        assert result.text == "看到转向后的回答"
        assert result.steps == 2
        events = agent.log.events_for("root")
        users = [e for e in events if isinstance(e, UserMessageEvent)]
        assert [e.message.text for e in users] == ["第一问", "等等，还有这一句"]
        assert len([e for e in events if isinstance(e, TurnStartedEvent)]) == 1
        assert len([e for e in events if isinstance(e, TurnFinishedEvent)]) == 1
        assert any(
            "等等，还有这一句" in text for text in _raw_messages(inner, "root")
        )
        assert validate_log(agent.log.all_events()) == []

    async def test_cancel_wins_over_queued_steering_mid_turn(self, tmp_path: Path) -> None:
        """工具执行期间排队转向后又取消：取消优先，不吞掉取消，也不再请求模型。"""

        async def steer_and_cancel(args: dict[str, Any], ctx: ToolContext) -> Any:
            assert ctx.agent is not None
            ctx.agent.steer("来不及的转向")
            ctx.agent.cancel.cancel("用户按下 Ctrl-C")
            return __import__("meteor.tools.base", fromlist=["ToolResult"]).ToolResult(
                content="ok"
            )

        tool = Tool(
            name="steer_and_cancel",
            description="测试用",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            execute=steer_and_cancel,
        )
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-1",
                                    "name": "steer_and_cancel",
                                    "arguments": {},
                                }
                            ]
                        },
                        {"text": "不应该再请求模型"},
                    ]
                )
            }
        )
        agent = build_agent(
            provider,
            agent_id="root",
            workspace=tmp_path,
            tools=ToolRegistry((tool,)),
            max_steps=5,
        )
        agent.add_user_message("任务")

        result = await run_agent(agent, turn_id="t1")

        assert result.cancelled
        assert result.finish_reason == "cancelled"
        assert provider.step_count("root") == 1, "取消后不得再发模型请求"
        texts = [
            e.message.text
            for e in agent.log.events_for("root")
            if isinstance(e, UserMessageEvent)
        ]
        assert "来不及的转向" not in texts, "取消优先：转向不应被落账"
        assert validate_log(agent.log.all_events()) == []

    async def test_child_return_delivered_into_parent_inbox_mid_turn(self, tmp_path: Path) -> None:
        """子智能体的返回排进父 inbox：父的后续请求能看到它，子上下文不受影响。"""

        async def enqueue_child_return(args: dict[str, Any], ctx: ToolContext) -> Any:
            assert ctx.agent is not None
            ctx.agent.deliver_child_return("child-x", "CHILD_RETURN_XYZ")
            return __import__("meteor.tools.base", fromlist=["ToolResult"]).ToolResult(
                content="ok"
            )

        tool = Tool(
            name="enqueue_return",
            description="测试用",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            execute=enqueue_child_return,
        )
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {"id": "c-1", "name": "enqueue_return", "arguments": {}}
                            ]
                        },
                        {"text": "父看到子返回了"},
                    ]
                )
            }
        )
        agent = build_agent(
            provider,
            agent_id="root",
            workspace=tmp_path,
            tools=ToolRegistry((tool,)),
            max_steps=5,
        )
        agent.add_user_message("任务")

        result = await run_agent(agent, turn_id="t1")

        assert result.text == "父看到子返回了"
        assert not agent.inbox
        harness = [
            e for e in agent.log.events_for("root") if isinstance(e, HarnessMessageEvent)
        ]
        assert len(harness) == 1
        assert "CHILD_RETURN_XYZ" in harness[0].message.text
        assert any("CHILD_RETURN_XYZ" in text for text in _raw_messages(provider, "root"))
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 血缘补齐：标记 / 清扫 / 活锁事件带正确 parent_id
# --------------------------------------------------------------------------- #


def _seed_child_log(tmp_path: Path) -> tuple[InMemoryLog, Path]:
    """造一份子智能体的日志：重复读同一路径 → 可被规则标记 / 清扫 / 触发活锁。

    子的 turn 嵌在父的 turn 内（M7-9 不变量 8）：父的 ``t0`` 在这里打开，
    使用方写完子的事件后用 ``_close_parent_turn`` 收尾。
    """
    log = InMemoryLog()
    a_py = tmp_path / "a.py"
    log.append(TurnStartedEvent(agent_id="root", turn_id="t0"))
    log.append(UserMessageEvent(agent_id="child", parent_id="root", message=Message.user("子任务")))
    log.append(TurnStartedEvent(agent_id="child", parent_id="root", turn_id="t1"))
    big = "内容" * 3000
    log.append(
        AssistantMessageEvent(
            agent_id="child",
            parent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id="c1", name="read_file", arguments_raw="{}"),)
            ),
            finish_reason="tool_calls",
        )
    )
    log.append(
        ToolResultEvent(
            agent_id="child",
            parent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id="c1", content=big, metadata={"path": a_py}
            ),
        )
    )
    log.append(
        AssistantMessageEvent(
            agent_id="child",
            parent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id="c2", name="read_file", arguments_raw="{}"),)
            ),
            finish_reason="tool_calls",
        )
    )
    log.append(
        ToolResultEvent(
            agent_id="child",
            parent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id="c2", content="新内容", metadata={"path": a_py}
            ),
        )
    )
    for index in range(12):
        log.append(
            AssistantMessageEvent(
                agent_id="child",
                parent_id="root",
                message=Message.assistant(
                    "",
                    tool_calls=(
                        ToolCallBlock(id=f"n{index}", name="read_file", arguments_raw="{}"),
                    ),
                ),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id=f"n{index}",
                    content="小内容" * 10,
                    metadata={"path": tmp_path / f"x{index}.py"},
                ),
            )
        )
    log.append(TurnFinishedEvent(agent_id="child", parent_id="root", turn_id="t1", finish_reason="stop"))
    return log, a_py


def _close_parent_turn(log: InMemoryLog) -> None:
    """收尾 ``_seed_child_log`` 打开的父 turn——子的 turn 必须完整嵌在父 turn 内。"""
    log.append(TurnFinishedEvent(agent_id="root", turn_id="t0", finish_reason="stop"))


class TestLineageParentId:
    def test_mark_context_accepts_parent_id_and_defaults_none(self, tmp_path: Path) -> None:
        log = InMemoryLog()
        a_py = tmp_path / "a.py"
        for call_id in ("c1", "c2"):
            log.append(
                ToolResultEvent(
                    agent_id="child",
                    parent_id="root",
                    name="read_file",
                    result=ToolResultBlock(
                        tool_call_id=call_id,
                        content=f"v{call_id}",
                        metadata={"path": a_py},
                    ),
                )
            )

        root_marks = mark_context(log, "child")  # 旧调用：不传 parent_id
        assert len(root_marks) == 1
        assert root_marks[0].parent_id is None

        log2 = InMemoryLog()
        for call_id in ("c1", "c2"):
            log2.append(
                ToolResultEvent(
                    agent_id="child",
                    parent_id="root",
                    name="read_file",
                    result=ToolResultBlock(
                        tool_call_id=call_id,
                        content=f"v{call_id}",
                        metadata={"path": a_py},
                    ),
                )
            )
        marks = mark_context(log2, "child", parent_id="root")
        assert len(marks) == 1
        assert marks[0].parent_id == "root"

    def test_compacting_assembler_propagates_parent_id_to_mark_sweep_and_pause(
        self, tmp_path: Path
    ) -> None:
        log, a_py = _seed_child_log(tmp_path)
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )

        assembler.compact_if_needed(log, "child")

        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert marks, "前提：应产生标记"
        assert all(m.parent_id == "root" for m in marks), "标记事件要带父指针"

        # 触发清扫：继续追加请求让租金达到买断价
        for index in range(20):
            log.append(
                AssistantMessageEvent(
                    agent_id="child",
                    parent_id="root",
                    message=Message.assistant(
                        "",
                        tool_calls=(
                            ToolCallBlock(id=f"m{index}", name="read_file", arguments_raw="{}"),
                        ),
                    ),
                    finish_reason="tool_calls",
                )
            )
            log.append(
                ToolResultEvent(
                    agent_id="child",
                    parent_id="root",
                    name="read_file",
                    result=ToolResultBlock(
                        tool_call_id=f"m{index}",
                        content="更小的内容",
                        metadata={"path": tmp_path / f"y{index}.py"},
                    ),
                )
            )
        assembler.compact_if_needed(log, "child")
        summaries = [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)]
        assert summaries, "前提：应发生清扫"
        assert all(s.parent_id == "root" for s in summaries), "清扫摘要要带父指针"

        # 活锁：清扫后重读被清掉的路径 → HarnessMessage + CompactionPausedEvent 都带父指针
        log.append(
            AssistantMessageEvent(
                agent_id="child",
                parent_id="root",
                message=Message.assistant(
                    "", tool_calls=(ToolCallBlock(id="r1", name="read_file", arguments_raw="{}"),)
                ),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id="r1", content="重读", metadata={"path": a_py}
                ),
            )
        )
        assembler.compact_if_needed(log, "child")
        pauses = [e for e in log.all_events() if isinstance(e, CompactionPausedEvent)]
        assert pauses, "前提：应命中活锁"
        assert all(p.parent_id == "root" for p in pauses), "活锁暂停事件要带父指针"
        notices = [
            e
            for e in log.all_events()
            if isinstance(e, HarnessMessageEvent) and e.parent_id == "root"
        ]
        assert notices, "活锁提示也要带父指针"
        _close_parent_turn(log)
        assert validate_log(log.all_events()) == [], "血缘不变量仍要通过"

    def test_assembler_derive_parent_id_from_events_when_not_passed(
        self, tmp_path: Path
    ) -> None:
        log, _a_py = _seed_child_log(tmp_path)
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )
        # assemble() 接口不传 parent_id：从子智能体事件的血缘里取
        agent = build_agent(
            ScriptedProvider({}), agent_id="child", parent_id="root", workspace=tmp_path, logs=log
        )
        assembler.assemble(log, "child", agent.spec, ())
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert marks and all(m.parent_id == "root" for m in marks)

    def test_tool_events_carry_context_parent_id(self, tmp_path: Path) -> None:
        log = InMemoryLog()
        log.append(
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="c0", content="内容"),
            )
        )

        def resolve(tool_call_id: str) -> int | None:
            for event in log.all_events():
                if (
                    isinstance(event, ToolResultEvent)
                    and event.result.tool_call_id == tool_call_id
                ):
                    return event.seq
            return None

        ctx = ToolContext(
            agent_id="child",
            parent_id="root",
            workspace=tmp_path,
            cancel=CancelToken(),
            boundary=Boundary(workspace=tmp_path),
            record=log.append,
            resolve_result_seq=resolve,
        )
        from meteor.tools.pipeline import execute_tool_call

        import asyncio

        async def run() -> None:
            await execute_tool_call(
                ToolCallBlock(
                    id="c-mark",
                    name="mark_context",
                    arguments_raw='{"tool_call_id": "c0", "reason": "用完了"}',
                ),
                ToolRegistry((make_mark_context_tool(),)),
                ctx,
            )
            await execute_tool_call(
                ToolCallBlock(
                    id="c-sweep",
                    name="sweep_context",
                    arguments_raw='{"tool_call_ids": ["c0"], "reason": "清掉"}',
                ),
                ToolRegistry((make_sweep_context_tool(),)),
                ctx,
            )

        asyncio.run(run())
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        requests = [e for e in log.all_events() if isinstance(e, SweepRequestedEvent)]
        assert marks and marks[0].parent_id == "root"
        assert requests and requests[0].parent_id == "root"

    def test_root_events_parent_id_stays_none(self, tmp_path: Path) -> None:
        log = InMemoryLog()
        a_py = tmp_path / "a.py"
        for call_id in ("c1", "c2"):
            log.append(
                ToolResultEvent(
                    agent_id="root",
                    name="read_file",
                    result=ToolResultBlock(
                        tool_call_id=call_id,
                        content=f"v{call_id}",
                        metadata={"path": a_py},
                    ),
                )
            )
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )
        assembler.compact_if_needed(log, "root")
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert marks and all(m.parent_id is None for m in marks)


# --------------------------------------------------------------------------- #
# 取消与 steering 竞态（直接调 drain_steering）
# --------------------------------------------------------------------------- #


class TestCancelVsSteering:
    def test_cancel_before_drain_wins(self, tmp_path: Path) -> None:
        agent = build_agent(ScriptedProvider({}), workspace=tmp_path)
        agent.steer("转向")
        agent.cancel.cancel("取消原因")
        assert drain_steering(agent) == ()
        assert len(agent.inbox) == 1

    async def test_cancel_before_run_does_not_drain_steering(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({"root": parse_replies([{"text": "不会执行"}])})
        agent = build_agent(provider, agent_id="root", workspace=tmp_path, max_steps=5)
        agent.steer("来不及的转向")
        agent.cancel.cancel("用户取消")

        result = await run_agent(agent, turn_id="t1")

        assert result.cancelled
        assert result.finish_reason == "cancelled"
        assert provider.step_count("root") == 0
        assert validate_log(agent.log.all_events()) == []


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归
# --------------------------------------------------------------------------- #


class TestRecoveryAndForkRegression:
    async def test_session_with_steering_restores_and_forks(self, tmp_path: Path) -> None:
        from meteor.agent import fork_agent, restore_agent
        from meteor.app.session_wiring import start_new_session
        from meteor.context import ForkPoint
        from meteor.types import AgentSpec, Budget

        ws = tmp_path / "ws"
        ws.mkdir()
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"text": "第一答"},
                        {"text": "转向后的答"},
                    ]
                )
            }
        )
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=__import__("meteor.tools", fromlist=["create_builtin_registry"]).create_builtin_registry(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=ws),
                budget=Budget(max_steps=10),
            ),
            state_dir=tmp_path / "state",
        )
        info = startup.info
        try:
            startup.agent.add_user_message("第一问")
            startup.agent.steer("插进当前轮的转向")
            result = await run_agent(startup.agent, turn_id="t1")
            assert result.text == "第一答"
        finally:
            startup.close()

        restored_provider = ScriptedProvider({"root": parse_replies([{"text": "恢复后答"}])})
        restored = restore_agent(
            info,
            model=restored_provider,
            tools=__import__("meteor.tools", fromlist=["create_builtin_registry"]).create_builtin_registry(),
        )
        try:
            restored.agent.add_user_message("恢复的问题")
            restored_result = await run_agent(restored.agent, turn_id="t2")
        finally:
            restored.close()
        assert restored_result.text == "恢复后答"

        fork_provider = ScriptedProvider({"root": parse_replies([{"text": "分叉后答"}])})
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=fork_provider,
            tools=__import__("meteor.tools", fromlist=["create_builtin_registry"]).create_builtin_registry(),
        )
        try:
            forked.agent.add_user_message("分支问题")
            forked_result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()
        assert forked_result.text == "分叉后答"


# --------------------------------------------------------------------------- #
# 守卫
# --------------------------------------------------------------------------- #


class TestLoopGuard:
    def test_loop_file_stays_within_291_lines(self) -> None:
        lines = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 300
        assert len(lines) < 291, f"loop.py 当前 {len(lines)} 行——M7 循环余量只有 4 行"

    def test_loop_calls_drain_steering_once(self) -> None:
        source = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8")
        assert source.count("drain_steering(agent)") == 1
        for forbidden in ("inbox.popleft", "maybe_compact", "deliver_child_return"):
            assert forbidden not in source, f"loop.py 不应出现详细 steering 逻辑：{forbidden}"

    def test_steering_lives_in_steering_module(self) -> None:
        source = Path("src/meteor/agent/steering.py").read_text(encoding="utf-8")
        assert "def drain_steering" in source
        assert "def maybe_compact" in source
