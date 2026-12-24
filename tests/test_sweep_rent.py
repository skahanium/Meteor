"""M4-4 清扫：租金累积与买断判定（ADR-0014 决定 2）。

六条必须成立的东西：

* **前缀可解释**（最高验收标准 1）：任何一次清扫，日志里都能回答
  "清掉了什么、为什么、涉及哪些路径、哪些被保留"；
* **原始事件一条都没丢**：清扫前后 ``log.all_events()`` 逐字不变；
* **投影仍然确定性**：同一份日志投影两次逐字段相同（含压缩边界）；
* **跳过结果不悬空 ``tool_call_id``**：提议与结果必须成对处理；
* **租金从日志重算**：清空内存状态后重放日志，账本与之前相同；
* **未达买断价不扫、达到才扫**（两个方向各一个用例）。

**为什么"小条目在长对话里不该扫"是对的**：买断费是"它之后所有内容"的重算成本。
一条 100 token 的死内容躺在 5000 token 的历史中段，扫它要让后面全部重算一次——
租金要付满 500 倍才回本。实现按这个算，测试也按这个量级造数据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.log import InMemoryLog
from meteor.context.marks import mark_context
from meteor.context.recovery import validate_log
from meteor.context.sweep import (
    DEFAULT_CACHE_READ_RATIO,
    plan_sweep,
    project_rent,
    should_sweep,
    sweep_context,
    sweepable_seqs,
    swept_seqs_from,
)
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    MarkKind,
    Message,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    UserMessageEvent,
)

SPEC = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))

#: 一条大工具输出（估算约 4000 token）——真实会话里一次 read_file / bash 就是这个量级。
BIG = "大输出内容" * 4000
#: 一条小工具输出（估算 1 token）。
TINY = "ok"


def user(log: InMemoryLog, text: str) -> None:
    log.append(UserMessageEvent(agent_id="root", message=Message.user(text)))


def propose(log: InMemoryLog, call_id: str, name: str, args: str = "{}") -> None:
    log.append(
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id=call_id, name=name, arguments_raw=args),)
            ),
            finish_reason="tool_calls",
        )
    )


def result(
    log: InMemoryLog,
    call_id: str,
    name: str,
    content: str,
    *,
    is_error: bool = False,
    **metadata: Any,
) -> ToolResultEvent:
    return log.append(
        ToolResultEvent(
            agent_id="root",
            name=name,
            result=ToolResultBlock(
                tool_call_id=call_id,
                content=content,
                is_error=is_error,
                metadata=metadata or None,
            ),
        )
    )


def mark(log: InMemoryLog, target_seq: int, kind: MarkKind = "superseded", **kw: Any) -> None:
    log.append(
        ContextMarkedEvent(
            agent_id="root",
            target_seq=target_seq,
            kind=kind,
            reason=kw.pop("reason", "测试标记"),
            paths=kw.pop("paths", ()),
            source=kw.pop("source", "rule"),
        )
    )


def projected(log: InMemoryLog, *, apply_compaction: bool = True) -> tuple[Message, ...]:
    assembler = DefaultContextAssembler(apply_compaction=apply_compaction)
    return assembler.assemble(log, "root", SPEC, ()).messages


def tool_call_ids(messages: tuple[Message, ...]) -> set[str]:
    ids: set[str] = set()
    for message in messages:
        ids.update(call.id for call in message.tool_calls)
        ids.update(block.tool_call_id for block in message.tool_results)
    return ids


def dangling(messages: tuple[Message, ...]) -> list[str]:
    """投影后悬空的 ``tool_call_id``（有提议没结果，或有结果没提议）。"""
    proposed = {call.id for m in messages for call in m.tool_calls}
    resolved = {b.tool_call_id for m in messages for b in m.tool_results}
    return sorted(proposed ^ resolved)


def sweepable_log() -> tuple[InMemoryLog, ToolResultEvent]:
    """一条**大**死内容 + 之后一小段尾巴：租金几轮就付满买断价。"""
    log = InMemoryLog()
    user(log, "任务")
    propose(log, "c1", "read_file", '{"path": "a.py"}')
    dead = result(log, "c1", "read_file", BIG, path=Path("/tmp/a.py"))
    mark(log, dead.seq, paths=(Path("/tmp/a.py"),))
    for index in range(12):
        propose(log, f"n{index}", "read_file", '{"path": "x.py"}')
        result(log, f"n{index}", "read_file", TINY, path=Path("/tmp/x.py"))
    return log, dead


def not_worth_sweeping_log() -> tuple[InMemoryLog, ToolResultEvent]:
    """一条**小**死内容躺在长历史中段：租金要付几百年才回本，不该扫。"""
    log = InMemoryLog()
    user(log, "任务")
    propose(log, "c1", "read_file", '{"path": "a.py"}')
    dead = result(log, "c1", "read_file", TINY, path=Path("/tmp/a.py"))
    mark(log, dead.seq, paths=(Path("/tmp/a.py"),))
    for index in range(6):
        propose(log, f"n{index}", "read_file", '{"path": "x.py"}')
        result(log, f"n{index}", "read_file", BIG, path=Path("/tmp/x.py"))
    return log, dead


class TestRentAndBuyout:
    def test_rent_below_buyout_does_not_sweep(self) -> None:
        """租金还没付够：不扫。小条目在长历史中段本就不该扫。"""
        log, dead = not_worth_sweeping_log()

        decision, summary = sweep_context(log, "root")

        assert decision.is_empty, "租金未达买断价时不该扫"
        assert summary is None
        assert "ok" in repr(projected(log)), "没扫的内容必须还在请求里"
        assert dead.seq not in swept_seqs_from(log.events_for("root"))

    def test_rent_reaching_buyout_sweeps(self) -> None:
        """租金付满买断价：扫。"""
        log, dead = sweepable_log()

        decision, summary = sweep_context(log, "root")

        assert not decision.is_empty, "租金达到买断价就该扫"
        assert summary is not None
        assert dead.seq in decision.swept_seqs

    def test_buyout_is_content_after_not_content_itself(self) -> None:
        """买断费是"它之后的内容"——越靠前的条目越不该扫，这是正确的行为。"""
        log, dead = not_worth_sweeping_log()
        entry = project_rent(log, "root").entries[dead.seq]
        assert entry.tokens_after > entry.tokens, "买断费按之后的内容算，不是自身"
        assert entry.buyout(ledger_unit := 10.0) > entry.rent(1.0)
        assert ledger_unit == DEFAULT_CACHE_READ_RATIO

    def test_cache_read_ratio_is_configurable(self) -> None:
        """估价可配置（Q3）：比值越小越容易扫。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file")
        dead = result(log, "c1", "read_file", "内容" * 4000)  # 约 1000 token
        mark(log, dead.seq)
        # 之后的内容约 1000 token（20 条小结果），标记后有 20 次调用：
        #   租金 = 20 × 1000 = 20000；
        #   买断 = 1000 × ratio → 1:10 时 10000（扫）、1:100 时 100000（不扫）。
        # 两个方向都留足余量，不依赖估算的边界值。
        for index in range(20):
            propose(log, f"n{index}", "read_file")
            result(log, f"n{index}", "read_file", "后续" * 200)  # 约 50 token

        events = log.events_for("root")
        assert sweepable_seqs(events, cache_read_ratio=DEFAULT_CACHE_READ_RATIO) == (dead.seq,)
        assert sweepable_seqs(events, cache_read_ratio=100.0) == (), "比值越大越难扫"

    def test_ratio_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="cache_read_ratio"):
            project_rent(InMemoryLog(), "root", cache_read_ratio=0)


class TestRentRecomputesFromLog:
    def test_ledger_is_identical_after_replay(self) -> None:
        """租金**不放内存**：换一份日志对象重算，账本逐项相同。"""
        log, _dead = sweepable_log()

        first = project_rent(log, "root")
        replayed = InMemoryLog()
        for event in log.all_events():
            replayed.append(event)
        second = project_rent(replayed, "root")

        assert first.entries == second.entries
        assert first.describe() == second.describe()

    def test_already_swept_entries_stop_accruing_rent(self) -> None:
        """已扫的不再算租金——它们已经不进请求了。"""
        log, dead = sweepable_log()
        log.append(
            CompactionSummaryEvent(
                agent_id="root", swept_seqs=(dead.seq,), reason="已扫", saved_tokens_estimate=1
            )
        )
        assert dead.seq not in project_rent(log, "root").entries


class TestSweepIsExplainableAndLossless:
    def test_summary_answers_what_why_paths_and_kept(self) -> None:
        """最高验收标准 1：日志里能回答清掉了什么、为什么、涉及哪些路径、哪些被保留。"""
        log, dead = sweepable_log()

        _decision, summary = sweep_context(log, "root")

        assert summary is not None
        assert dead.seq in summary.swept_seqs, "清掉了什么"
        assert summary.reason and "买断" in summary.reason, "为什么现在扫"
        assert Path("/tmp/a.py") in summary.paths, "涉及哪些路径"
        assert set(summary.kept_seqs).isdisjoint(summary.swept_seqs), "保留的不能与清掉的重复"
        assert summary.saved_tokens_estimate > 0

    def test_original_events_are_untouched(self) -> None:
        """原始事件一条都没丢：清扫前后日志逐字不变（只多一条摘要）。"""
        log, dead = sweepable_log()
        before = tuple(e.to_dict() for e in log.all_events())

        sweep_context(log, "root")

        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before, "已有事件逐字不变"
        assert len(after) == len(before) + 1, "只多一条摘要事件"
        assert any(e.seq == dead.seq for e in log.all_events()), "被扫的事件仍在日志里"

    def test_projection_is_still_deterministic(self) -> None:
        """压缩后投影仍然确定：同一份日志投影两次逐字段相同。"""
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        assembler = DefaultContextAssembler()
        assert assembler.assemble(log, "root", SPEC, ()) == assembler.assemble(
            log, "root", SPEC, ()
        )

    def test_swept_content_leaves_the_request(self) -> None:
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        dumped = repr(projected(log))
        assert "大输出内容" not in dumped, "被扫的内容不该再进请求"
        assert "任务" in dumped, "没被扫的内容必须还在"

    def test_compaction_can_be_turned_off_for_comparison(self) -> None:
        """关掉压缩开关能对比"压缩前后"的请求差异（调试用）。"""
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        assert "大输出内容" in repr(projected(log, apply_compaction=False))


class TestPairingNeverDangles:
    def test_proposal_and_result_are_skipped_together(self) -> None:
        """跳过结果不跳提议会让 ``tool_call_id`` 悬空，厂商直接拒绝整个请求。"""
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        messages = projected(log)
        assert dangling(messages) == [], "投影后不得有悬空 tool_call_id"
        assert "c1" not in tool_call_ids(messages), "被扫的提议与结果必须一起消失"

    def test_log_stays_valid_after_sweep(self) -> None:
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        assert validate_log(log.all_events()) == []

    def test_only_the_swept_call_is_dropped_from_a_batch(self) -> None:
        """一条助手消息同时提议多个调用时，只丢被扫的那个——同批其余结果要留下。"""
        log = InMemoryLog()
        user(log, "任务")
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant(
                    "",
                    tool_calls=(
                        ToolCallBlock(id="c1", name="read_file", arguments_raw="{}"),
                        ToolCallBlock(id="c2", name="read_file", arguments_raw="{}"),
                    ),
                ),
                finish_reason="tool_calls",
            )
        )
        swept_result = result(log, "c1", "read_file", BIG)
        kept_result = result(log, "c2", "read_file", "要留的内容" * 50)
        mark(log, swept_result.seq)
        for index in range(12):
            propose(log, f"n{index}", "read_file")
            result(log, f"n{index}", "read_file", TINY)

        sweep_context(log, "root")
        messages = projected(log)

        assert dangling(messages) == []
        assert "c1" not in tool_call_ids(messages)
        assert "c2" in tool_call_ids(messages), "同批没被扫的调用不能被连带清掉"
        assert kept_result.seq not in swept_seqs_from(log.events_for("root"))
        assert "要留的内容" in repr(messages)


class TestPriority:
    def test_superseded_is_swept_before_similar(self) -> None:
        """优先清"竞争性内容"：已被取代的 > 相似的（ADR-0014 决定 3）。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file")
        superseded = result(log, "c1", "read_file", BIG)
        propose(log, "c2", "read_file")
        similar = result(log, "c2", "read_file", BIG)
        mark(log, superseded.seq, kind="superseded")
        mark(log, similar.seq, kind="similar")
        for index in range(12):
            propose(log, f"n{index}", "read_file")
            result(log, f"n{index}", "read_file", TINY)

        ordered = sweepable_seqs(log.events_for("root"))

        assert ordered.index(superseded.seq) < ordered.index(similar.seq)


class TestPlanSweepIsPure:
    def test_plan_does_not_write_to_the_log(self) -> None:
        log, _dead = sweepable_log()
        before = len(log.all_events())
        plan_sweep(log.events_for("root"))
        assert len(log.all_events()) == before, "plan_sweep 是纯函数，不写日志"

    def test_module_level_should_sweep_matches_ledger(self) -> None:
        log, dead = sweepable_log()
        ledger = project_rent(log, "root")
        assert should_sweep(ledger, dead.seq) == ledger.should_sweep(dead.seq)


class TestCompactingAssemblerWiresEverything:
    def test_assembler_marks_and_sweeps_without_touching_the_loop(self) -> None:
        """压缩触发在装配器里（原则 1）：循环只调 assemble()。

        **仿真真实时序**：标记在装配时落账，租金从标记之后的模型调用开始累积。
        不能先在日志里堆完所有调用再第一次装配——那等价于"标记时已经历 14 次调用"
        （旧实现按目标事件之后算调用次数，会误把标记前的调用也收租）。
        """
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py"}')
        result(log, "c1", "read_file", "第一版" + BIG, path=Path("/tmp/a.py"))
        propose(log, "c2", "read_file", '{"path": "a.py"}')
        result(log, "c2", "read_file", "第二版" + BIG, path=Path("/tmp/a.py"))
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )
        # 第一次装配：标记落账，但此时还没有任何"标记之后的模型调用"→租金 0。
        assembler.assemble(log, "root", SPEC, ())
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert marks, "装配器应先跑确定性标记器"
        assert not [
            e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)
        ], "标记刚落账、租金为 0 时不该清扫"

        for index in range(14):
            propose(log, f"n{index}", "read_file", '{"path": "x.py"}')
            result(log, f"n{index}", "read_file", TINY, path=Path("/tmp/x.py"))

        request = assembler.assemble(log, "root", SPEC, ())

        summaries = [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)]
        assert summaries, "租金付满后应发生清扫"
        assert "第一版" not in repr(request.messages), "被取代的旧读不该再进请求"
        assert "第二版" in repr(request.messages), "新读必须留着"
        assert dangling(request.messages) == []

    def test_rent_starts_after_the_mark_lands(self) -> None:
        """标记之前的调用不收租金——否则在旧日志上补跑标记会立刻误扫。

        场景：目标早已死掉、模型又调用了 15 次，**之后**才补上标记；
        租金应从标记落账（seq 更大）起算为 0，而不是把 15 次历史调用算进来。
        """
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file")
        dead = result(log, "c1", "read_file", BIG, path=Path("/tmp/a.py"))
        # 后续内容必须有非零 token 估算，否则买断价为 0（"尾部条目"可零成本立即扫）。
        meaningful = "小输出内容" * 10
        for index in range(15):
            propose(log, f"n{index}", "read_file")
            result(log, f"n{index}", "read_file", meaningful)
        mark(log, dead.seq, paths=(Path("/tmp/a.py"),))

        entry = project_rent(log, "root").entries[dead.seq]
        assert entry.calls_since_marked == 0, "标记之后的模型调用次数才是租金基数"
        decision, summary = sweep_context(log, "root")
        assert decision.is_empty and summary is None

    def test_model_sweep_paths_fall_back_to_result_metadata(self) -> None:
        """模型显式标记的 paths 可能为空：清扫摘要仍要从工具结果 metadata 取路径。"""
        from meteor.types import SweepRequestedEvent

        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file")
        dead = result(log, "c1", "read_file", BIG, path=Path("/tmp/a.py"))
        log.append(
            SweepRequestedEvent(
                agent_id="root", requested_seqs=(dead.seq,), reason="模型点名"
            )
        )

        decision, summary = sweep_context(log, "root", trigger="model_self")

        assert dead.seq in decision.swept_seqs
        assert summary is not None
        assert summary.paths == (Path("/tmp/a.py"),), (
            "路径必须来自被扫工具结果的 metadata——否则模型自管下活锁检测失明"
        )

    def test_saved_tokens_only_counts_dropped_call_blocks(self) -> None:
        """同一条助手消息里保留的正文与其它调用不该算进"节省的 token"。"""
        from meteor.types import SweepRequestedEvent

        log = InMemoryLog()
        user(log, "任务")
        args_dead = '{"path": "a.py", "note": "' + "x" * 80 + '"}'
        args_keep = '{"path": "b.py", "note": "' + "y" * 80 + '"}'
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant(
                    "保留正文" * 20,
                    tool_calls=(
                        ToolCallBlock(id="c1", name="read_file", arguments_raw=args_dead),
                        ToolCallBlock(id="c2", name="read_file", arguments_raw=args_keep),
                    ),
                ),
                finish_reason="tool_calls",
            )
        )
        dead = result(log, "c1", "read_file", BIG, path=Path("/tmp/a.py"))
        result(log, "c2", "read_file", TINY, path=Path("/tmp/b.py"))
        log.append(
            SweepRequestedEvent(
                agent_id="root", requested_seqs=(dead.seq,), reason="只清一条"
            )
        )

        _decision, summary = sweep_context(log, "root", trigger="model_self")

        assert summary is not None
        expected = len(BIG) // 4 + len(args_dead) // 4
        assert summary.saved_tokens_estimate == expected, (
            "只算被扫结果 + 被丢掉的调用块参数，不能把保留正文/另一个调用算进去"
        )

    def test_default_assembler_never_writes(self) -> None:
        """不带压缩的装配器只投影——日志一条都不多。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py"}')
        result(log, "c1", "read_file", "内容", path=Path("/tmp/a.py"))
        before = len(log.all_events())
        DefaultContextAssembler().assemble(log, "root", SPEC, ())
        assert len(log.all_events()) == before

    def test_read_only_view_is_never_written_to(self) -> None:
        """只读分叉视图上装配器不能写日志（否则抛错打断对话）。

        场景刻意造得**会产生标记**（同一路径读两次）：否则标记器本就无事件可追加，
        这条用例就是空转——``ForkView.append`` 抛不抛错都测不出来。
        """
        from meteor.context.fork import ForkView

        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py"}')
        result(log, "c1", "read_file", "第一版", path=Path("/tmp/a.py"))
        propose(log, "c2", "read_file", '{"path": "a.py"}')
        result(log, "c2", "read_file", "第二版", path=Path("/tmp/a.py"))
        # 前提：在可写日志上，同一场景确实会产生标记与清扫。
        writable = InMemoryLog()
        for event in log.all_events():
            writable.append(event)
        CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        ).assemble(
            writable, "root", SPEC, ()
        )
        assert len(writable.all_events()) > len(log.all_events()), "前提：可写日志上确实记了账"

        view = ForkView(log.all_events())
        request = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        ).assemble(
            view, "root", SPEC, ()
        )

        assert request.messages, "只读视图上投影照常工作"
        assert len(view.all_events()) == len(log.all_events()), "视图里一条都不能多"

    def test_mark_context_is_idempotent_under_repeated_assembly(self) -> None:
        """重复装配不重复标记（标记幂等，账本不虚增）。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py"}')
        result(log, "c1", "read_file", "第一版", path=Path("/tmp/a.py"))
        propose(log, "c2", "read_file", '{"path": "a.py"}')
        result(log, "c2", "read_file", "第二版", path=Path("/tmp/a.py"))

        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )
        assembler.assemble(log, "root", SPEC, ())
        first = len([e for e in log.all_events() if isinstance(e, ContextMarkedEvent)])
        assembler.assemble(log, "root", SPEC, ())
        second = len([e for e in log.all_events() if isinstance(e, ContextMarkedEvent)])
        assert first == second == 1

    def test_mark_context_helper_still_available(self) -> None:
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py"}')
        result(log, "c1", "read_file", "v1", path=Path("/tmp/a.py"))
        propose(log, "c2", "read_file", '{"path": "a.py"}')
        result(log, "c2", "read_file", "v2", path=Path("/tmp/a.py"))
        assert len(mark_context(log, "root")) == 1


class TestSummaryNeverLies:
    """提示里说的"清掉了什么"必须与投影实际跳过的一致。

    投影器只跳**工具结果**（另一半提议按 ``tool_call_id`` 过滤）。摘要若声称清掉了
    别的东西（被改过的日志、手工构造的样例），投影器跳不了它——**不抛异常**
    （投影是每轮的热路径），但提示按**实际跳过数**报，不让模型以为某段历史没了。
    """

    def test_sweep_only_ever_writes_tool_result_seqs(self) -> None:
        """正向：真实清扫写出的摘要，扫掉的一定全是工具结果。"""
        log, dead = sweepable_log()
        _decision, summary = sweep_context(log, "root")

        assert summary is not None
        results = {e.seq for e in log.all_events() if isinstance(e, ToolResultEvent)}
        assert set(summary.swept_seqs) <= results, "摘要只能声称清掉工具结果"
        assert dead.seq in summary.swept_seqs

    def test_notice_reports_real_skips_when_summary_overclaims(self) -> None:
        """反向：摘要声称扫掉了用户消息——照常投影，但提示只报实际跳过的条数。"""
        log = InMemoryLog()
        user_message = log.append(
            UserMessageEvent(agent_id="root", message=Message.user("任务一"))
        )
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant("回答一"), finish_reason="stop"
            )
        )
        log.append(
            CompactionSummaryEvent(
                agent_id="root", swept_seqs=(user_message.seq,), reason="被改过的摘要"
            )
        )

        messages = projected(log)  # 不抛异常：投影是每轮的热路径

        assert [m.role for m in messages] == ["user", "assistant", "harness"]
        assert "任务一" in repr(messages), "跳不了的东西照常投影（不假装它没了）"
        notice = messages[-1].text
        assert "清掉了 0 条" in notice, f"提示必须按实际跳过数报，实际为：{notice}"

    def test_notice_counts_real_tool_results(self) -> None:
        """正常情况：提示里的条数等于真实跳过的工具结果数。"""
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        swept = swept_seqs_from(log.events_for("root"))

        notice = projected(log)[-1].text

        assert f"清掉了 {len(swept)} 条" in notice

    def test_compaction_off_projects_everything(self) -> None:
        """关掉压缩开关时不做任何跳过（调试对比用）。"""
        log, _dead = sweepable_log()
        sweep_context(log, "root")
        assert "大输出内容" in repr(projected(log, apply_compaction=False))


class TestMarkedTargetsMustBeToolResults:
    """标记指向不存在或非工具结果的事件时，源头就不该把它算进"该扫的"。"""

    def test_mark_on_nonexistent_seq_is_never_swept(self) -> None:
        log, _dead = sweepable_log()
        mark(log, 9999)  # 日志里没有这个序号

        decision, summary = sweep_context(log, "root")

        assert summary is not None  # 真实存在的标记照常清扫
        assert 9999 not in decision.swept_seqs, "不存在的序号不能进摘要"

    def test_mark_on_a_user_message_is_never_swept(self) -> None:
        """用户消息的 token 估算为 0，但"之后没有内容"时 0 ≥ 0 也成立——必须显式挡掉。"""
        log = InMemoryLog()
        user_message = log.append(
            UserMessageEvent(agent_id="root", message=Message.user("任务"))
        )
        mark(log, user_message.seq)  # 标记用户消息，且它之后没有任何内容

        assert sweepable_seqs(log.events_for("root")) == ()
        decision, summary = sweep_context(log, "root")
        assert decision.is_empty and summary is None

    def test_model_request_on_a_user_message_is_never_swept(self) -> None:
        from meteor.types import SweepRequestedEvent

        log = InMemoryLog()
        user_message = log.append(
            UserMessageEvent(agent_id="root", message=Message.user("任务"))
        )
        propose(log, "c1", "read_file")
        result(log, "c1", "read_file", BIG)
        log.append(
            SweepRequestedEvent(
                agent_id="root", requested_seqs=(user_message.seq,), reason="扫用户消息"
            )
        )

        decision, summary = sweep_context(log, "root", trigger="model_self")

        assert decision.is_empty and summary is None


class TestSavedTokensMatchesProjection:
    """摘要里的 ``saved_tokens_estimate`` 必须与投影实际少带的内容一致。

    装配器跳过工具结果时会按 ``tool_call_id`` 一起丢掉配对的提议（否则悬空），
    所以估算必须把提议算进去——漏算会让摘要里的数字比实际省下的少，调试时误导人。
    """

    def _request_size(self, log: InMemoryLog, *, apply_compaction: bool) -> int:
        from meteor.types import TextBlock, ToolCallBlock, ToolResultBlock

        request = DefaultContextAssembler(apply_compaction=apply_compaction).assemble(
            log, "root", SPEC, ()
        )
        total = 0
        for message in request.messages:
            for block in message.content:
                if isinstance(block, TextBlock):
                    total += len(block.text)
                elif isinstance(block, ToolCallBlock):
                    total += len(block.arguments_raw)
                elif isinstance(block, ToolResultBlock):
                    total += len(block.content)
        return total

    def test_estimate_matches_real_projection_delta(self) -> None:
        log, _dead = sweepable_log()
        _decision, summary = sweep_context(log, "root")

        assert summary is not None
        before = self._request_size(log, apply_compaction=False)
        after = self._request_size(log, apply_compaction=True)
        real_saved_chars = before - after

        # 提示文本本身是压缩后**多出来**的，所以净省 = 扫掉的 - 提示。
        # 估算值按 4 字符 1 token；这里断言它落在"扫掉的内容"量级上，
        # 且与实际投影差同量级（提示那一条会抵消一部分）。
        assert real_saved_chars > 0, "压缩后的请求必须真的更小"
        estimated_chars = summary.saved_tokens_estimate * 4
        assert estimated_chars >= real_saved_chars, (
            f"估算（{estimated_chars} 字符）不该小于实际净省（{real_saved_chars}）"
            "——否则摘要低报了省下的量"
        )

    def test_estimate_includes_the_paired_proposal(self) -> None:
        """单看一条被扫结果 + 它的提议：估算必须两者都算。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1", "read_file", '{"path": "a.py", "limit": 200}')
        dead = result(log, "c1", "read_file", BIG, path=Path("/tmp/a.py"))
        mark(log, dead.seq)
        for index in range(12):
            propose(log, f"n{index}", "read_file", "{}")
            result(log, f"n{index}", "read_file", TINY)

        _decision, summary = sweep_context(log, "root")

        assert summary is not None
        # 用公开的账本接口核对：被扫结果 + 配对提议的 token 之和。
        # 提议的序号在结果之前、且带同一个 tool_call_id。
        proposal = next(
            e
            for e in log.all_events()
            if isinstance(e, AssistantMessageEvent)
            and any(call.id == "c1" for call in e.message.tool_calls)
        )
        result_tokens = len(dead.result.content) // 4
        proposal_chars = proposal.message.text + "".join(
            call.arguments_raw for call in proposal.message.tool_calls
        )
        proposal_tokens = max(1, len(proposal_chars) // 4)

        assert summary.saved_tokens_estimate == result_tokens + proposal_tokens, (
            "提议的参数必须算进估算，否则摘要低报省下的量"
        )
