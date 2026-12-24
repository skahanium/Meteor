"""核心循环 run_agent 的完整端到端测试（全部基于 FakeModel 零成本验证）。"""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, EventStream, run_agent
from meteor.cancel import CancelToken
from meteor.model import ChatCompletionsProvider, ModelHTTPError
from meteor.testing.capture import compute_prefix_match, render
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies, parse_script
from meteor.tools import Tool, ToolContext, ToolRegistry, ToolResult, create_builtin_registry
from meteor.types import (
    AgentCancelledEvent,
    AgentEvent,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    BudgetExhaustedEvent,
    ErrorEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolCallStartedEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)


def make_agent(
    tmp_path: Path,
    model: ChatCompletionsProvider,
    *,
    tools: ToolRegistry | None = None,
    allowed_tools: tuple[str, ...] | None = None,
    max_steps: int = 30,
    max_tokens: int | None = None,
    cancel: CancelToken | None = None,
    events: EventStream | None = None,
) -> AgentHandle:
    spec = AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=tmp_path),
        allowed_tools=allowed_tools,
        budget=Budget(max_steps=max_steps, max_tokens=max_tokens),
    )
    return AgentHandle(
        id="root",
        spec=spec,
        model=model,
        tools=tools if tools is not None else create_builtin_registry(),
        events=events if events is not None else EventStream(),
        cancel=cancel if cancel is not None else CancelToken(),
    )


class TestPrincipleOneAndDiscipline:
    def test_loop_file_stays_within_300_lines(self) -> None:
        """原则 1 硬约束：核心循环必须控制在 300 行以内、一屏可读。"""
        lines = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 300, f"loop.py 当前 {len(lines)} 行，超过原则 1 的 300 行上限"

    def test_agent_layer_does_not_import_app_or_testing(self) -> None:
        forbidden = ("meteor.app", "meteor.testing")
        for path in sorted(Path("src/meteor/agent").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden), f"{path} 导入了 {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden), f"{path} 导入了 {node.module}"


class TestBasicAndMultiStepLoop:
    async def test_single_turn_streaming_events_and_snapshot(self, tmp_path: Path) -> None:
        script = parse_replies([{"reasoning": "先想一下。", "text": "你好，我是 Meteor。"}])
        seen: list[AgentEvent] = []

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                agent.events.add_listener(seen.append)
                agent.add_user_message("打个招呼")

                async with agent.events.subscribe() as queue:
                    result = await run_agent(agent, turn_id="t-1")
                    agent.events.close()
                    queued: list[AgentEvent] = []
                    while (item := await queue.get()) is not None:
                        queued.append(item)

        assert result.turn_id == "t-1"
        assert result.text == "你好，我是 Meteor。"
        assert result.finish_reason == "stop"
        assert result.steps == 1
        assert result.cancelled is False
        assert result.usage.prompt_tokens > 0

        assert any(isinstance(e, TurnStartedEvent) for e in seen)
        assert any(isinstance(e, ReasoningDeltaEvent) for e in seen)
        assert any(isinstance(e, TextDeltaEvent) for e in seen)
        assert any(isinstance(e, AssistantMessageEvent) for e in seen)
        assert any(isinstance(e, TurnFinishedEvent) for e in seen)
        assert len(queued) > 0

        snap = agent.snapshot()
        assert snap.status == "completed"
        assert snap.step == 1
        assert snap.usage == result.usage
        assert snap.active_tool_calls == ()

    async def test_multi_step_read_file_and_bash_keeps_prefix_stable(self, tmp_path: Path) -> None:
        """真实跑通 bash + read_file 多步闭环，并用 M0 X 光片验证前缀稳定与缓存命中率上升。"""
        (tmp_path / "notes.md").write_text("牛奶\n鸡蛋\n咖啡豆\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "reasoning": "先看工作区里有哪些文件。",
                    "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "ls -1"}}],
                },
                {
                    "reasoning": "看到 notes.md，用 read_file 读它。",
                    "tool_calls": [
                        {"id": "c2", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ],
                },
                {
                    "reasoning": "拿到三行内容了，汇总回答。",
                    "text": "目录里有 notes.md，内容是牛奶、鸡蛋、咖啡豆。",
                },
            ]
        )

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                agent.add_user_message("看看目录里有什么，再读一下 notes.md。")
                result = await run_agent(agent)
            captures = list(fake.captures)

        assert result.steps == 3
        assert result.finish_reason == "stop"
        assert "咖啡豆" in result.text
        assert len(captures) == 3

        # X 光前缀校验：请求 #2 和 #3 必须逐字复用前一次请求前缀（只追加，不改写）
        m2 = compute_prefix_match(captures[1].request, captures[0].request)
        m3 = compute_prefix_match(captures[2].request, captures[1].request)
        assert m2.invalidated is False
        assert m2.matched_messages == len(captures[0].request["messages"])
        assert m3.invalidated is False
        assert m3.matched_messages == len(captures[1].request["messages"])

        # 同 turn 内第 2、3 次请求携带了上一步的 reasoning_content
        assert captures[1].request["messages"][2]["reasoning_content"] == "先看工作区里有哪些文件。"
        assert "notes.md" in captures[1].request["messages"][3]["content"]
        assert "牛奶" in captures[2].request["messages"][5]["content"]

        # 假模型按前缀模拟的缓存命中逐步上升
        c1_cached = captures[0].usage["prompt_tokens_details"]["cached_tokens"]
        c2_cached = captures[1].usage["prompt_tokens_details"]["cached_tokens"]
        c3_cached = captures[2].usage["prompt_tokens_details"]["cached_tokens"]
        assert c1_cached == 0 < c2_cached < c3_cached
        assert "缓存命中" in render(captures)

    async def test_multi_turn_strips_past_turn_reasoning_on_wire(self, tmp_path: Path) -> None:
        """进入第二轮用户提问时，发往模型的旧 turn 消息中不再携带 reasoning_content。"""
        script = parse_replies(
            [
                {"reasoning": "第一轮内部思考", "text": "第一轮回复"},
                {"reasoning": "第二轮内部思考", "text": "第二轮回复"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                agent.add_user_message("第一问")
                r1 = await run_agent(agent)
                assert r1.text == "第一轮回复"

                agent.add_user_message("第二问")
                r2 = await run_agent(agent)
                assert r2.text == "第二轮回复"
            captures = list(fake.captures)

        req2_messages = captures[1].request["messages"]
        past_assistant = req2_messages[2]
        assert past_assistant["role"] == "assistant"
        assert past_assistant["content"] == "第一轮回复"
        assert "reasoning_content" not in past_assistant

    async def test_parallel_tool_execution_and_deterministic_result_order(
        self, tmp_path: Path
    ) -> None:
        """同一回复中的多个工具并行执行，但结果严格按原 tool_calls 顺序记账。"""

        async def slow_tool(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            delay = float(args["delay"])
            await asyncio.sleep(delay)
            return ToolResult(content=f"done:{args['label']}")

        registry = ToolRegistry(
            (
                Tool(
                    name="slow",
                    description="sleep",
                    parameters={
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "delay": {"type": "number"},
                        },
                        "required": ["label", "delay"],
                    },
                    execute=slow_tool,
                ),
            )
        )
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "first", "name": "slow", "arguments": {"label": "A", "delay": 0.12}},
                        {"id": "second", "name": "slow", "arguments": {"label": "B", "delay": 0.02}},
                    ]
                },
                {"text": "全部完成"},
            ]
        )

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, tools=registry)
                agent.add_user_message("并行跑两个工具")
                started = time.monotonic()
                result = await run_agent(agent)
                elapsed = time.monotonic() - started

        assert result.text == "全部完成"
        # 两个工具并行执行（约 0.12s），不是串行累加
        assert elapsed < 0.28
        # 尽管 second 先完成，但日志落账顺序必须保持 first → second
        tool_events = [e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)]
        assert [e.result.tool_call_id for e in tool_events] == ["first", "second"]
        assert [e.result.content for e in tool_events] == ["done:A", "done:B"]


class TestProtectionAndLimits:
    async def test_truncated_tool_calls_never_execute_and_model_recovers(
        self, tmp_path: Path
    ) -> None:
        """截断保护：finish_reason=length 时整批工具绝不执行，但配对记账后模型可恢复。"""
        marker = tmp_path / "should_not_exist.txt"
        executed = False

        async def dangerous(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            nonlocal executed
            executed = True
            marker.write_text("boom", encoding="utf-8")
            return ToolResult(content="ok")

        registry = ToolRegistry(
            (Tool("bash", "bash", {"type": "object"}, dangerous),)
        )
        script = parse_script(
            [
                {"type": "fault", "fault": "truncated"},
                {"text": "刚才被截断了，我已恢复并直接回答。"},
            ]
        )

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, tools=registry)
                agent.add_user_message("执行任务")
                result = await run_agent(agent)

        assert executed is False
        assert not marker.exists()
        assert result.steps == 2
        assert result.text == "刚才被截断了，我已恢复并直接回答。"

        tool_results = [e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)]
        assert len(tool_results) == 1
        assert tool_results[0].result.tool_call_id == "call_truncated"
        assert tool_results[0].result.is_error is True
        assert "截断" in tool_results[0].result.content

    async def test_allowed_tools_narrows_visible_specs_and_execution(self, tmp_path: Path) -> None:
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo x"}}]},
                {"text": "看来不能用 bash。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, allowed_tools=("read_file",))
                agent.add_user_message("只读任务")
                result = await run_agent(agent)
            captures = list(fake.captures)

        assert result.text == "看来不能用 bash。"
        sent_tools = [t["function"]["name"] for t in captures[0].request["tools"]]
        assert sent_tools == ["read_file"]
        tool_results = [e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)]
        assert tool_results[0].result.is_error is True
        assert "未知工具" in tool_results[0].result.content

    async def test_budget_max_steps_stops_loop_cleanly(self, tmp_path: Path) -> None:
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo 1"}}]},
                {"tool_calls": [{"id": "c2", "name": "bash", "arguments": {"command": "echo 2"}}]},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, max_steps=1)
                agent.add_user_message("一直跑")
                result = await run_agent(agent)

        assert result.steps == 1
        assert result.finish_reason == "max_steps"
        assert result.cancelled is False

    async def test_model_http_error_records_error_event_and_raises(self, tmp_path: Path) -> None:
        script = parse_script([{"type": "fault", "fault": "http_error", "status": 500}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                agent.add_user_message("触发 500")
                with pytest.raises(ModelHTTPError):
                    await run_agent(agent)

        assert agent.status == "error"
        events = agent.log.events_for("root")
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert len(errors) == 1
        assert errors[0].code == "ModelHTTPError"
        assert len(finished) == 1
        assert finished[0].finish_reason == "error"


class TestCancellationInvariants:
    async def test_cancel_mid_stream_leaves_no_partial_assistant_message_and_allows_next_turn(
        self, tmp_path: Path
    ) -> None:
        """流式中途取消：不写半截回复；重置取消令牌后下一轮无缝继续。"""
        script = parse_replies(
            [
                {"text": "这是一段很长很长的流式回复，将在中途被取消。" * 4},
                {"text": "重新开始后的正常回答。"},
            ]
        )
        token = CancelToken()

        with FakeModel(script, chunk_delay=0.02) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, cancel=token)

                def cancel_on_second_delta(event: AgentEvent) -> None:
                    if isinstance(event, TextDeltaEvent):
                        token.cancel("用户取消流式输出")

                unsubscribe = agent.events.add_listener(cancel_on_second_delta)
                agent.add_user_message("先随便说说")
                r1 = await run_agent(agent)
                unsubscribe()

                assert r1.cancelled is True
                assert r1.finish_reason == "cancelled"
                assert agent.status == "cancelled"
                # 日志里绝没有半截 AssistantMessageEvent
                assert not any(
                    isinstance(e, AssistantMessageEvent) for e in agent.log.events_for("root")
                )
                assert any(isinstance(e, AgentCancelledEvent) for e in agent.log.events_for("root"))

                # 换上新令牌，继续下一轮对话
                agent.cancel = CancelToken()
                agent.add_user_message("现在回答真正的问题")
                r2 = await run_agent(agent)

        assert r2.cancelled is False
        assert r2.text == "重新开始后的正常回答。"

    async def test_cancel_mid_tool_execution_pairs_every_tool_call_id_and_allows_next_turn(
        self, tmp_path: Path
    ) -> None:
        """工具执行中途取消：补齐所有未完成 tool_call_id，绝不留悬空调用，后续对话完全合法。"""
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c_fast", "name": "bash", "arguments": {"command": "echo fast"}},
                        {
                            "id": "c_slow",
                            "name": "bash",
                            "arguments": {"command": "sleep 30", "timeout": 10},
                        },
                    ]
                },
                {"text": "明白，上次工具取消了，我们继续。"},
            ]
        )
        token = CancelToken()

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, cancel=token)

                started_calls: list[str] = []

                def on_event(event: AgentEvent) -> None:
                    if isinstance(event, ToolCallStartedEvent):
                        started_calls.append(event.tool_call_id)

                agent.events.add_listener(on_event)
                agent.add_user_message("跑一个慢命令")

                run_task = asyncio.create_task(run_agent(agent))
                # 等慢工具确实开始跑起来再取消
                await asyncio.sleep(0.08)
                assert set(started_calls) == {"c_fast", "c_slow"}
                token.cancel("Ctrl-C")
                r1 = await asyncio.wait_for(run_task, timeout=2.0)

                assert r1.cancelled is True
                assert agent.status == "cancelled"
                assert agent.active_tool_calls == ()

                # 核心不变量：两个 tool_call_id 全部都有配对的 ToolResultEvent
                tool_results = [
                    e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)
                ]
                assert [e.result.tool_call_id for e in tool_results] == ["c_fast", "c_slow"]
                assert tool_results[1].result.is_error is True
                assert "已取消" in tool_results[1].result.content

                # 换上新令牌继续下一轮，验证发往模型的历史里每个 tool_call 都有 tool 结果配对
                agent.cancel = CancelToken()
                agent.add_user_message("继续吧")
                r2 = await run_agent(agent)
            captures = list(fake.captures)

        assert r2.cancelled is False
        assert r2.text == "明白，上次工具取消了，我们继续。"
        req2_msgs = captures[1].request["messages"]
        tool_msg_ids = [m["tool_call_id"] for m in req2_msgs if m["role"] == "tool"]
        assert tool_msg_ids == ["c_fast", "c_slow"]


    async def test_budget_max_tokens_stops_loop(self, tmp_path: Path) -> None:
        """M5-6：``max_tokens`` 语义从「每轮」改为「会话累计」（从日志投影）。

        单步就把会话累计推过上限时**立即停止**（不再等下一轮才发现），
        并记一条 ``BudgetExhaustedEvent``；未执行的工具按配对补齐错误结果。
        """
        script = parse_replies(
            [
                {
                    "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo 1"}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
                },
                {"text": "不应执行到这一步"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, max_tokens=100)
                agent.add_user_message("测试 token 预算")
                result = await run_agent(agent)

        assert result.steps == 1
        assert result.finish_reason == "max_tokens"
        assert result.usage.total_tokens == 110
        exhausted = [
            e for e in agent.log.events_for("root") if isinstance(e, BudgetExhaustedEvent)
        ]
        assert len(exhausted) == 1
        assert (exhausted[0].limit, exhausted[0].used, exhausted[0].limit_value) == (
            "max_tokens",
            110,
            100,
        )

    async def test_external_task_cancel_mid_tool_still_pairs_tool_call_ids(
        self, tmp_path: Path
    ) -> None:
        """外部直接 task.cancel() 中断工具执行时，也必须补齐 tool_call_id 与 TurnFinishedEvent。"""
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c_ext", "name": "bash", "arguments": {"command": "sleep 30", "timeout": 10}}
                    ]
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                agent.add_user_message("跑慢命令")
                task = asyncio.create_task(run_agent(agent))
                await asyncio.sleep(0.08)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2.0)

        events = agent.log.events_for("root")
        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert [e.result.tool_call_id for e in tool_results] == ["c_ext"]
        assert tool_results[0].result.is_error is True
        assert len(finished) == 1
        assert finished[0].finish_reason == "cancelled"
