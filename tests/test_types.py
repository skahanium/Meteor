"""共享词汇表（meteor.types）的单元测试。"""

from __future__ import annotations

import ast
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from meteor.types import (
    AgentCancelledEvent,
    AgentSnapshot,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    ErrorEvent,
    HarnessMessageEvent,
    Message,
    MessageDone,
    ModelRequest,
    ReasoningBlock,
    ReasoningDelta,
    ReasoningDeltaEvent,
    SystemSection,
    TextBlock,
    TextDelta,
    TextDeltaEvent,
    ToolCallBlock,
    ToolCallDelta,
    ToolCallStartedEvent,
    ToolResultBlock,
    ToolResultEvent,
    ToolSpec,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
    UserMessageEvent,
    snapshot_to_dict,
)


class TestMessageAndContentBlocks:
    def test_user_and_harness_factories(self) -> None:
        user_msg = Message.user("帮我跑测试")
        assert user_msg.role == "user"
        assert user_msg.text == "帮我跑测试"
        assert user_msg.reasoning == ""
        assert user_msg.tool_calls == ()

        harness_msg = Message.harness("[harness] turn 1")
        assert harness_msg.role == "harness"
        assert harness_msg.text == "[harness] turn 1"

    def test_assistant_with_reasoning_text_and_tool_calls(self) -> None:
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "README.md"}')
        msg = Message.assistant(
            "我先读 README。",
            reasoning="需要先了解项目结构。",
            reasoning_opaque="sig_abc",
            tool_calls=(call,),
        )
        assert msg.role == "assistant"
        assert msg.reasoning == "需要先了解项目结构。"
        assert msg.text == "我先读 README。"
        assert msg.tool_calls == (call,)
        assert isinstance(msg.content[0], ReasoningBlock)
        assert msg.content[0].opaque == "sig_abc"

    def test_without_reasoning_strips_only_reasoning_blocks(self) -> None:
        """跨 turn 投影时剥离推理块，但必须保留普通文本和工具调用。"""
        call = ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "ls"}')
        msg = Message.assistant("执行命令", reasoning="先列一下目录", tool_calls=(call,))
        stripped = msg.without_reasoning()

        assert stripped.reasoning == ""
        assert stripped.text == "执行命令"
        assert stripped.tool_calls == (call,)
        # 原消息不可变，未被修改
        assert msg.reasoning == "先列一下目录"

    def test_tool_result_factory(self) -> None:
        msg = Message.tool_result(
            "c1",
            "hello",
            is_error=True,
            metadata={"path": Path("/tmp/demo.txt")},
        )
        assert msg.role == "tool"
        assert len(msg.tool_results) == 1
        result = msg.tool_results[0]
        assert result.tool_call_id == "c1"
        assert result.content == "hello"
        assert result.is_error is True
        assert result.metadata == {"path": Path("/tmp/demo.txt")}


class TestUsage:
    def test_cache_metrics_and_addition(self) -> None:
        u1 = Usage(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            cached_tokens=0,
            cache_creation_tokens=100,
        )
        u2 = Usage(
            prompt_tokens=200,
            completion_tokens=30,
            total_tokens=230,
            cached_tokens=150,
            cache_creation_tokens=50,
        )
        assert u1.uncached_tokens == 100
        assert u1.cache_hit_rate == 0.0
        assert u2.uncached_tokens == 50
        assert u2.cache_hit_rate == 0.75

        total = u1 + u2
        assert total == Usage(
            prompt_tokens=300,
            completion_tokens=50,
            total_tokens=350,
            cached_tokens=150,
            cache_creation_tokens=150,
        )
        assert total.cache_hit_rate == 0.5

    def test_zero_prompt_and_over_cached_clamped(self) -> None:
        empty = Usage()
        assert empty.cache_hit_rate == 0.0
        assert empty.uncached_tokens == 0

        weird = Usage(prompt_tokens=10, cached_tokens=20)
        assert weird.uncached_tokens == 0
        assert weird.cache_hit_rate == 1.0

        sys_msg = Message.system("sys")
        assert sys_msg.role == "system" and sys_msg.text == "sys"


class TestImmutabilityAndRequest:
    def test_core_types_are_frozen(self) -> None:
        with pytest.raises(FrozenInstanceError):
            setattr(TextBlock("a"), "text", "b")
        with pytest.raises(FrozenInstanceError):
            setattr(Usage(prompt_tokens=1), "prompt_tokens", 2)
        with pytest.raises(FrozenInstanceError):
            setattr(Boundary(workspace=Path(".")), "mode", "read-only")
        with pytest.raises(FrozenInstanceError):
            setattr(TurnStartedEvent(agent_id="root", turn_id="t1"), "turn_id", "t2")

    def test_model_request_and_spec_defaults(self) -> None:
        req = ModelRequest(
            system=(SystemSection("base", "You are Meteor."),),
            messages=(Message.user("hi"),),
            tools=(ToolSpec("read_file", "读文件", {"type": "object"}),),
            model="deepseek-chat",
            cache_key="agent-root",
            cache_breakpoints=(0,),
        )
        assert req.cache_key == "agent-root"
        assert req.cache_breakpoints == (0,)

        spec = AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=Path(".")))
        assert spec.boundary.mode == "workspace-write"
        assert spec.boundary.write_isolation == "private-dir"
        assert spec.budget == Budget(max_steps=30, max_tokens=None, max_cost=None)
        assert spec.max_depth == 3

        # 流式事件类型可正常构造
        stream_events = (
            TextDelta("hi"),
            ReasoningDelta("think", opaque="o"),
            ToolCallDelta(index=0, id="c1", name="bash", arguments_delta='{"command":'),
            MessageDone(finish_reason="tool_calls", usage=Usage(prompt_tokens=10)),
        )
        assert len(stream_events) == 4


class TestEventSerialization:
    def test_all_events_are_self_describing_and_json_serializable(self) -> None:
        """ADR-0011：每个事件必须带 agent_id / parent_id 且自描述、可直接输出为 JSONL。"""
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "a.py"}')
        assistant_msg = Message.assistant("看看", reasoning="先读文件", tool_calls=(call,))
        result_block = ToolResultBlock(
            tool_call_id="c1",
            content="print(1)",
            is_error=False,
            metadata={"path": Path("a.py"), "lines": (1, 1)},
        )
        usage = Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120, cached_tokens=80)

        events = [
            TurnStartedEvent(agent_id="child-1", parent_id="root", seq=1, turn_id="turn-1"),
            UserMessageEvent(agent_id="child-1", parent_id="root", seq=2, message=Message.user("读 a.py")),
            ReasoningDeltaEvent(agent_id="child-1", parent_id="root", seq=3, text="先读"),
            TextDeltaEvent(agent_id="child-1", parent_id="root", seq=4, text="看看"),
            AssistantMessageEvent(
                agent_id="child-1",
                parent_id="root",
                seq=5,
                message=assistant_msg,
                finish_reason="tool_calls",
                usage=usage,
            ),
            ToolCallStartedEvent(
                agent_id="child-1",
                parent_id="root",
                seq=6,
                tool_call_id="c1",
                name="read_file",
                arguments_raw='{"path": "a.py"}',
            ),
            ToolResultEvent(
                agent_id="child-1",
                parent_id="root",
                seq=7,
                name="read_file",
                result=result_block,
                duration_ms=12,
            ),
            HarnessMessageEvent(
                agent_id="child-1",
                parent_id="root",
                seq=8,
                message=Message.harness("[harness] turn 1"),
            ),
            TurnFinishedEvent(
                agent_id="child-1",
                parent_id="root",
                seq=9,
                turn_id="turn-1",
                finish_reason="stop",
                usage=usage,
            ),
            AgentCancelledEvent(agent_id="child-1", parent_id="root", seq=10, reason="ctrl-c"),
            ErrorEvent(agent_id="child-1", parent_id="root", seq=11, code="http_429", message="限流"),
        ]

        seen_types: set[str] = set()
        for event in events:
            payload = event.to_dict()
            encoded = json.dumps(payload, ensure_ascii=False)
            decoded = json.loads(encoded)
            assert decoded["type"] == event.event_type
            assert decoded["agent_id"] == "child-1"
            assert decoded["parent_id"] == "root"
            assert decoded["seq"] == event.seq
            assert isinstance(decoded["ts"], str) and decoded["ts"]
            seen_types.add(decoded["type"])

        assert len(seen_types) == len(events)

        # 验证推理块已正确序列化
        assistant_dict = events[4].to_dict()
        assert assistant_dict["message"]["content"][0]["type"] == "reasoning"
        # metadata 里的 Path 自 M2-1 起带类型标签（保证读回仍是 Path），
        # 往返保真由 tests/test_event_codec.py 专门断言。
        tool_result_dict = events[6].to_dict()
        assert tool_result_dict["result"]["metadata"]["path"] == {
            "__type__": "path",
            "value": "a.py",
        }

    def test_snapshot_to_dict_serializable(self) -> None:
        snap = AgentSnapshot(
            agent_id="root",
            parent_id=None,
            name="root",
            status="running",
            step=2,
            usage=Usage(prompt_tokens=150, completion_tokens=30, total_tokens=180, cached_tokens=90),
            active_tool_calls=("c1",),
        )
        encoded = json.dumps(snapshot_to_dict(snap), ensure_ascii=False)
        decoded = json.loads(encoded)
        assert decoded["type"] == "agent_snapshot"
        assert decoded["agent_id"] == "root"
        assert decoded["status"] == "running"
        assert decoded["active_tool_calls"] == ["c1"]
        assert decoded["usage"]["cached_tokens"] == 90


class TestDependencyDiscipline:
    @pytest.mark.parametrize("rel_path", ["src/meteor/types.py", "src/meteor/cancel.py"])
    def test_leaf_modules_have_no_internal_upward_imports(self, rel_path: str) -> None:
        """types.py 与 cancel.py 是全项目最底层，不得导入任何其他 meteor.* 模块。"""
        tree = ast.parse(Path(rel_path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("meteor"), f"{rel_path} 不应导入 {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("meteor"), f"{rel_path} 不应导入 {node.module}"
