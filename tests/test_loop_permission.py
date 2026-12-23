"""M3-3 端到端：判定失效时**会话继续**（最高验收标准 1 的循环层验证）。

管道层的断言在 ``test_pipeline_fail_closed.py``；这里验证的是循环层的三件事：
（a）这一轮正常收尾（``TurnFinishedEvent`` 存在、``RunResult`` 不是 error）；
（b）``tool_call_id`` 零悬空——``validate_log`` 干净；
（c）模型**看到了可读的拒绝说明**（用 M0 的抓包确认），而不是一句空白或异常。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.context.recovery import validate_log
from meteor.model import ChatCompletionsProvider
from meteor.permission import AccessRequest, Decision, PermissionEngine, RuleSet
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    PermissionDecisionEvent,
    ToolResultEvent,
    TurnFinishedEvent,
)


class BoomEngine:
    def decide(self, request: AccessRequest) -> Decision:
        raise RuntimeError("判定器炸了")


class GarbageEngine:
    def decide(self, request: AccessRequest) -> Any:
        return {"verdict": "allow"}  # 看起来像放行，但格式不对


def make_agent(
    tmp_path: Path,
    provider: ChatCompletionsProvider,
    *,
    tools: ToolRegistry,
    engine: Any,
) -> AgentHandle:
    spec = AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=tmp_path),
        budget=Budget(max_steps=10),
    )
    return AgentHandle(
        id="root", spec=spec, model=provider, tools=tools, engine=engine
    )


def counting_registry(executed: list[str]) -> ToolRegistry:
    async def run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        executed.append(str(args.get("path", "?")))
        return ToolResult(content="EXECUTED")

    return ToolRegistry(
        (
            Tool(
                name="probe",
                description="探针",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                execute=run,
                access=ToolAccess(action="read", path_args=("path",)),
            ),
        )
    )


TOOL_SCRIPT = [
    {"tool_calls": [{"id": "c1", "name": "probe", "arguments": {"path": "a.py"}}]},
    {"text": "我看到拒绝了，直接回答。"},
]


class TestLoopSurvivesBrokenEngine:
    @pytest.mark.parametrize("engine", [BoomEngine(), GarbageEngine()], ids=["抛异常", "返回垃圾"])
    async def test_turn_finishes_and_no_dangling_tool_call(
        self, tmp_path: Path, engine: Any
    ) -> None:
        executed: list[str] = []
        script = parse_replies(TOOL_SCRIPT)
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(
                    tmp_path, provider, tools=counting_registry(executed), engine=engine
                )
                agent.add_user_message("读 a.py")
                result = await run_agent(agent)

        assert executed == [], "判定失效时工具绝不能被执行"
        assert result.finish_reason != "error"
        assert result.text == "我看到拒绝了，直接回答。"

        events = agent.log.events_for("root")
        # 会话正常收尾
        assert any(isinstance(e, TurnFinishedEvent) for e in events)
        # 零悬空 tool_call_id
        assert validate_log(agent.log.all_events()) == []
        # 结果按原序配对记账
        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [e.result.tool_call_id for e in tool_results] == ["c1"]
        assert tool_results[0].result.is_error is True
        # 日志里有 verdict=error
        decisions = [e for e in events if isinstance(e, PermissionDecisionEvent)]
        assert len(decisions) == 1
        assert decisions[0].verdict == "error"

    async def test_model_sees_readable_rejection(self, tmp_path: Path) -> None:
        """模型必须看到可读说明 + "这不是你的错"，否则它会原地重试浪费轮数。"""
        script = parse_replies(TOOL_SCRIPT)
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(
                    tmp_path, provider, tools=counting_registry([]), engine=BoomEngine()
                )
                agent.add_user_message("读 a.py")
                await run_agent(agent)
                second_request = fake.captures[1].request

        tool_messages = [m for m in second_request["messages"] if m.get("role") == "tool"]
        assert tool_messages, "模型应该收到工具结果"
        content = tool_messages[0]["content"]
        assert "操作未执行" in content
        assert "这不是你的错" in content


class TestLoopWithRealEngine:
    async def test_workspace_operation_runs_with_zero_ask(self, tmp_path: Path) -> None:
        """边界内零打扰（最高验收标准 2）——真实判定器 + 真实循环。"""
        executed: list[str] = []
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "probe", "arguments": {"path": str(tmp_path / "a.py")}}
                    ]
                },
                {"text": "读完了。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(
                    tmp_path, provider, tools=counting_registry(executed), engine=engine
                )
                agent.add_user_message("读 a.py")
                result = await run_agent(agent)

        assert executed == [str(tmp_path / "a.py")]
        assert result.text == "读完了。"
        decisions = [
            e for e in agent.log.events_for("root") if isinstance(e, PermissionDecisionEvent)
        ]
        assert [d.verdict for d in decisions] == ["allow"]

    async def test_outside_path_is_denied_and_turn_continues(self, tmp_path: Path) -> None:
        """越界被拒 → 工具没执行 → 会话照常收尾、模型被告知。"""
        executed: list[str] = []
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "probe", "arguments": {"path": "/etc/hosts"}}]},
                {"text": "越界了，我换个做法。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(
                    tmp_path, provider, tools=counting_registry(executed), engine=engine
                )
                agent.add_user_message("读 /etc/hosts")
                result = await run_agent(agent)

        assert executed == []
        assert result.text == "越界了，我换个做法。"
        assert validate_log(agent.log.all_events()) == []
        decisions = [
            e for e in agent.log.events_for("root") if isinstance(e, PermissionDecisionEvent)
        ]
        assert decisions[0].verdict == "ask"  # 无审批者时按拒绝处理
        assert decisions[0].targets == ("/private/etc/hosts",) or decisions[0].targets == (
            "/etc/hosts",
        )

    async def test_mixed_batch_one_denied_two_allowed(self, tmp_path: Path) -> None:
        """一批 3 个工具：越界的被拒，边界内的照常执行，按原序记账。"""
        executed: list[str] = []

        async def run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            executed.append(str(args["path"]))
            return ToolResult(content=f"read:{args['path']}")

        registry = ToolRegistry(
            (
                Tool(
                    name="probe",
                    description="探针",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                    execute=run,
                    access=ToolAccess(action="read", path_args=("path",)),
                ),
            )
        )
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "probe", "arguments": {"path": str(tmp_path / "a.py")}},
                        {"id": "c2", "name": "probe", "arguments": {"path": "/etc/hosts"}},
                        {"id": "c3", "name": "probe", "arguments": {"path": str(tmp_path / "b.py")}},
                    ]
                },
                {"text": "部分完成。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider, tools=registry, engine=engine)
                agent.add_user_message("读三个文件")
                result = await run_agent(agent)

        assert result.text == "部分完成。"
        assert sorted(executed) == sorted([str(tmp_path / "a.py"), str(tmp_path / "b.py")])
        results = [
            e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)
        ]
        assert [r.result.tool_call_id for r in results] == ["c1", "c2", "c3"]
        assert [r.result.is_error for r in results] == [False, True, False]
        assert validate_log(agent.log.all_events()) == []


class TestNoEngineIsUnwired:
    async def test_engine_none_keeps_m1_behavior(self, tmp_path: Path) -> None:
        """``engine is None``（判定未接线）时行为与 M1 完全一致——零回归。"""
        executed: list[str] = []
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "probe", "arguments": {"path": "a.py"}}]},
                {"text": "好了。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(
                    tmp_path, provider, tools=counting_registry(executed), engine=None
                )
                agent.add_user_message("读 a.py")
                result = await run_agent(agent)

        assert executed == ["a.py"]
        assert result.text == "好了。"
        assert not any(
            isinstance(e, PermissionDecisionEvent) for e in agent.log.events_for("root")
        )
