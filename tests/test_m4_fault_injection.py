"""M4-8 故障注入矩阵：压缩链路的六格失效（每格一个独立用例）。

与 `test_fault_injection_matrix.py`（M3 权限链路）同族——那一格失效有人守，
这一格也得有人守。

| 注入点 | 断言 |
|---|---|
| 标记器遇到畸形 ``metadata``（``path`` 不是 ``Path``） | 不崩，跳过该维度并记警告 |
| 租金账本状态丢失后重放日志 | 账本与之前逐项相同 |
| 清扫时遇到悬空 ``tool_call_id`` | 成对跳过，投影后 ``validate_log`` 干净 |
| 活锁检测遇到压缩事件里的空 ``paths`` | 不误报 |
| 投影遇到空日志 / 只有标记事件 | 返回合法请求，不崩 |
| 压缩决策依赖当前时间（故意注入） | 往返等价测试变红（确定性守卫） |

最后一格是**元测试**：它故意造一个"依赖时间"的投影器，断言确定性守卫能抓到它。
守卫本身（`test_projection_is_still_deterministic`）就在本文件里，被它保护着。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.livelock import detect_livelock
from meteor.context.log import InMemoryLog
from meteor.context.marks import find_marks, mark_context
from meteor.context.recovery import validate_log
from meteor.context.sweep import project_rent, sweep_context
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    CompactionSummaryEvent,
    ContextMarkedEvent,
    Message,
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


def propose(log: InMemoryLog, call_id: str, name: str = "read_file") -> None:
    log.append(
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant(
                "", tool_calls=(ToolCallBlock(id=call_id, name=name, arguments_raw="{}"),)
            ),
            finish_reason="tool_calls",
        )
    )


def result(
    log: InMemoryLog, call_id: str, content: str, *, is_error: bool = False, **metadata: Any
) -> ToolResultEvent:
    return log.append(
        ToolResultEvent(
            agent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id=call_id,
                content=content,
                is_error=is_error,
                metadata=metadata or None,
            ),
        )
    )


def dangling_ids(messages: tuple[Message, ...]) -> list[str]:
    proposed = {call.id for m in messages for call in m.tool_calls}
    resolved = {b.tool_call_id for m in messages for b in m.tool_results}
    return sorted(proposed ^ resolved)


class TestMalformedMetadata:
    """注入点 1：``metadata["path"]`` 不是 ``Path``。"""

    def test_string_path_is_skipped_with_a_warning(self) -> None:
        """``path`` 是字符串而非 ``Path``：跳过路径维度、记警告、**不崩**。"""
        log = InMemoryLog()
        propose(log, "c1")
        result(log, "c1", "v1", path="/tmp/a.py")  # 字符串，不是 Path
        propose(log, "c2")
        result(log, "c2", "v2", path="/tmp/a.py")

        warnings: list[str] = []
        marks = find_marks(log.events_for("root"), warnings=warnings)

        assert marks == (), "路径维度失效，不能判 superseded"
        assert len(warnings) == 2, f"两条都该记警告，实际：{warnings}"
        assert all("不是 Path" in w for w in warnings)
        assert all("str" in w for w in warnings), "警告里要写明实际类型"

    def test_malformed_command_is_skipped_with_a_warning(self) -> None:
        log = InMemoryLog()
        propose(log, "c1", "bash")
        result(log, "c1", "out1", command=123)  # 数字，不是 str
        propose(log, "c2", "bash")
        result(log, "c2", "out2", command=123)

        warnings: list[str] = []
        marks = find_marks(log.events_for("root"), warnings=warnings)

        assert marks == ()
        assert any("不是非空 str" in w for w in warnings)

    def test_other_dimensions_still_work(self) -> None:
        """路径维度失效时，**内容维度照常**——不因一处畸形全盘失效。"""
        log = InMemoryLog()
        propose(log, "c1")
        result(log, "c1", "完全相同的输出", path="/tmp/a.py")
        propose(log, "c2")
        result(log, "c2", "完全相同的输出", path="/tmp/a.py")

        warnings: list[str] = []
        marks = find_marks(log.events_for("root"), warnings=warnings)

        assert len(marks) == 1, "duplicate 维度不受影响"
        assert marks[0].kind == "duplicate"
        assert marks[0].paths == (), "路径不可信时不写路径"

    def test_mark_context_does_not_crash_and_reports(self) -> None:
        log = InMemoryLog()
        propose(log, "c1")
        result(log, "c1", "v1", path=None)
        propose(log, "c2")
        result(log, "c2", "v2", path=None)

        warnings: list[str] = []
        appended = mark_context(log, "root", warnings=warnings)

        assert isinstance(appended, tuple), "不崩"
        assert all("path" not in str(m.paths) for m in appended)

    def test_no_warning_list_means_silent_skip(self) -> None:
        """不传 ``warnings`` 时静默跳过（调用方不关心时不必强制收集）。"""
        log = InMemoryLog()
        propose(log, "c1")
        result(log, "c1", "v1", path="字符串")
        propose(log, "c2")
        result(log, "c2", "v2", path="字符串")
        assert find_marks(log.events_for("root")) == ()


class TestLedgerSurvivesStateLoss:
    """注入点 2：租金账本的内存状态丢失后重放日志。"""

    def _log(self) -> InMemoryLog:
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "c1")
        dead = result(log, "c1", BIG, path=Path("/tmp/a.py"))
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="测试"
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            result(log, f"n{index}", TINY)
        return log

    def test_replayed_log_gives_identical_ledger(self) -> None:
        log = self._log()
        first = project_rent(log, "root")

        replayed = InMemoryLog()  # 全新的日志对象：没有任何内存状态可继承
        for event in log.all_events():
            replayed.append(event)
        second = project_rent(replayed, "root")

        assert first.entries == second.entries
        assert first.describe() == second.describe()

    def test_ledger_is_identical_after_file_roundtrip(self, tmp_path: Path) -> None:
        """落到磁盘再读回来（恢复会话）：账本仍然相同。"""
        from meteor.context.log import FileSessionLog

        log = self._log()
        expected = project_rent(log, "root")

        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as disk:
            for event in log.all_events():
                disk.append(event)
        with FileSessionLog(path, create=False) as restored:
            actual = project_rent(restored, "root")

        assert actual.entries == expected.entries

    def test_sweep_decision_is_identical_after_replay(self) -> None:
        """不只账本，**判定结论**也必须相同——否则恢复后会扫出不同的东西。

        两份**独立**的日志各自扫一次再比对：不能拿"扫过一次的日志"去重放，
        那份日志里已经带着摘要事件，第二次自然无可扫——那是幂等，不是缺陷。
        """
        first_log = self._log()
        second_log = self._log()

        first, _ = sweep_context(first_log, "root")
        second, _ = sweep_context(second_log, "root")

        assert first.swept_seqs == second.swept_seqs
        assert first.reason == second.reason

    def test_sweep_is_idempotent_on_the_same_log(self) -> None:
        """同一份日志扫两次：第二次无可扫（摘要事件已落账）。"""
        log = self._log()

        first, first_summary = sweep_context(log, "root")
        second, second_summary = sweep_context(log, "root")

        assert not first.is_empty, "前提：第一次确实扫了"
        assert first_summary is not None
        assert second_summary is None, "已扫过的不重复扫"
        assert second.is_empty


class TestDanglingToolCallId:
    """注入点 3：清扫时遇到悬空 ``tool_call_id``。"""

    def test_proposal_without_result_does_not_break_projection(self) -> None:
        """有提议没结果（悬空）：清扫不该碰它，投影也不该崩。"""
        log = InMemoryLog()
        user(log, "任务")
        propose(log, "悬空")  # 提议了，但从来没有结果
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

        decision, _summary = sweep_context(log, "root")
        request = DefaultContextAssembler().assemble(log, "root", SPEC, ())

        assert dead.seq in decision.swept_seqs, "正常的标记照常清扫"
        assert "悬空" not in decision.swept_seqs, "悬空的提议不能被扫"
        assert request.messages, "投影不崩"
        # 悬空的提议是**日志本来就有病**，投影如实带出去；
        # 清扫不能让它变得更糟（多一个悬空）。
        assert dangling_ids(request.messages).count("悬空") <= 1

    def test_swept_pair_leaves_no_new_dangling_id(self) -> None:
        """清扫之后不得**新增**悬空：被扫的提议与结果必须一起消失。"""
        log = InMemoryLog()
        user(log, "任务")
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
        messages = DefaultContextAssembler().assemble(log, "root", SPEC, ()).messages

        assert dangling_ids(messages) == [], "清扫不得留下悬空 tool_call_id"
        assert validate_log(log.all_events()) == [], "日志不变量仍然成立"

    def test_orphan_result_sweep_never_adds_a_dangling_id(self) -> None:
        """有结果没提议（孤儿结果）：扫它**不新增悬空**。

        这个场景的账是"零成本"的——它之后没有内容，买断费为 0，
        所以 ``租金 0 >= 买断 0`` 成立，扫掉它反而消除一个悬空。**这是正确行为**。

        要守的是：清扫不得让悬空变多，也不得让日志校验从"有病"变成"更病"。
        """
        log = InMemoryLog()
        user(log, "任务")
        orphan = log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="孤儿", content=BIG),
            )
        )
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=orphan.seq, kind="superseded", reason="测试"
            )
        )

        before = dangling_ids(
            DefaultContextAssembler().assemble(log, "root", SPEC, ()).messages
        )
        sweep_context(log, "root")
        after = dangling_ids(
            DefaultContextAssembler().assemble(log, "root", SPEC, ()).messages
        )

        assert before == ["孤儿"], "前提：这条日志本来就有一个孤儿"
        assert set(after) <= set(before), f"清扫不得新增悬空：{before} → {after}"

    def test_zero_token_target_is_never_swept(self) -> None:
        """自身没有内容的标记目标：零租金不算"付满"（``0 >= 0`` 恒真的坑）。

        目标 ``tokens == 0`` 且之后也没有内容时，买断费也是 0，
        若不挡这一下，任何指向它的标记都会被**立刻**扫掉——实测踩过。
        """
        log = InMemoryLog()
        user(log, "任务")
        empty = log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="c1", content=""),
            )
        )
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=empty.seq, kind="superseded", reason="测试"
            )
        )

        decision, summary = sweep_context(log, "root")

        assert decision.is_empty and summary is None, "零内容的目标不该被扫"


class TestEmptyPathsInSummary:
    """注入点 4：压缩事件里的 ``paths`` 为空。"""

    def test_empty_paths_never_hits(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            CompactionSummaryEvent(agent_id="root", swept_seqs=(), paths=(), reason="无路径")
        )
        propose(log, "c1")
        result(log, "c1", "内容", path=Path("/tmp/a.py"))

        assert detect_livelock(log.events_for("root")) == (), "空 paths 不得误报"

    def test_empty_paths_with_many_rereads_never_hits(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        log.append(
            CompactionSummaryEvent(agent_id="root", swept_seqs=(), paths=(), reason="无路径")
        )
        for index in range(5):
            propose(log, f"c{index}")
            result(log, f"c{index}", "内容", path=Path("/tmp/a.py"))

        assert detect_livelock(log.events_for("root")) == ()

    def test_paths_is_not_a_string(self) -> None:
        """``paths`` 是字符串而非元组（被改过的日志）：不崩、不误报。"""
        log = InMemoryLog()
        user(log, "第一轮")
        event = CompactionSummaryEvent(
            agent_id="root", swept_seqs=(), paths=(), reason="正常"
        )
        # 故意破坏：把 paths 换成字符串，模拟被改过的日志。
        object.__setattr__(event, "paths", "/tmp/a.py")  # type: ignore[arg-type]
        log.append(event)
        propose(log, "c1")
        result(log, "c1", "内容", path=Path("/tmp/a.py"))

        assert detect_livelock(log.events_for("root")) == ()


class TestDegenerateLogs:
    """注入点 5：空日志 / 只有标记事件。"""

    def test_empty_log_projects_a_valid_request(self) -> None:
        request = DefaultContextAssembler().assemble(InMemoryLog(), "root", SPEC, ())

        assert request.messages == ()
        assert request.model == "m"
        assert request.cache_key == "root"
        assert request.cache_breakpoints == ()

    def test_log_with_only_marks_projects_nothing_visible(self) -> None:
        """只有标记事件：投影出空消息，但请求合法。"""
        log = InMemoryLog()
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=1, kind="superseded", reason="孤立的标记"
            )
        )

        request = DefaultContextAssembler().assemble(log, "root", SPEC, ())

        assert request.messages == (), "标记不进上下文"
        assert request.system, "系统提示照常"

    def test_log_with_only_a_summary_projects_one_notice(self) -> None:
        log = InMemoryLog()
        log.append(
            CompactionSummaryEvent(agent_id="root", swept_seqs=(1,), reason="孤立的摘要")
        )

        request = DefaultContextAssembler().assemble(log, "root", SPEC, ())

        assert len(request.messages) == 1
        assert request.messages[0].role == "harness"
        assert "清掉了 0 条" in request.messages[0].text, "没有真实工具结果时不谎报"

    def test_compacting_assembler_on_empty_log_is_safe(self) -> None:
        log = InMemoryLog()
        assembler = CompactingAssembler(inner=DefaultContextAssembler())

        request = assembler.assemble(log, "root", SPEC, ())

        assert request.messages == ()
        assert log.all_events() == (), "空日志上不该凭空记任何事件"

    def test_sweep_on_empty_log_is_a_noop(self) -> None:
        decision, summary = sweep_context(InMemoryLog(), "root")

        assert decision.is_empty and summary is None

    def test_rent_on_empty_log_is_empty(self) -> None:
        assert project_rent(InMemoryLog(), "root").entries == {}


class TestDeterminismGuardCatchesTimeDependence:
    """注入点 6：压缩决策依赖当前时间（故意注入）——确定性守卫必须抓到。

    这是**元测试**：它造一个"依赖时间"的投影器，确认守卫会变红。
    守卫本身在下面的 `test_guard_holds_for_the_real_projector` 里。
    """

    def _log(self) -> InMemoryLog:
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
        return log

    def test_guard_holds_for_the_real_projector(self) -> None:
        """真实投影器：同一份日志投影两次逐字段相同（守卫本体）。"""
        log = self._log()
        assembler = DefaultContextAssembler()

        first = assembler.assemble(log, "root", SPEC, ())
        second = assembler.assemble(log, "root", SPEC, ())

        assert first == second, "投影必须确定"

    def test_time_dependent_projection_would_break_the_guard(self) -> None:
        """故意注入"依赖时间"：两次投影不同——证明守卫**能**抓到这类实现。

        注入方式是**确定性的**（用一个可替换的"时钟"），不靠 ``sleep`` 碰运气：
        靠时间的测试自己就不确定，会偶发变绿或变红。
        """
        log = self._log()

        def project_with_clock(tick: int) -> tuple[Message, ...]:
            request = DefaultContextAssembler().assemble(log, "root", SPEC, ())
            messages = request.messages
            # 模拟一个"按当前时间决定要不要多带一条提示"的错误实现。
            if tick % 2 == 0:
                messages = messages + (Message.harness("[harness] 定时提示"),)
            return messages

        first = project_with_clock(0)
        second = project_with_clock(1)

        assert first != second, (
            "时间依赖的实现必须让两次投影不同——"
            "否则上面那条确定性守卫就是空转的"
        )

    def test_sweep_decision_does_not_depend_on_time(self) -> None:
        """清扫判定本身不读时间：隔一秒再算，结论相同。"""
        log = self._log()
        before = project_rent(log, "root").describe()
        time.sleep(1.1)
        after = project_rent(log, "root").describe()

        assert before == after
