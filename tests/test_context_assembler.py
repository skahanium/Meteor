"""内存事件日志（InMemoryLog）与确定性上下文投影（DefaultContextAssembler）的测试。"""

from __future__ import annotations

import ast
from pathlib import Path

from meteor.context import (
    ContextAssembler,
    DefaultContextAssembler,
    EventLog,
    InMemoryLog,
)
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    HarnessMessageEvent,
    Message,
    SystemSection,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    ToolSpec,
    TurnStartedEvent,
    UserMessageEvent,
)


def make_spec(
    tmp_path: Path,
    *,
    system_sections: tuple[SystemSection, ...] = (),
) -> AgentSpec:
    return AgentSpec(
        name="root",
        model="deepseek-reasoner",
        boundary=Boundary(workspace=tmp_path),
        system_sections=system_sections,
    )


class TestInMemoryLog:
    def test_assigns_monotonic_seq_and_isolates_agents(self) -> None:
        log: EventLog = InMemoryLog()
        e1 = log.append(UserMessageEvent(agent_id="root", message=Message.user("主任务")))
        e2 = log.append(
            UserMessageEvent(agent_id="child-1", parent_id="root", message=Message.user("子任务"))
        )
        e3 = log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("收到"),
                finish_reason="stop",
            )
        )

        assert (e1.seq, e2.seq, e3.seq) == (1, 2, 3)
        assert len(log.all_events()) == 3
        assert [e.seq for e in log.events_for("root")] == [1, 3]
        assert [e.seq for e in log.events_for("child-1")] == [2]
        assert log.events_for("unknown") == ()


class TestDefaultContextAssembler:
    def test_satisfies_protocol_and_is_deterministic(self, tmp_path: Path) -> None:
        """ADR-0008：同一份日志投影两次，结果必须逐字段完全相同。"""
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(UserMessageEvent(agent_id="root", message=Message.user("看看目录")))
        call = ToolCallBlock(id="c1", name="bash", arguments_raw='{"command": "ls"}')
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("", reasoning="先列目录", tool_calls=(call,)),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="bash",
                result=ToolResultBlock(tool_call_id="c1", content="README.md\n"),
            )
        )
        log.append(HarnessMessageEvent(agent_id="root", message=Message.harness("turn 1")))

        assembler: ContextAssembler = DefaultContextAssembler()
        spec = make_spec(
            tmp_path,
            system_sections=(SystemSection("role", "保持简洁。"),),
        )
        tools = (ToolSpec("bash", "跑命令", {"type": "object"}),)

        req1 = assembler.assemble(log, "root", spec, tools)
        req2 = assembler.assemble(log, "root", spec, tools)

        assert req1 == req2
        assert req1.model == "deepseek-reasoner"
        assert req1.cache_key == "root"
        assert req1.tools == tools
        assert [s.name for s in req1.system] == ["identity", "environment", "role"]
        assert str(tmp_path) in req1.system[1].content
        assert [m.role for m in req1.messages] == ["user", "assistant", "tool", "harness"]

    def test_preserves_current_turn_reasoning_and_strips_past_turn_reasoning(
        self, tmp_path: Path
    ) -> None:
        """DeepSeek 协议规则（ADR-0002）：同 turn 多步保留推理块，跨 turn 剥离旧推理块。"""
        log = InMemoryLog()
        # Turn 1：包含一次工具调用和最终回答，两条都有推理块
        log.append(UserMessageEvent(agent_id="root", message=Message.user("第一轮问题")))
        call1 = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "a.txt"}')
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("", reasoning="第一轮思考1", tool_calls=(call1,)),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="c1", content="hello"),
            )
        )
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("第一轮答案", reasoning="第一轮思考2"),
                finish_reason="stop",
            )
        )

        assembler = DefaultContextAssembler()
        spec = make_spec(tmp_path)

        # 仍在 Turn 1 内时（最后一条 user 是第一轮问题），两个推理块都应保留
        in_turn1 = assembler.assemble(log, "root", spec, ())
        assert in_turn1.messages[1].reasoning == "第一轮思考1"
        assert in_turn1.messages[3].reasoning == "第一轮思考2"

        # 进入 Turn 2，并在 Turn 2 内做一步工具调用
        log.append(UserMessageEvent(agent_id="root", message=Message.user("第二轮问题")))
        call2 = ToolCallBlock(id="c2", name="bash", arguments_raw='{"command": "pwd"}')
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("正在看目录", reasoning="第二轮思考1", tool_calls=(call2,)),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="bash",
                result=ToolResultBlock(tool_call_id="c2", content="/tmp"),
            )
        )

        in_turn2 = assembler.assemble(log, "root", spec, ())
        # Turn 1 的两条助手消息推理块已剥离，正文与工具调用完整保留
        assert in_turn2.messages[1].reasoning == ""
        assert in_turn2.messages[1].tool_calls == (call1,)
        assert in_turn2.messages[3].reasoning == ""
        assert in_turn2.messages[3].text == "第一轮答案"
        # Turn 2（当前 turn）内的助手消息推理块仍保留
        assert in_turn2.messages[5].reasoning == "第二轮思考1"
        assert in_turn2.messages[5].text == "正在看目录"
        # 原始日志毫发无损（原则 2：投影不改写日志）
        past_assistant = log.events_for("root")[1]
        assert isinstance(past_assistant, AssistantMessageEvent)
        assert past_assistant.message.reasoning == "第一轮思考1"

        # 显式关闭剥离选项时全部保留
        keep_all = DefaultContextAssembler(strip_past_turn_reasoning=False).assemble(
            log, "root", spec, ()
        )
        assert keep_all.messages[1].reasoning == "第一轮思考1"
        assert keep_all.messages[3].reasoning == "第一轮思考2"

    def test_ignores_other_agent_events(self, tmp_path: Path) -> None:
        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("根任务")))
        log.append(UserMessageEvent(agent_id="sub", parent_id="root", message=Message.user("子任务")))

        req = DefaultContextAssembler().assemble(log, "root", make_spec(tmp_path), ())
        assert len(req.messages) == 1
        assert req.messages[0].text == "根任务"


class TestContextLayerDiscipline:
    def test_context_layer_does_not_import_agent_model_tools_or_app(self) -> None:
        forbidden = ("meteor.agent", "meteor.model", "meteor.tools", "meteor.app")
        for path in sorted(Path("src/meteor/context").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden), f"{path} 导入了 {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden), f"{path} 导入了 {node.module}"


def test_strips_opaque_only_reasoning_block_across_turns(tmp_path: Path) -> None:
    log = InMemoryLog()
    log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))
    log.append(
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant("答一", reasoning="", reasoning_opaque="sig_only"),
            finish_reason="stop",
        )
    )
    log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))
    req = DefaultContextAssembler().assemble(log, "root", make_spec(tmp_path), ())
    assert len(req.messages[1].content) == 1
    assert req.messages[1].text == "答一"
