"""M5-10 撤销核心：纯函数规划、快照还原、只追加 UndoEvent 与确定性守卫。"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle
from meteor.agent.undo import (
    UndoError,
    UndoPlan,
    apply_undo,
    describe_undo_outcome,
    plan_undo,
)
from meteor.context import validate_log
from meteor.tools import SnapshotStore
from meteor.types import (
    AgentSpec,
    Boundary,
    HarnessMessageEvent,
    TextBlock,
    LogEvent,
    SideEffectEvent,
    SideEffectKind,
    SnapshotEvent,
    UndoEvent,
)


class _NullModel:
    def stream(self, request: Any, cancel: Any) -> Any:  # pragma: no cover
        raise AssertionError("撤销测试不应调用模型")


def _spec(tmp_path: Path) -> AgentSpec:
    return AgentSpec(
        name="root", model="m", boundary=Boundary(workspace=tmp_path)
    )


def _effect(
    seq: int,
    *,
    tool_call_id: str = "c1",
    tool_name: str = "write_file",
    kind: SideEffectKind = "file_write",
    target: str = "/ws/a.txt",
    reversible: bool = True,
    snapshot_ref: str | None = "snap.snap",
    agent_id: str = "root",
) -> SideEffectEvent:
    return SideEffectEvent(
        agent_id=agent_id,
        seq=seq,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        kind=kind,
        target=target,
        reversible=reversible,
        snapshot_ref=snapshot_ref,
    )


def _snap(
    seq: int,
    *,
    tool_call_id: str = "c1",
    path: Path | str | None = None,
    ref: str = "snap.snap",
    existed: bool = True,
    bytes_before: int = 5,
    agent_id: str = "root",
) -> SnapshotEvent:
    resolved_path = Path("/ws/a.txt") if path is None else Path(path)
    return SnapshotEvent(
        agent_id=agent_id,
        seq=seq,
        tool_call_id=tool_call_id,
        path=resolved_path,
        ref=ref,
        existed=existed,
        bytes_before=bytes_before,
    )


def _undo(
    seq: int,
    *,
    restored: tuple[int, ...] = (),
    skipped: tuple[int, ...] = (),
    paths: tuple[Path, ...] = (),
    reason: str = "撤销",
) -> UndoEvent:
    return UndoEvent(
        agent_id="root",
        seq=seq,
        restored=restored,
        skipped=skipped,
        paths=paths,
        reason=reason,
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# 1. plan_undo 纯函数
# --------------------------------------------------------------------------- #


class TestPlanUndo:
    def test_empty_events_returns_empty_plan(self) -> None:
        plan = plan_undo([])
        assert plan == UndoPlan(restorable=(), skipped=(), paths=())
        assert plan.is_empty

    def test_single_restorable_write_uses_snapshot_metadata(self) -> None:
        path = Path("/ws/a.txt")
        events = [_snap(1, path=path), _effect(2, target=str(path))]
        plan = plan_undo(events)
        assert len(plan.restorable) == 1
        target = plan.restorable[0]
        assert target.seq == 2
        assert target.path == path
        assert target.snapshot_ref == "snap.snap"
        assert target.existed is True
        assert target.bytes_before == 5
        assert target.reason == ""
        assert plan.skipped == ()
        assert plan.paths == (path,)

    def test_plan_is_reverse_order_and_deterministic(self) -> None:
        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", path=Path("/ws/a.txt"), ref="a.snap"),
            _effect(2, tool_call_id="c1", target="/ws/a.txt", snapshot_ref="a.snap"),
            _snap(3, tool_call_id="c2", path=Path("/ws/b.txt"), ref="b.snap"),
            _effect(
                4,
                tool_call_id="c2",
                tool_name="edit_file",
                kind="file_edit",
                target="/ws/b.txt",
                snapshot_ref="b.snap",
            ),
        ]
        first = plan_undo(events)
        second = plan_undo(events)
        assert first == second
        assert [t.seq for t in first.restorable] == [4, 2]
        assert [t.path for t in first.restorable] == [Path("/ws/b.txt"), Path("/ws/a.txt")]
        assert first.paths == (Path("/ws/b.txt"), Path("/ws/a.txt"))

    def test_until_seq_is_inclusive(self) -> None:
        events = [
            _snap(1, tool_call_id="c1", ref="a.snap"),
            _effect(2, tool_call_id="c1", snapshot_ref="a.snap"),
            _snap(3, tool_call_id="c2", ref="b.snap", path=Path("/ws/b")),
            _effect(4, tool_call_id="c2", snapshot_ref="b.snap", target="/ws/b"),
        ]
        plan = plan_undo(events, until_seq=2)
        assert [t.seq for t in plan.restorable] == [2]
        plan_zero = plan_undo(events, until_seq=0)
        assert plan_zero.is_empty

    def test_last_n_counts_only_restorable_effects(self) -> None:
        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", ref="a.snap"),
            _effect(2, tool_call_id="c1", snapshot_ref="a.snap"),
            _effect(
                3,
                tool_call_id="b1",
                tool_name="bash",
                kind="process_spawn",
                target="echo hi",
                reversible=False,
                snapshot_ref=None,
            ),
            _snap(4, tool_call_id="c2", ref="b.snap", path=Path("/ws/b.txt")),
            _effect(
                5,
                tool_call_id="c2",
                snapshot_ref="b.snap",
                target="/ws/b.txt",
                tool_name="edit_file",
                kind="file_edit",
            ),
        ]
        plan = plan_undo(events, last_n=1)
        assert [t.seq for t in plan.restorable] == [5]
        # 只撤销最近 1 条可逆项：更早的 bash（seq=3）不在本次窗口内。
        assert plan.skipped == ()

        plan_two = plan_undo(events, last_n=2)
        assert [t.seq for t in plan_two.restorable] == [5, 2]
        assert [t.seq for t in plan_two.skipped] == [3]

    def test_last_n_stops_when_window_reaches_requested_restorables(self) -> None:
        events = [
            _effect(1, tool_call_id="b1", tool_name="bash", kind="process_spawn", target="ls", reversible=False, snapshot_ref=None),
            _snap(2, tool_call_id="c1", ref="a.snap"),
            _effect(3, tool_call_id="c1", snapshot_ref="a.snap"),
            _effect(4, tool_call_id="b2", tool_name="bash", kind="process_spawn", target="pwd", reversible=False, snapshot_ref=None),
        ]
        plan = plan_undo(events, last_n=1)
        # 逆序扫描：先遇到 seq=4（跳过），再 seq=3（可还原，达到 N=1 停止）；
        # 更早的 seq=1 不在窗口内，不报告。
        assert [t.seq for t in plan.restorable] == [3]
        assert [t.seq for t in plan.skipped] == [4]

    def test_process_spawn_is_skipped_with_reason(self) -> None:
        events = [
            _effect(
                1,
                tool_call_id="b1",
                tool_name="bash",
                kind="process_spawn",
                target="rm -rf tmp",
                reversible=False,
                snapshot_ref=None,
            )
        ]
        plan = plan_undo(events)
        assert plan.restorable == ()
        assert len(plan.skipped) == 1
        assert plan.skipped[0].seq == 1
        assert plan.skipped[0].path is None
        assert "不可逆" in plan.skipped[0].reason
        assert plan.paths == ()

    def test_write_without_snapshot_is_skipped_with_path(self) -> None:
        events = [
            _effect(1, target="/ws/a.txt", reversible=False, snapshot_ref=None)
        ]
        plan = plan_undo(events)
        assert plan.restorable == ()
        assert plan.skipped[0].path == Path("/ws/a.txt")
        assert "没有写前快照" in plan.skipped[0].reason
        assert plan.paths == (Path("/ws/a.txt"),)

    def test_missing_snapshot_event_is_skipped(self) -> None:
        events = [_effect(1, target="/ws/a.txt", snapshot_ref="ghost.snap")]
        plan = plan_undo(events)
        assert plan.restorable == ()
        assert plan.skipped[0].seq == 1
        assert "缺失" in plan.skipped[0].reason
        assert plan.skipped[0].path == Path("/ws/a.txt")

    def test_mismatched_snapshot_ref_is_skipped(self) -> None:
        events = [
            _snap(1, ref="old.snap"),
            _effect(2, snapshot_ref="new.snap"),
        ]
        plan = plan_undo(events)
        assert plan.restorable == ()
        assert plan.skipped[0].seq == 2
        assert "不一致" in plan.skipped[0].reason

    def test_snapshot_is_matched_before_side_effect_not_after(self) -> None:
        """同一 tool_call_id 被复用时，应按时间顺序配对它**之前**最近的快照。"""
        path = Path("/ws/a.txt")
        events = [
            _snap(1, tool_call_id="c1", ref="first.snap", path=path),
            _effect(2, tool_call_id="c1", snapshot_ref="first.snap", target=str(path)),
            _snap(3, tool_call_id="c1", ref="second.snap", path=path, existed=False, bytes_before=0),
            _effect(4, tool_call_id="c1", snapshot_ref="second.snap", target=str(path)),
        ]
        plan = plan_undo(events)
        assert [(t.seq, t.snapshot_ref, t.existed) for t in plan.restorable] == [
            (4, "second.snap", False),
            (2, "first.snap", True),
        ]

    def test_already_accounted_effects_are_not_repeated(self) -> None:
        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", ref="a.snap"),
            _effect(2, tool_call_id="c1", snapshot_ref="a.snap"),
            _undo(3, restored=(2,)),
        ]
        plan = plan_undo(events)
        assert plan.is_empty
        assert plan.restorable == () and plan.skipped == ()

    def test_skipped_effects_are_accounted_too(self) -> None:
        events: list[LogEvent] = [
            _effect(
                1,
                tool_call_id="b1",
                tool_name="bash",
                kind="process_spawn",
                target="ls",
                reversible=False,
                snapshot_ref=None,
            ),
            _undo(2, skipped=(1,)),
        ]
        assert plan_undo(events).is_empty

    def test_existing_undo_does_not_hide_later_effects(self) -> None:
        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", ref="a.snap"),
            _effect(2, tool_call_id="c1", snapshot_ref="a.snap"),
            _undo(3, restored=(2,)),
            _snap(4, tool_call_id="c2", ref="b.snap", path=Path("/ws/b.txt")),
            _effect(5, tool_call_id="c2", snapshot_ref="b.snap", target="/ws/b.txt"),
        ]
        plan = plan_undo(events)
        assert [t.seq for t in plan.restorable] == [5]

    def test_both_filters_rejected(self) -> None:
        with pytest.raises(UndoError, match="二选一"):
            plan_undo([], until_seq=1, last_n=1)

    @pytest.mark.parametrize("value", [0, -1, True])
    def test_invalid_last_n_rejected(self, value: Any) -> None:
        with pytest.raises(UndoError, match="last_n"):
            plan_undo([], last_n=value)

    @pytest.mark.parametrize("value", [-1, True])
    def test_invalid_until_seq_rejected(self, value: Any) -> None:
        with pytest.raises(UndoError, match="until_seq"):
            plan_undo([], until_seq=value)

    def test_multi_agent_events_sorted_and_grouped_by_snapshot_key(self) -> None:
        events = [
            _snap(2, tool_call_id="c1", ref="sub.snap", path=Path("/ws/sub"), agent_id="sub"),
            _effect(1, tool_call_id="c1", snapshot_ref="root.snap", target="/ws/root"),
        ]
        # 同一 tool_call_id 在两个智能体里不同：缺少 root 的 SnapshotEvent → 跳过；
        # sub 有 SnapshotEvent 但没有 seq=3 的 effect 也无关。
        plan = plan_undo(events)
        assert plan.restorable == ()
        assert plan.skipped[0].seq == 1
        assert "缺失" in plan.skipped[0].reason


# --------------------------------------------------------------------------- #
# 2. apply_undo 还原语义
# --------------------------------------------------------------------------- #


class TestApplyUndo:
    def _store_with(self, tmp_path: Path) -> SnapshotStore:
        return SnapshotStore(tmp_path / "snapshots")

    def test_restores_existing_file_byte_exact_and_deletes_created(
        self, tmp_path: Path
    ) -> None:
        store = self._store_with(tmp_path)
        existing = tmp_path / "a.txt"
        existing.write_bytes(b"original\x00\n")
        snap_existing = store.capture(existing, "c1")
        existing.write_bytes(b"changed\n")

        created = tmp_path / "new.txt"
        snap_created = store.capture(created, "c2")
        created.write_bytes(b"created content\n")

        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", path=existing, ref=snap_existing.ref, existed=True, bytes_before=snap_existing.bytes_before),
            _effect(2, tool_call_id="c1", snapshot_ref=snap_existing.ref, target=str(existing)),
            _snap(3, tool_call_id="c2", path=created, ref=snap_created.ref, existed=False, bytes_before=0),
            _effect(4, tool_call_id="c2", snapshot_ref=snap_created.ref, target=str(created)),
        ]
        plan = plan_undo(events)
        outcome = apply_undo(store, plan, ran_by="test")
        assert outcome.failed == ()
        assert outcome.skipped == ()
        assert [t.seq for t in outcome.restored] == [4, 2]
        assert existing.read_bytes() == b"original\x00\n"
        assert not created.exists(), "existed=False 的快照撤销时删除新建文件"
        assert outcome.restored_seqs == (4, 2)
        assert outcome.ran_by == "test"
        assert outcome.event is None

    def test_missing_snapshot_is_skipped_without_stopping_others(
        self, tmp_path: Path
    ) -> None:
        store = self._store_with(tmp_path)
        good = tmp_path / "good.txt"
        bad = tmp_path / "bad.txt"
        good.write_text("good old", encoding="utf-8")
        bad.write_text("bad old", encoding="utf-8")
        snap_good = store.capture(good, "c1")
        snap_bad = store.capture(bad, "c2")
        good.write_text("good new", encoding="utf-8")
        bad.write_text("bad new", encoding="utf-8")
        (store.root / snap_bad.ref).unlink()

        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", path=good, ref=snap_good.ref, existed=True, bytes_before=snap_good.bytes_before),
            _effect(2, tool_call_id="c1", snapshot_ref=snap_good.ref, target=str(good)),
            _snap(3, tool_call_id="c2", path=bad, ref=snap_bad.ref, existed=True, bytes_before=snap_bad.bytes_before),
            _effect(4, tool_call_id="c2", snapshot_ref=snap_bad.ref, target=str(bad)),
        ]
        outcome = apply_undo(store, plan_undo(events), ran_by="test")
        assert outcome.restored_seqs == (2,), "后一项缺失快照不影响更早的项"
        assert [f.target.seq for f in outcome.failed] == [4]
        assert [t.seq for t in outcome.skipped] == [4]
        assert "快照缺失" in outcome.skipped[0].reason
        assert good.read_text(encoding="utf-8") == "good old"
        assert bad.read_text(encoding="utf-8") == "bad new"

    def test_restore_path_mismatch_fails_without_touching_file(
        self, tmp_path: Path
    ) -> None:
        store = self._store_with(tmp_path)
        target = tmp_path / "a.txt"
        other = tmp_path / "other.txt"
        target.write_text("old", encoding="utf-8")
        snap = store.capture(target, "c1")
        target.write_text("new", encoding="utf-8")

        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", path=other, ref=snap.ref, existed=True, bytes_before=3),
            _effect(2, tool_call_id="c1", snapshot_ref=snap.ref, target=str(other)),
        ]
        outcome = apply_undo(store, plan_undo(events), ran_by="test")
        assert outcome.restored == ()
        assert [f.target.seq for f in outcome.failed] == [2]
        assert "不一致" in outcome.failed[0].error
        assert target.read_text(encoding="utf-8") == "new"
        assert not other.exists()

    def test_store_none_marks_restorable_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "a.txt"
        events = [
            _snap(1, path=path),
            _effect(2, target=str(path)),
        ]
        outcome = apply_undo(None, plan_undo(events), ran_by="test")
        assert outcome.restored == ()
        assert [f.target.seq for f in outcome.failed] == [2]
        assert "没有可用的快照存储" in outcome.failed[0].error
        assert [t.seq for t in outcome.skipped] == [2]

    def test_skip_order_is_reverse_and_deduped(self) -> None:
        events = [
            _effect(1, tool_call_id="b1", tool_name="bash", kind="process_spawn", target="a", reversible=False, snapshot_ref=None),
            _effect(2, tool_call_id="b2", tool_name="bash", kind="process_spawn", target="b", reversible=False, snapshot_ref=None),
        ]
        outcome = apply_undo(None, plan_undo(events), ran_by="test")
        assert [t.seq for t in outcome.restored] == []
        assert [t.seq for t in outcome.skipped] == [2, 1]
        assert outcome.failed == ()

    def test_describe_outcome(self, tmp_path: Path) -> None:
        store = self._store_with(tmp_path)
        path = tmp_path / "a.txt"
        path.write_text("old", encoding="utf-8")
        snap = store.capture(path, "c1")
        path.write_text("new", encoding="utf-8")
        events: list[LogEvent] = [
            _snap(1, tool_call_id="c1", path=path, ref=snap.ref),
            _effect(2, tool_call_id="c1", snapshot_ref=snap.ref, target=str(path)),
            _effect(3, tool_call_id="b1", tool_name="bash", kind="process_spawn", target="echo hi", reversible=False, snapshot_ref=None),
        ]
        outcome = apply_undo(store, plan_undo(events), ran_by="test")
        text = describe_undo_outcome(outcome)
        assert "已还原 1 项" in text
        assert "跳过 1 项" in text
        assert "seq=2" in text and "seq=3" in text
        assert str(path) in text

    def test_describe_empty(self) -> None:
        outcome = apply_undo(None, plan_undo([]), ran_by="test")
        assert describe_undo_outcome(outcome) == "没有可撤销的副作用。"

    def test_describe_includes_failures(self, tmp_path: Path) -> None:
        path = tmp_path / "a.txt"
        events = [_snap(1, path=path), _effect(2, target=str(path))]
        outcome = apply_undo(None, plan_undo(events), ran_by="test")
        text = describe_undo_outcome(outcome)
        assert "失败 1 项" in text
        assert "没有可用的快照存储" in text


# --------------------------------------------------------------------------- #
# 3. AgentHandle.undo 与只追加 UndoEvent
# --------------------------------------------------------------------------- #


class TestAgentUndo:
    def _agent(self, tmp_path: Path, *, with_store: bool = True) -> AgentHandle:
        store = SnapshotStore(tmp_path / "snapshots") if with_store else None
        return AgentHandle(
            id="root",
            spec=_spec(tmp_path),
            model=cast(Any, _NullModel()),
            tools=cast(Any, None),
            snapshot_store=store,
        )

    async def test_undo_appends_undo_event_then_harness_notice(self, tmp_path: Path) -> None:
        agent = self._agent(tmp_path)
        target = tmp_path / "a.txt"
        target.write_text("start\n", encoding="utf-8")
        assert agent.snapshot_store is not None
        snap = agent.snapshot_store.capture(target, "c1")
        agent.log.append(
            SnapshotEvent(
                agent_id="root", tool_call_id="c1", path=target, ref=snap.ref,
                existed=True, bytes_before=snap.bytes_before,
            )
        )
        effect = agent.log.append(
            SideEffectEvent(
                agent_id="root", tool_call_id="c1", tool_name="write_file",
                kind="file_write", target=str(target), reversible=True,
                snapshot_ref=snap.ref,
            )
        )
        target.write_text("changed\n", encoding="utf-8")
        before_prefix = [event.to_dict() for event in agent.log.all_events()]

        outcome = agent.undo(last_n=1, reason="用户要求撤销")

        assert target.read_text(encoding="utf-8") == "start\n"
        assert outcome.restored_seqs == (effect.seq,)
        assert outcome.event is not None
        assert outcome.event.reason == "用户要求撤销"
        assert outcome.event.restored == (effect.seq,)
        assert outcome.event.skipped == ()
        assert outcome.event.paths == (target,)
        after = agent.log.all_events()
        assert [e.to_dict() for e in after[: len(before_prefix)]] == before_prefix, (
            "撤销不能改写日志前缀，只能追加"
        )
        # 撤销事件在前，给模型的提示在后；前缀一条不改。
        assert len(after) == len(before_prefix) + 2
        assert isinstance(after[-2], UndoEvent)
        assert isinstance(after[-1], HarnessMessageEvent)
        assert after[-1].message.role == "harness"
        notice_text = "".join(
            block.text for block in after[-1].message.content if isinstance(block, TextBlock)
        )
        assert str(target) in notice_text
        assert validate_log(after) == []

    async def test_noop_undo_appends_undo_event_without_notice(self, tmp_path: Path) -> None:
        agent = self._agent(tmp_path)
        before = len(agent.log.all_events())

        outcome = agent.undo(last_n=1)

        assert outcome.restored == ()
        after = agent.log.all_events()
        assert len(after) == before + 1
        assert isinstance(after[-1], UndoEvent), "磁盘没变，不需要提示模型"

    async def test_repeated_undo_is_noop(self, tmp_path: Path) -> None:
        agent = self._agent(tmp_path)
        target = tmp_path / "a.txt"
        target.write_text("start\n", encoding="utf-8")
        assert agent.snapshot_store is not None
        snap = agent.snapshot_store.capture(target, "c1")
        agent.log.append(
            SnapshotEvent(agent_id="root", tool_call_id="c1", path=target, ref=snap.ref, existed=True, bytes_before=snap.bytes_before)
        )
        agent.log.append(
            SideEffectEvent(agent_id="root", tool_call_id="c1", tool_name="write_file", kind="file_write", target=str(target), reversible=True, snapshot_ref=snap.ref)
        )
        target.write_text("changed\n", encoding="utf-8")

        first = agent.undo(last_n=1)
        assert first.restored_seqs == (2,)
        second = agent.undo(last_n=1)
        assert second.restored == ()
        assert second.skipped == ()
        assert second.event is not None
        assert second.event.restored == ()
        assert second.event.skipped == ()
        assert "没有可撤销项" in second.event.reason
        assert target.read_text(encoding="utf-8") == "start\n"
        assert validate_log(agent.log.all_events()) == []

    async def test_undo_without_store_records_failure_as_skipped(self, tmp_path: Path) -> None:
        agent = self._agent(tmp_path, with_store=False)
        target = tmp_path / "a.txt"
        target.write_text("start\n", encoding="utf-8")
        agent.log.append(
            SnapshotEvent(agent_id="root", tool_call_id="c1", path=target, ref="x.snap", existed=True, bytes_before=6)
        )
        effect = agent.log.append(
            SideEffectEvent(agent_id="root", tool_call_id="c1", tool_name="write_file", kind="file_write", target=str(target), reversible=True, snapshot_ref="x.snap")
        )
        target.write_text("changed\n", encoding="utf-8")
        outcome = agent.undo()
        assert outcome.restored == ()
        assert outcome.event is not None
        assert outcome.event.restored == ()
        assert outcome.event.skipped == (effect.seq,)
        assert target.read_text(encoding="utf-8") == "changed\n"

    async def test_undo_until_seq_limits_scope(self, tmp_path: Path) -> None:
        agent = self._agent(tmp_path)
        assert agent.snapshot_store is not None
        a = tmp_path / "a.txt"
        b = tmp_path / "b.txt"
        a.write_text("a0", encoding="utf-8")
        b.write_text("b0", encoding="utf-8")
        sa = agent.snapshot_store.capture(a, "c1")
        agent.log.append(SnapshotEvent(agent_id="root", tool_call_id="c1", path=a, ref=sa.ref, existed=True, bytes_before=2))
        ea = agent.log.append(SideEffectEvent(agent_id="root", tool_call_id="c1", tool_name="write_file", kind="file_write", target=str(a), reversible=True, snapshot_ref=sa.ref))
        sb = agent.snapshot_store.capture(b, "c2")
        agent.log.append(SnapshotEvent(agent_id="root", tool_call_id="c2", path=b, ref=sb.ref, existed=True, bytes_before=2))
        agent.log.append(SideEffectEvent(agent_id="root", tool_call_id="c2", tool_name="write_file", kind="file_write", target=str(b), reversible=True, snapshot_ref=sb.ref))
        a.write_text("a1", encoding="utf-8")
        b.write_text("b1", encoding="utf-8")

        outcome = agent.undo(until_seq=ea.seq)
        assert outcome.restored_seqs == (ea.seq,)
        assert a.read_text(encoding="utf-8") == "a0"
        assert b.read_text(encoding="utf-8") == "b1"
        assert outcome.event is not None and outcome.event.restored == (ea.seq,)

    async def test_undo_ignores_user_message_events_for_planning(self, tmp_path: Path) -> None:
        """日志里混有非副作用事件不影响规划与校验。"""
        agent = self._agent(tmp_path)
        agent.add_user_message("你好")
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        assert agent.snapshot_store is not None
        snap = agent.snapshot_store.capture(target, "c1")
        agent.log.append(SnapshotEvent(agent_id="root", tool_call_id="c1", path=target, ref=snap.ref, existed=True, bytes_before=1))
        effect = agent.log.append(SideEffectEvent(agent_id="root", tool_call_id="c1", tool_name="write_file", kind="file_write", target=str(target), reversible=True, snapshot_ref=snap.ref))
        target.write_text("y", encoding="utf-8")
        outcome = agent.undo()
        assert outcome.restored_seqs == (effect.seq,)
        # 未成对工具调用：validate_log 只应报非副作用相关的问题（这里无问题）
        assert validate_log(agent.log.all_events()) == []


class TestUndoDeterminismGuard:
    def test_module_has_no_time_or_random_dependency(self) -> None:
        source = Path("src/meteor/agent/undo.py").read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not ({"time", "random", "uuid", "datetime"} & imported)

    def test_module_only_depends_on_types_and_snapshot_store(self) -> None:
        source = Path("src/meteor/agent/undo.py").read_text(encoding="utf-8")
        meteor_imports: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                meteor_imports.update(a.name for a in node.names if a.name.startswith("meteor"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("meteor"):
                    meteor_imports.add(node.module)
        assert meteor_imports <= {"meteor.types", "meteor.tools.snapshot"}

    def test_plan_does_not_mutate_inputs(self) -> None:
        events = [
            _snap(1, ref="a.snap"),
            _effect(2, snapshot_ref="a.snap"),
        ]
        snapshot = json.dumps([e.to_dict() for e in events], ensure_ascii=False, sort_keys=True)
        plan_undo(events)
        after = json.dumps([e.to_dict() for e in events], ensure_ascii=False, sort_keys=True)
        assert after == snapshot


class TestUndoReadonlySourceLog:
    def test_read_events_readonly_does_not_touch_truncated_tail(self, tmp_path: Path) -> None:
        log_path = tmp_path / "events.jsonl"
        header = '{"__meteor__": "log_header", "version": 1, "created": "x"}\n'
        log_path.write_text(header + '{"type": "user_message", "agent_id": "root", "seq": 1, "mess', encoding="utf-8")
        before = _digest(log_path)
        from meteor.context import read_events_readonly

        events, warnings = read_events_readonly(log_path)
        assert events == ()
        assert warnings
        assert _digest(log_path) == before
