"""M4-5 活锁检测：压缩 → 重读 → 再压缩（ADR-0014 决定 4）。

要堵的坑（2612.29384 实测）：压缩丢掉模型需要的文件 → 模型重读 → 又触发压缩
→ 丢掉另一个文件 → 无限循环。六个已发布 harness 里四个转到超时、两个撞步数上限，
有一次发了 1.32 亿输入 token 却没有结果。

四条必须成立的：

* **活锁不发散**（最高验收标准 2）：构造"压缩 → 重读 → 又压缩"场景，
  2 轮内发提示并暂停，不会无限循环（用步数上限断言）；
* **不误报**：正常"改了文件再读一遍"（没有压缩事件）不触发；
* **只认精确路径**：``read_file`` 的 ``metadata["path"]`` 精确匹配；
  ``bash`` 绕道读不做判断——诚实的盲区；
* **暂停后恢复**：下一轮或用户介入后清扫重新可用，不会永久卡死。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.livelock import (
    DEFAULT_WITHIN_TURNS,
    active_pauses,
    check_livelock,
    detect_livelock,
    is_paused,
)
from meteor.context.log import InMemoryLog
from meteor.context.sweep import sweep_context
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    HarnessMessageEvent,
    Message,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    UserMessageEvent,
)

SPEC = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))
A_PY = Path("/tmp/a.py")
B_PY = Path("/tmp/b.py")


def user(log: InMemoryLog, text: str) -> None:
    log.append(UserMessageEvent(agent_id="root", message=Message.user(text)))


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


def read_file(log: InMemoryLog, call_id: str, path: Path, content: str = "内容") -> ToolResultEvent:
    return log.append(
        ToolResultEvent(
            agent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id=call_id, content=content, metadata={"path": path}
            ),
        )
    )


def other_tool(
    log: InMemoryLog, call_id: str, name: str, content: str = "out", **metadata: Any
) -> ToolResultEvent:
    return log.append(
        ToolResultEvent(
            agent_id="root",
            name=name,
            result=ToolResultBlock(
                tool_call_id=call_id, content=content, metadata=metadata or None
            ),
        )
    )


def summary(log: InMemoryLog, paths: tuple[Path, ...], swept: tuple[int, ...] = ()) -> None:
    log.append(
        CompactionSummaryEvent(
            agent_id="root", swept_seqs=swept, paths=paths, reason="测试清扫"
        )
    )


class TestDetectsRereadAfterSweep:
    def test_reread_within_two_turns_is_a_hit(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        user(log, "第二轮")
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        hits = detect_livelock(log.events_for("root"))

        assert len(hits) == 1
        assert hits[0].path == A_PY
        assert hits[0].turns_after == 1

    def test_reread_in_the_same_turn_is_a_hit(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        assert detect_livelock(log.events_for("root"))[0].turns_after == 0

    def test_reread_after_window_is_not_a_hit(self) -> None:
        """超过 2 个用户轮次之后的重读不算——那更可能是模型真的又需要它。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        user(log, "第二轮")
        user(log, "第三轮")
        user(log, "第四轮")
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        assert detect_livelock(log.events_for("root")) == ()

    def test_window_is_a_parameter(self) -> None:
        """2 轮是拍的，做成参数（施工单要求）。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        for index in range(4):
            user(log, f"第{index + 2}轮")
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        assert detect_livelock(log.events_for("root")) == ()
        assert len(detect_livelock(log.events_for("root"), within_turns=10)) == 1

    def test_negative_window_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="within_turns"):
            detect_livelock((), within_turns=-1)

    def test_default_window_is_two_turns(self) -> None:
        assert DEFAULT_WITHIN_TURNS == 2


class TestNoFalsePositives:
    def test_reread_without_any_sweep_is_normal(self) -> None:
        """正常"改了文件再读一遍"：没有任何压缩事件，不触发。"""
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c1", "edit_file")
        other_tool(log, "c1", "edit_file", path=A_PY)
        propose(log, "c2")
        read_file(log, "c2", A_PY)

        assert detect_livelock(log.events_for("root")) == ()

    def test_different_path_is_not_a_hit(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", B_PY)
        assert detect_livelock(log.events_for("root")) == ()

    def test_only_exact_path_matches(self) -> None:
        """``Path`` 精确匹配：同名不同目录、子路径都不算同一个文件。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", Path("/tmp/sub/a.py"))
        propose(log, "c2")
        read_file(log, "c2", Path("/tmp/a.py.bak"))
        assert detect_livelock(log.events_for("root")) == ()

    def test_bash_reread_is_an_honest_blind_spot(self) -> None:
        """bash 绕道读（sed / python -c）追踪不到——不假装能覆盖（ADR-0016）。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1", "bash")
        other_tool(log, "c1", "bash", content=A_PY.read_text() if A_PY.exists() else "x",
                   command="sed -n 1,10p /tmp/a.py", path=A_PY)

        assert detect_livelock(log.events_for("root")) == (), "bash 不做判断"

    def test_failed_reread_is_not_a_hit(self) -> None:
        """失败的重读（文件不存在等）不是活锁。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        log.append(
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id="c1",
                    content="错误：文件不存在",
                    is_error=True,
                    metadata={"path": A_PY},
                ),
            )
        )
        assert detect_livelock(log.events_for("root")) == ()

    def test_summary_without_paths_never_hits(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, ())
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        assert detect_livelock(log.events_for("root")) == ()

    def test_reread_before_the_sweep_is_not_a_hit(self) -> None:
        """重读发生在清扫**之前**：那不是压缩诱发的。"""
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        summary(log, (A_PY,))
        assert detect_livelock(log.events_for("root")) == ()


class TestHitEmitsNoticeAndPauses:
    def test_hit_appends_notice_and_pause(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        hits, notices = check_livelock(log, "root")

        assert len(hits) == 1
        assert len(notices) == 1
        assert isinstance(notices[0], HarnessMessageEvent)
        assert "重读了被清理掉的文件" in notices[0].message.text
        assert str(A_PY) in notices[0].message.text

        pauses = [e for e in log.all_events() if isinstance(e, CompactionPausedEvent)]
        assert len(pauses) == 1
        assert pauses[0].paths == (A_PY,)
        assert pauses[0].summary_seq == 2

    def test_notice_is_harness_voice_and_appended_at_the_end(self) -> None:
        """提示走 HarnessMessageEvent，追加在末尾、不改已有消息（原则 4）。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        before = tuple(e.to_dict() for e in log.all_events())

        check_livelock(log, "root")

        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before, "已有事件逐字不变（不打掉前缀缓存）"
        request = DefaultContextAssembler().assemble(log, "root", SPEC, ())
        assert request.messages[-1].role == "harness"

    def test_pause_marker_never_enters_model_context(self) -> None:
        """暂停标记是给清扫器看的内部信号，不进模型上下文。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        check_livelock(log, "root")

        dumped = repr(DefaultContextAssembler().assemble(log, "root", SPEC, ()).messages)
        assert "compaction_paused" not in dumped

    def test_same_sweep_and_path_is_reported_once(self) -> None:
        """同一次清扫的同一路径只提示一次——否则模型每轮都被刷屏。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        first_hits, _ = check_livelock(log, "root")
        propose(log, "c2")
        read_file(log, "c2", A_PY)
        second_hits, notices = check_livelock(log, "root")

        assert len(first_hits) == 1
        assert second_hits == ()
        assert notices == ()

    def test_two_different_paths_are_reported_separately(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY, B_PY))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        propose(log, "c2")
        read_file(log, "c2", B_PY)

        hits, notices = check_livelock(log, "root")

        assert {hit.path for hit in hits} == {A_PY, B_PY}
        assert len(notices) == 2


class TestPauseAndResume:
    def test_sweep_is_blocked_while_paused(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        check_livelock(log, "root")

        assert is_paused(log.events_for("root"))
        decision, written = sweep_context(log, "root")
        assert decision.is_empty and written is None, "暂停期间不扫"
        assert "暂停" in decision.reason

    def test_pause_expires_when_next_user_turn_starts(self) -> None:
        """暂停到本轮结束：下一条用户消息到来即自动失效——不会永久卡死。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        check_livelock(log, "root")
        assert is_paused(log.events_for("root"))

        user(log, "第二轮")

        assert not is_paused(log.events_for("root"))
        assert active_pauses(log.events_for("root")) == ()

    def test_sweep_works_again_after_pause_expires(self) -> None:
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c0")
        dead = read_file(log, "c0", A_PY, content="死内容" * 4000)
        log.append(
            CompactionSummaryEvent(
                agent_id="root", swept_seqs=(), paths=(A_PY,), reason="测试清扫"
            )
        )
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        check_livelock(log, "root")
        user(log, "第二轮")
        from meteor.types import ContextMarkedEvent

        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=dead.seq, kind="superseded", reason="测试"
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            read_file(log, f"n{index}", B_PY, content="ok")

        decision, written = sweep_context(log, "root")

        assert written is not None, "暂停过期后清扫必须重新可用"
        assert dead.seq in decision.swept_seqs

    def test_pause_state_is_recomputed_from_log(self) -> None:
        """暂停不放内存：换一份日志对象重放，结论一样。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        propose(log, "c1")
        read_file(log, "c1", A_PY)
        check_livelock(log, "root")

        replayed = InMemoryLog()
        for event in log.all_events():
            replayed.append(event)

        assert is_paused(replayed.events_for("root")) == is_paused(log.events_for("root"))
        assert detect_livelock(replayed.events_for("root")) == ()


class TestNoDivergence:
    """最高验收标准 2：活锁不发散。"""

    def _compaction_log(self) -> InMemoryLog:
        """一个会诱发活锁的日志：清扫丢掉 a.py，模型随后重读它。"""
        log = InMemoryLog()
        user(log, "第一轮")
        propose(log, "c0")
        dead = read_file(log, "c0", A_PY, content="死内容" * 4000)
        from meteor.types import ContextMarkedEvent

        log.append(
            ContextMarkedEvent(
                agent_id="root",
                target_seq=dead.seq,
                kind="superseded",
                reason="测试",
                paths=(A_PY,),
            )
        )
        for index in range(12):
            propose(log, f"n{index}")
            read_file(log, f"n{index}", B_PY, content="ok")
        return log

    def test_livelock_scenario_stops_within_two_turns(self) -> None:
        """压缩 → 丢文件 → 模型重读 → 又压缩：必须停下来，不无限循环。"""
        log = self._compaction_log()
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )
        max_turns = 6

        pauses = 0
        for turn in range(max_turns):
            user(log, f"第{turn + 2}轮")
            # 模型每一轮都重读被清掉的文件——正是活锁的样子。
            propose(log, f"r{turn}")
            read_file(log, f"r{turn}", A_PY, content="重读内容" * 100)
            assembler.assemble(log, "root", SPEC, ())
            pauses = len(
                [e for e in log.all_events() if isinstance(e, CompactionPausedEvent)]
            )

        summaries = [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)]
        assert pauses >= 1, "活锁必须被发现并暂停"
        assert len(summaries) <= 1, "暂停后不得再反复清扫（否则就是无限循环）"
        assert len(log.all_events()) < 200, "日志不得无界增长"

    def test_turn_bound_is_reached_quickly(self) -> None:
        """命中在 2 个用户轮次内发生——不是拖到第 10 轮才发现。"""
        log = InMemoryLog()
        user(log, "第一轮")
        summary(log, (A_PY,))
        user(log, "第二轮")
        propose(log, "c1")
        read_file(log, "c1", A_PY)

        hits = detect_livelock(log.events_for("root"))

        assert hits and hits[0].turns_after <= DEFAULT_WITHIN_TURNS

    def test_no_infinite_loop_when_model_keeps_rereading(self) -> None:
        """模型每轮都重读：清扫次数有上限，不会烧光 token。"""
        log = self._compaction_log()
        assembler = CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        )

        for turn in range(10):
            user(log, f"第{turn + 2}轮")
            propose(log, f"r{turn}")
            read_file(log, f"r{turn}", A_PY)
            assembler.assemble(log, "root", SPEC, ())

        sweeps = [e for e in log.all_events() if isinstance(e, CompactionSummaryEvent)]
        assert len(sweeps) <= 2, f"清扫发生了 {len(sweeps)} 次——存在发散风险"
