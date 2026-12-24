"""M4-7 ``cache_breakpoints`` 接线与前缀稳定性守卫。

三件事：

* **断点位置正确**：等于稳定前缀长度（下标数在投影结果上，不是数事件）；
* **不支持显式断点的厂商静默忽略**：适配器不报错、不把字段透传进请求体，
  代码注释里写明"传了也没用"；
* **前缀稳定性守卫**：多轮会话里压缩只影响边界**之后**的内容——
  ``compute_prefix_match`` 的 ``matched_messages`` 不因压缩而倒退。

第三条是这条守卫的价值所在：压缩一旦打掉已缓存的前缀，省下的 token
会被重算成本吃掉，甚至因为缓存计价而**更贵**（ADR-0014 引用的 2612.15434
实测过"不考虑缓存计费，成本结论的符号都可能反转"）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.log import InMemoryLog
from meteor.context.sweep import sweep_context
from meteor.model import ChatCompletionsProvider
from meteor.model.chat_completions import build_payload
from meteor.testing.capture import compute_prefix_match
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    Message,
    ModelRequest,
    SystemSection,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    UserMessageEvent,
)

SPEC = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))
BIG = "大输出内容" * 4000
TINY = "ok"


def user(log: InMemoryLog, text: str) -> UserMessageEvent:
    return log.append(UserMessageEvent(agent_id="root", message=Message.user(text)))


def propose(log: InMemoryLog, call_id: str, args: str = "{}") -> None:
    log.append(
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id=call_id, name="read_file", arguments_raw=args),)
            ),
            finish_reason="tool_calls",
        )
    )


def result(log: InMemoryLog, call_id: str, content: str, **metadata: Any) -> ToolResultEvent:
    return log.append(
        ToolResultEvent(
            agent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id=call_id, content=content, metadata=metadata or None
            ),
        )
    )


def assemble(log: InMemoryLog, **kw: Any) -> ModelRequest:
    return DefaultContextAssembler(**kw).assemble(log, "root", SPEC, ())


class TestBreakpointPosition:
    def test_first_turn_has_no_stable_prefix(self) -> None:
        """首轮没有任何稳定历史：不填断点（不填比填错好）。"""
        log = InMemoryLog()
        user(log, "第一轮")

        assert assemble(log).cache_breakpoints == ()

    def test_breakpoint_equals_stable_prefix_length(self) -> None:
        """断点 = 稳定前缀长度：早于最近一条用户输入的消息条数。"""
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        user(log, "第二轮")

        request = assemble(log)

        assert [m.role for m in request.messages] == ["user", "assistant", "user"]
        assert request.cache_breakpoints == (2,), "前两条稳定，第三条属于当前 turn"

    def test_breakpoint_counts_projected_messages_not_events(self) -> None:
        """摘要事件会额外产出提示消息——断点必须数在投影结果上。"""
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        log.append(
            CompactionSummaryEvent(agent_id="root", swept_seqs=(), reason="测试摘要")
        )
        user(log, "第二轮")

        request = assemble(log)

        assert len(request.messages) == 4, "摘要事件多产出一条 harness 提示"
        assert request.cache_breakpoints == (3,), "三条稳定（第一轮 + 摘要提示）"

    def test_breakpoint_stops_at_the_compaction_boundary(self) -> None:
        """被扫的条目及其之后都不稳定——断点不能落在会被改写的地方。"""
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c1")
        dead = result(log, "c1", BIG, path=Path("/tmp/a.py"))
        user(log, "第二轮")
        log.append(
            CompactionSummaryEvent(agent_id="root", swept_seqs=(dead.seq,), reason="测试")
        )
        propose(log, "c2")
        result(log, "c2", TINY)

        request = assemble(log)

        # 被扫的是第 2 条（下标 1）；稳定前缀只能到它之前。
        assert request.cache_breakpoints == (1,), "断点必须停在压缩边界之前"
        assert all(
            "大输出内容" not in m.text for m in request.messages[: request.cache_breakpoints[0]]
        )

    def test_breakpoint_is_absent_when_compaction_is_off(self) -> None:
        """关掉压缩开关只是调试对比用：没有压缩边界可谈，不填断点。"""
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        user(log, "第二轮")

        assert assemble(log, apply_compaction=False).cache_breakpoints == ()

    def test_breakpoint_is_deterministic(self) -> None:
        """断点也是投影的一部分：同一份日志两次投影必须相同。"""
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        user(log, "第二轮")

        assert assemble(log).cache_breakpoints == assemble(log).cache_breakpoints

    def test_only_one_breakpoint(self) -> None:
        """只填一个：位置错了反而帮倒忙，多填只是多几个可能错的位置。"""
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        user(log, "第二轮")

        assert len(assemble(log).cache_breakpoints) <= 1


class TestAdapterIgnoresBreakpoints:
    """不支持显式断点的厂商：静默忽略，不报错、不透传。"""

    def _request_with_breakpoints(self) -> ModelRequest:
        return ModelRequest(
            system=(SystemSection(name="identity", content="你是 Meteor。"),),
            messages=(Message.user("你好"),),
            tools=(),
            model="m",
            cache_key="root",
            cache_breakpoints=(1,),
        )

    def test_payload_does_not_carry_breakpoints(self) -> None:
        """不把断点透传进请求体——那只会带上一个对方不认识的字段。"""
        payload = build_payload(self._request_with_breakpoints())

        assert "cache_breakpoints" not in payload
        assert not any("breakpoint" in key for key in payload)

    def test_payload_is_identical_with_and_without_breakpoints(self) -> None:
        """填不填断点，请求体逐字相同——证明它确实被忽略了。"""
        with_bp = self._request_with_breakpoints()
        without = ModelRequest(
            system=with_bp.system,
            messages=with_bp.messages,
            tools=with_bp.tools,
            model=with_bp.model,
            cache_key=with_bp.cache_key,
        )

        assert build_payload(with_bp) == build_payload(without)

    def test_adapter_does_not_raise(self) -> None:
        """不报错：上层填断点是为了将来接别的厂商，本适配器不该拒绝请求。"""
        assert build_payload(self._request_with_breakpoints())["model"] == "m"

    def test_ignoring_is_documented_in_the_adapter(self) -> None:
        """施工单要求：注释里写明"传了也没用"，不假装生效。"""
        source = Path("src/meteor/model/chat_completions.py").read_text(encoding="utf-8")
        assert "cache_breakpoints" in source, "适配器必须显式读到断点"
        assert "不支持显式断点" in source, "必须写明不支持"
        assert "忽略" in source


class TestPrefixStabilityGuard:
    """压缩不能让已缓存的前缀失效。"""

    def test_sweep_only_touches_content_after_the_boundary(self) -> None:
        """一次真实清扫前后：边界之前的消息逐字不变。

        场景刻意跨两轮：**第一轮**的历史是稳定前缀，第二轮里才发生清扫。
        若全在同一轮，"早于最近一条用户输入"这条规则会让稳定前缀为空
        （当前 turn 的推理块跨轮会被剥离），这条守卫就无从谈起。
        """
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("第一轮回答"), finish_reason="stop"
            )
        )
        user(log, "第二轮")
        propose(log, "c1", '{"path": "a.py"}')
        dead = result(log, "c1", BIG, path=Path("/tmp/a.py"))
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="测试"
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            result(log, f"n{index}", TINY)

        before = assemble(log, apply_compaction=False)
        sweep_context(log, "root")
        after = assemble(log)

        assert after.cache_breakpoints, "前提：必须有稳定前缀可守卫"
        boundary = after.cache_breakpoints[0]
        assert boundary > 0
        assert after.messages[:boundary] == before.messages[:boundary], (
            "压缩边界之前的消息必须逐字不变"
        )
        assert "大输出内容" not in repr(after.messages), "被扫内容确实不再进请求"

    def test_same_turn_sweep_leaves_no_stable_prefix(self) -> None:
        """对照：全在同一轮时稳定前缀为空——当前 turn 的内容不算稳定。

        跨轮时推理块会被剥离（ADR-0002），所以断点不该落在当前 turn 的内容上。
        """
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c1")
        dead = result(log, "c1", BIG)
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="测试"
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            result(log, f"n{index}", TINY)
        sweep_context(log, "root")

        assert assemble(log).cache_breakpoints == ()

    def test_matched_messages_does_not_regress_across_turns(self) -> None:
        """多轮投影：``matched_messages`` 不因压缩而倒退。"""
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c1", '{"path": "a.py"}')
        dead = result(log, "c1", BIG, path=Path("/tmp/a.py"))
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="测试"
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            result(log, f"n{index}", TINY)

        first = assemble(log)
        sweep_context(log, "root")
        user(log, "第二轮")
        second = assemble(log)

        match = compute_prefix_match(
            {"model": "m", "tools": [], "messages": _as_dicts(second)},
            {"model": "m", "tools": [], "messages": _as_dicts(first)},
        )

        assert not match.invalidated, "工具与模型没变，不该整段失效"
        assert match.matched_messages >= 1, "上一轮的稳定前缀必须仍然命中"

    async def test_multi_turn_session_keeps_prefix_stable(self, tmp_path: Path) -> None:
        """端到端：真实循环里清扫发生后，后续请求的缓存命中不归零。"""
        (tmp_path / "a.py").write_text("value = 1\n" * 6000, encoding="utf-8")
        (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
        replies: list[dict[str, Any]] = [
            {"tool_calls": [{"id": "a1", "name": "read_file", "arguments": {"path": "a.py"}}]},
            {"tool_calls": [{"id": "a2", "name": "read_file", "arguments": {"path": "a.py"}}]},
        ]
        replies += [
            {"tool_calls": [{"id": f"b{i}", "name": "read_file", "arguments": {"path": "b.py"}}]}
            for i in range(14)
        ]
        replies.append({"text": "完成。"})

        with FakeModel(parse_replies(replies)) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root",
                        model="fake-model",
                        boundary=Boundary(workspace=tmp_path),
                        budget=Budget(max_steps=40),
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                    assembler=CompactingAssembler(
                        inner=DefaultContextAssembler(), trigger="lazy_sweep"
                    ),
                )
                agent.add_user_message("任务")
                await run_agent(agent)
            captures = fake.captures

        summaries = [
            e for e in agent.log.all_events() if isinstance(e, CompactionSummaryEvent)
        ]
        assert summaries, "前提：必须真的发生过清扫"

        # 清扫发生在第几个请求之后：找出它，之后的请求缓存命中不得归零。
        swept_at = _first_request_after_sweep(captures, agent)
        assert swept_at is not None and swept_at < len(captures) - 1, "前提：清扫后还有请求"

        for index in range(swept_at + 1, len(captures)):
            match = compute_prefix_match(captures[index].request, captures[index - 1].request)
            assert not match.invalidated, f"请求 #{index + 1} 的工具/模型不该变更"
            assert match.matched_messages > 0, (
                f"请求 #{index + 1} 的前缀全部失效——压缩打掉了已缓存的前缀"
            )

    def test_loop_does_not_know_about_breakpoints(self) -> None:
        """断点由装配器填，循环不感知（``loop.py`` 行数不变）。"""
        source = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8")
        assert "cache_breakpoints" not in source


def _as_dicts(request: ModelRequest) -> list[dict[str, Any]]:
    """把消息拍平成 ``compute_prefix_match`` 能比的字典（测试专用）。"""
    rows: list[dict[str, Any]] = []
    for message in request.messages:
        row: dict[str, Any] = {"role": message.role, "text": message.text}
        if message.tool_calls:
            row["tool_calls"] = [
                {"id": c.id, "name": c.name, "args": c.arguments_raw}
                for c in message.tool_calls
            ]
        if message.tool_results:
            row["results"] = [b.content for b in message.tool_results]
        rows.append(row)
    return rows


def _first_request_after_sweep(captures: list[Any], agent: AgentHandle) -> int | None:
    """清扫事件出现之后的那次请求的下标（用摘要文本在抓包里定位）。"""
    for index, capture in enumerate(captures):
        if "上下文已压缩" in repr(capture.request):
            return index
    return None
