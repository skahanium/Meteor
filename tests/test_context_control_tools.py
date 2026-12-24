"""M4-4 的"模型自管"触发：``mark_context`` / ``sweep_context`` 两个原语。

ADR-0014 的 2×2 实验要对比两个变量，**两个都必须真实存在**才有的比：

| | 规则标记 | 模型显式标记 |
|---|---|---|
| LazySweep 清扫 | A | B |
| 模型自管 | C | D |

守三条：

* **只追加**：两个工具都只写一条事件，历史逐字不变；
* **零打扰**：边界内不申请任何批准（声明为 ``read`` 且无路径）；
* **清扫只是请求**：真正扫哪几条由装配器判定——不存在的序号、未标记的条目、
  暂停期间都不兑现。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from meteor.cancel import CancelToken
from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.livelock import detect_livelock
from meteor.context.log import InMemoryLog
from meteor.context.sweep import pending_model_requests, plan_sweep, sweep_context
from meteor.permission import AccessRequest, PermissionEngine
from meteor.tools import (
    ToolContext,
    ToolRegistry,
    create_builtin_registry,
    execute_tool_call,
    make_mark_context_tool,
    make_sweep_context_tool,
)
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    Message,
    SweepRequestedEvent,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    UserMessageEvent,
)

SPEC = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))


def _ctx(log: InMemoryLog, workspace: Path | None = None) -> ToolContext:
    """工具上下文：记账 + **只读解析器**（与真实循环的接线一致）。"""
    resolved = workspace if workspace is not None else Path("/tmp")

    def resolve(tool_call_id: str) -> int | None:
        for event in log.all_events():
            if isinstance(event, ToolResultEvent) and event.result.tool_call_id == tool_call_id:
                return event.seq
        return None

    return ToolContext(
        agent_id="root",
        workspace=resolved,
        cancel=CancelToken(),
        boundary=Boundary(workspace=resolved),
        record=log.append,
        resolve_result_seq=resolve,
    )


async def _call(tool: Any, args: dict[str, Any], ctx: ToolContext) -> ToolResultBlock:
    return await execute_tool_call(
        ToolCallBlock(id="c1", name=tool.name, arguments_raw=__import__("json").dumps(args)),
        ToolRegistry((tool,)),
        ctx,
    )


def _log_with_result(content: str = "内容" * 4000) -> tuple[InMemoryLog, ToolResultEvent]:
    log = InMemoryLog()
    log.append(UserMessageEvent(agent_id="root", message=Message.user("任务")))
    log.append(
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id="c0", name="read_file", arguments_raw="{}"),)
            ),
            finish_reason="tool_calls",
        )
    )
    dead = log.append(
        ToolResultEvent(
            agent_id="root",
            name="read_file",
            result=ToolResultBlock(tool_call_id="c0", content=content),
        )
    )
    return log, dead


class TestMarkContextTool:
    async def test_appends_model_source_mark(self) -> None:
        """按 ``tool_call_id`` 寻址：模型只知道自己发起的调用 id。"""
        log, dead = _log_with_result()
        before = tuple(e.to_dict() for e in log.all_events())

        block = await _call(
            make_mark_context_tool(), {"tool_call_id": "c0", "reason": "用完了"}, _ctx(log)
        )

        assert not block.is_error
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert len(marks) == 1
        assert marks[0].source == "model", "模型显式标记的 source 必须是 model"
        assert marks[0].target_seq == dead.seq, "调用 id 必须被翻译成日志序号"
        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before, "只追加，不改写历史"

    async def test_rejects_bad_arguments(self) -> None:
        log, _dead = _log_with_result()
        block = await _call(make_mark_context_tool(), {"reason": "x"}, _ctx(log))
        assert block.is_error, "tool_call_id 是必填参数"
        assert [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)] == []

    async def test_unknown_call_id_is_refused_not_guessed(self) -> None:
        """找不到 id 时明说，**不猜序号**——写错序号的标记会让清扫清错东西。"""
        log, _dead = _log_with_result()

        block = await _call(
            make_mark_context_tool(), {"tool_call_id": "不存在", "reason": "x"}, _ctx(log)
        )

        assert block.is_error
        assert "找不到" in block.content
        assert [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)] == []

    async def test_without_record_outlet_it_says_so(self) -> None:
        ctx = ToolContext(agent_id="root", workspace=Path("/tmp"), cancel=CancelToken())

        block = await _call(
            make_mark_context_tool(), {"tool_call_id": "c0", "reason": "x"}, ctx
        )
        assert block.is_error
        assert "未接线" in block.content

    async def test_never_asks_for_approval(self) -> None:
        """零打扰：边界内不申请任何批准（M3 的教训：不该让人点头）。"""
        engine = PermissionEngine(boundary=Boundary(workspace=Path("/tmp")))
        tool = make_mark_context_tool()
        access = tool.access
        assert access is not None, "上下文工具必须声明 access，否则管道会当成 opaque 去问人"
        decision = engine.decide(
            AccessRequest(
                tool_name=tool.name, action=access.action, opaque=access.opaque
            )
        )
        assert decision.verdict == "allow"


class TestSweepContextTool:
    async def test_appends_request_not_result(self) -> None:
        """清扫工具只写**请求**——真正扫哪几条由装配器判定。"""
        log, dead = _log_with_result()
        before = tuple(e.to_dict() for e in log.all_events())

        block = await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["c0"], "reason": "用完了"}, _ctx(log)
        )

        assert not block.is_error
        requests = [e for e in log.all_events() if isinstance(e, SweepRequestedEvent)]
        assert len(requests) == 1
        assert requests[0].requested_seqs == (dead.seq,)
        assert [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)] == [], (
            "工具不能绕过判定直接写清扫结果"
        )
        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before

    async def test_empty_ids_is_rejected(self) -> None:
        log, _dead = _log_with_result()
        block = await _call(
            make_sweep_context_tool(), {"tool_call_ids": [], "reason": "x"}, _ctx(log)
        )
        assert block.is_error

    async def test_unknown_call_id_sweeps_nothing(self) -> None:
        """模型记错 id：**一个都不扫**（不猜、不扫一半），也不写请求事件。"""
        log, _dead = _log_with_result()

        block = await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["不存在"], "reason": "记错了"}, _ctx(log)
        )

        assert block.is_error
        assert "找不到" in block.content
        assert [e for e in log.all_events() if isinstance(e, SweepRequestedEvent)] == []

    async def test_partially_unknown_ids_sweep_nothing(self) -> None:
        """一个真 id + 一个假 id：一个都不扫——猜着扫一半比不扫更糟。"""
        log, _dead = _log_with_result()

        block = await _call(
            make_sweep_context_tool(),
            {"tool_call_ids": ["c0", "不存在"], "reason": "混了一个错的"},
            _ctx(log),
        )

        assert block.is_error
        assert [e for e in log.all_events() if isinstance(e, SweepRequestedEvent)] == []

    async def test_request_without_a_mark_is_still_honoured(self) -> None:
        """模型自己点名就扫——**不要求先标记**。

        要求"必须先 mark_context"等于框架替模型管了一半，违背 ``model_self`` 的定义。
        """
        log, dead = _log_with_result()
        await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["c0"], "reason": "直接点名"}, _ctx(log)
        )

        _decision, summary = sweep_context(log, "root", trigger="model_self")

        assert summary is not None
        assert dead.seq in summary.swept_seqs

    async def test_request_is_honoured_by_the_assembler(self) -> None:
        """请求在下一次装配时兑现。"""
        log, dead = _log_with_result()
        await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["c0"], "reason": "用完了"}, _ctx(log)
        )

        _decision, summary = sweep_context(log, "root", trigger="model_self")

        assert summary is not None
        assert dead.seq in summary.swept_seqs
        assert "用完了" in summary.reason, "模型自己写的理由要进摘要"

    async def test_pause_blocks_the_request(self) -> None:
        """暂停期间模型的清扫请求不兑现——工具不能绕过活锁防护。"""
        log, _dead = _log_with_result()
        await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["c0"], "reason": "用完了"}, _ctx(log)
        )
        log.append(
            CompactionPausedEvent(
                agent_id="root", summary_seq=1, paths=(), reason="测试暂停", until_turn=1
            )
        )

        decision, summary = sweep_context(log, "root", trigger="model_self")

        assert decision.is_empty and summary is None


class TestModelSelfTrigger:
    async def test_model_requested_sweep_carries_paths_and_triggers_livelock(self) -> None:
        """模型自管默认路径：清扫摘要必须带路径，否则压缩后重读无法被活锁检测看到。"""
        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("任务")))
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant(
                    "", tool_calls=(ToolCallBlock(id="c0", name="read_file", arguments_raw="{}"),)
                ),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id="c0",
                    content="内容" * 4000,
                    metadata={"path": Path("/tmp/a.py")},
                ),
            )
        )
        await _call(
            make_sweep_context_tool(),
            {"tool_call_ids": ["c0"], "reason": "直接用不上了"},
            _ctx(log),
        )

        _decision, summary = sweep_context(log, "root", trigger="model_self")

        assert summary is not None
        assert summary.paths == (Path("/tmp/a.py"),), "path 必须来自被扫结果的 metadata"

        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant(
                    "", tool_calls=(ToolCallBlock(id="c1", name="read_file", arguments_raw="{}"),)
                ),
                finish_reason="tool_calls",
            )
        )
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id="c1",
                    content="再读一遍",
                    metadata={"path": Path("/tmp/a.py")},
                ),
            )
        )

        assert len(detect_livelock(log.events_for("root"))) == 1, (
            "模型自管清扫后重读同一路径必须命中活锁"
        )

    def test_rule_marks_do_not_drive_model_self(self) -> None:
        """``model_self`` 只认模型的请求——规则标记不参与，否则就退化成框架替模型管。"""
        log, dead = _log_with_result()
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="规则标的",
                source="rule",
            )
        )

        assert pending_model_requests(log.events_for("root")) == ()
        decision = plan_sweep(log.events_for("root"), trigger="model_self")
        assert decision.is_empty

    def test_model_marks_alone_are_enough_to_request(self) -> None:
        log, dead = _log_with_result()
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="explicit", reason="模型标的",
                source="model",
            )
        )

        assert pending_model_requests(log.events_for("root")) == (dead.seq,)
        decision = plan_sweep(log.events_for("root"), trigger="model_self")
        assert decision.swept_seqs == (dead.seq,)

    def test_lazy_sweep_ignores_pure_model_requests(self) -> None:
        """``lazy_sweep`` 按租金算，不看模型点名的请求。"""
        log, dead = _log_with_result(content="小内容")
        log.append(
            SweepRequestedEvent(agent_id="root", requested_seqs=(dead.seq,), reason="模型请求")
        )

        decision = plan_sweep(log.events_for("root"), trigger="lazy_sweep")
        assert decision.is_empty, "租金没付够，框架不该替模型扫"

    def test_compacting_assembler_supports_both_triggers(self) -> None:
        """两种触发方式都能装配（实验要切换的）。"""
        for trigger in ("lazy_sweep", "model_self"):
            log, dead = _log_with_result()
            log.append(
                SweepRequestedEvent(agent_id="root", requested_seqs=(dead.seq,), reason="模型请求")
            )
            assembler = CompactingAssembler(inner=DefaultContextAssembler(), trigger=trigger)
            request = assembler.assemble(log, "root", SPEC, ())
            assert request.messages


class TestRegistry:
    def test_context_control_is_on_by_default(self) -> None:
        """默认注册：ADR-0014 定稿"由谁做"= 交给模型。

        不注册它们，模型手里就没有清理的能力，"交给模型"就成了空话
        （实测踩过：只改默认触发方式、不注册工具，等于永不压缩）。
        代价是多两份每轮重付的说明书成本（原理 02 规律 3）——这是有意识的取舍。
        """
        names = create_builtin_registry().names()
        assert "mark_context" in names
        assert "sweep_context" in names

    def test_context_control_can_be_turned_off(self) -> None:
        """显式关掉 = 明确选择"不让模型管"（代价是永不压缩，除非改用 lazy_sweep）。"""
        names = create_builtin_registry(context_control=False).names()
        assert names == ("read_file", "write_file", "edit_file", "bash")

    def test_opt_in_registers_both_in_stable_order(self) -> None:
        names = create_builtin_registry(context_control=True).names()
        assert names == (
            "read_file",
            "write_file",
            "edit_file",
            "bash",
            "mark_context",
            "sweep_context",
        ), "顺序必须稳定——说明书抖动会打掉前缀缓存"

    def test_tools_do_not_import_context_layer(self) -> None:
        """架构纪律：工具层不得依赖上下文层（守卫守着，这里是它的自述）。"""
        import ast

        source = Path("src/meteor/tools/context_control.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("meteor.context"), (
                    f"context_control.py 不应导入 {node.module}"
                )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("meteor.context")


class TestDefaultWiringMatchesTheAdr:
    """ADR-0014 定稿"交给模型"——**默认值必须真的接线**，不能只写在文档里。

    M4-8 自查发现的缺口：默认装配器曾是"不压缩"、默认触发曾是 ``lazy_sweep``、
    上下文工具默认不注册——三者合起来让"交给模型"在产品路径上**不存在**
    （模型手里没有工具、框架也不兑现它的请求，等于永不压缩）。
    这组用例把默认值钉死，防止后人改回去而无人察觉。
    """

    def test_default_handle_assembler_compacts(self) -> None:
        """句柄的默认投影器必须带压缩（不依赖模型与工具，所以用最小桩）。"""
        from meteor.agent.handle import AgentHandle

        class _NullModel:
            """最小模型桩：这个用例只关心默认投影器，不发请求。"""

            def stream(self, request: Any, cancel: Any) -> Any:  # pragma: no cover
                raise AssertionError("本用例不发请求")

        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp"))),
            model=_NullModel(),
            tools=ToolRegistry(),
        )
        assert isinstance(agent.assembler, CompactingAssembler), "默认必须带压缩"

    def test_default_trigger_is_model_self(self) -> None:
        from meteor.context.assembler import CompactingAssembler

        assert CompactingAssembler(inner=DefaultContextAssembler()).trigger == "model_self"

    def test_default_registry_gives_the_model_the_tools(self) -> None:
        names = create_builtin_registry().names()
        assert "mark_context" in names and "sweep_context" in names

    async def test_model_request_is_honoured_end_to_end_by_default(self) -> None:
        """默认配置下，模型点名清扫**真的会兑现**（不是只写事件）。"""
        log, dead = _log_with_result()
        await _call(
            make_sweep_context_tool(), {"tool_call_ids": ["c0"], "reason": "用完了"}, _ctx(log)
        )

        assembler = CompactingAssembler(inner=DefaultContextAssembler())  # 默认触发
        assembler.assemble(log, "root", SPEC, ())

        summaries = [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)]
        assert summaries, "默认配置必须兑现模型的清扫请求"
        assert dead.seq in summaries[0].swept_seqs
