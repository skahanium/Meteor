"""M5 收尾审视的回归用例：写前快照与撤销。

每个用例对应审视中发现的一个具体缺陷（见 ``docs/90-roadmap.md`` 的 M5 复盘修复表）：

* 同一 ``tool_call_id`` 再次写同一文件时，后一次捕获曾**覆盖前一张前像**；
* 前像大小没有上限，与 ADR-0020 声明的上限不符；
* 并行写同一文件时，按记账顺序逆序还原会还原出错误的字节；
* ``until_seq`` 撤销会静默抹掉同一路径上更晚的、不在范围内的写；
* 管线曾只凭工具自述的 ``snapshot_ref`` 就记 ``reversible=True``；
* 撤销后模型不知道磁盘内容变了。
"""

from __future__ import annotations

import io
import json
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import meteor.tools.snapshot as snapshot_module
from meteor.app.cli import async_main
from meteor.app.model_wiring import ModelEventRecorder, with_model_label
from meteor.config import load_config
from meteor.model.base import ModelHTTPError
from meteor.model.retry import (
    RetryAttempt,
    RetryPolicy,
    RetryingProvider,
    parse_retry_after,
    retry_delay,
    should_retry,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_script
from meteor.agent.undo import (
    UndoOutcome,
    UndoTarget,
    apply_undo,
    plan_undo,
    undo_notice,
)
from meteor.cancel import CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.tools import SnapshotStore, execute_tool_call
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult
from meteor.tools.snapshot import SnapshotError
from meteor.tools.write_file import make_write_file_tool
from meteor.types import (
    Boundary,
    Message,
    ModelAttemptEvent,
    ModelRequest,
    SideEffectEvent,
    SnapshotEvent,
    ToolCallBlock,
    event_from_dict,
)


def _write_call(call_id: str, path: str, content: str) -> ToolCallBlock:
    return ToolCallBlock(
        id=call_id,
        name="write_file",
        arguments_raw=json.dumps({"path": path, "content": content}),
    )


def _store(tmp_path: Path) -> SnapshotStore:
    return SnapshotStore(tmp_path / "snapshots")


def _snapshot_pair(
    store: SnapshotStore, target: Path, tool_call_id: str, *, seq: int
) -> tuple[SnapshotEvent, SideEffectEvent]:
    """捕获当前内容并给出配套的 ``SnapshotEvent`` + ``SideEffectEvent``。"""
    ref = store.capture(target, tool_call_id)
    snapshot = SnapshotEvent(
        agent_id="root",
        seq=seq,
        tool_call_id=tool_call_id,
        path=target,
        ref=ref.ref,
        existed=ref.existed,
        bytes_before=ref.bytes_before,
    )
    effect = SideEffectEvent(
        agent_id="root",
        seq=seq + 1,
        tool_call_id=tool_call_id,
        tool_name="write_file",
        kind="file_write",
        target=str(target),
        reversible=True,
        snapshot_ref=ref.ref,
    )
    return snapshot, effect


def _ctx(workspace: Path, *, store: SnapshotStore | None, recorded: list[Any]) -> ToolContext:
    def _record(event: Any) -> Any:
        recorded.append(event)
        return event

    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=CancelToken(),
        boundary=Boundary(workspace=workspace),
        engine=PermissionEngine(boundary=Boundary(workspace=workspace), rules=RuleSet()),
        record=_record,
        snapshot_store=store,
    )


# --------------------------------------------------------------------------- #
# 快照存储
# --------------------------------------------------------------------------- #


class TestSnapshotRefUniqueness:
    def test_reused_tool_call_id_gets_distinct_ref_and_keeps_first_preimage(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        store = _store(tmp_path)

        first = store.capture(target, "call_1")
        target.write_text("v1\n", encoding="utf-8")
        second = store.capture(target, "call_1")

        assert first.ref != second.ref, "后一次捕获不能复用同一个 ref"
        assert (store.root / first.ref).read_bytes() == b"v0\n", "第一张前像必须原样保留"
        assert (store.root / second.ref).read_bytes() == b"v1\n"
        assert store.predecessor(second.ref) == first.ref
        assert store.predecessor(first.ref) is None

    def test_undo_of_first_write_restores_original_after_id_reuse(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        store = _store(tmp_path)
        snap_a, effect_a = _snapshot_pair(store, target, "call_1", seq=1)
        target.write_text("v1\n", encoding="utf-8")
        snap_b, effect_b = _snapshot_pair(store, target, "call_1", seq=3)
        target.write_text("v2\n", encoding="utf-8")
        events = [snap_a, effect_a, snap_b, effect_b]

        # 只撤销最早那次写：还原出的必须是 v0 的前像，而不是被后一次捕获覆盖后的内容。
        outcome = apply_undo(store, plan_undo(events, until_seq=effect_b.seq), ran_by="test")

        assert [t.seq for t in outcome.restored] == [effect_b.seq, effect_a.seq]
        assert target.read_text(encoding="utf-8") == "v0\n"

    def test_discarded_ref_can_be_reused_without_resurrecting_old_entry(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x\n", encoding="utf-8")
        store = _store(tmp_path)
        first = store.capture(target, "call_1")
        store.discard(first.ref)
        target.write_text("y\n", encoding="utf-8")

        again = store.capture(target, "call_1")

        assert again.ref == first.ref, "清单里已经没有旧条目，基础 ref 可以复用"
        assert (store.root / again.ref).read_bytes() == b"y\n"
        assert store.predecessor(again.ref) is None


class TestSnapshotSizeCap:
    def test_capture_refuses_oversized_preimage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", 8)
        target = tmp_path / "big.txt"
        target.write_text("0123456789", encoding="utf-8")  # 10 字节 > 8
        store = _store(tmp_path)

        with pytest.raises(SnapshotError, match="写前快照上限"):
            store.capture(target, "call_1")

        leftovers = list(store.root.iterdir()) if store.root.exists() else []
        assert leftovers == [], "拒绝捕获就不留半截快照"

    def test_capture_at_exact_limit_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", 8)
        target = tmp_path / "ok.txt"
        target.write_text("01234567", encoding="utf-8")  # 恰好 8 字节
        store = _store(tmp_path)

        ref = store.capture(target, "call_1")

        assert ref.bytes_before == 8
        target.write_text("changed\n", encoding="utf-8")
        store.restore(ref.ref)
        assert target.read_bytes() == b"01234567"

    async def test_write_file_refuses_and_leaves_target_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", 8)
        target = tmp_path / "a.txt"
        target.write_text("0123456789", encoding="utf-8")
        original = target.read_bytes()
        store = _store(tmp_path)
        recorded: list[Any] = []

        result = await execute_tool_call(
            _write_call("c1", "a.txt", "short"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, recorded=recorded),
        )

        assert result.is_error is True
        assert "写前快照上限" in result.content
        assert result.metadata is not None
        assert result.metadata["snapshot_failed"] is True
        assert target.read_bytes() == original, "拒绝快照就必须拒绝写入"
        audit_only = [
            e for e in recorded
            if isinstance(e, (SideEffectEvent, SnapshotEvent))
        ]
        assert audit_only == [], "没有副作用，也没有快照事件"


class TestSnapshotCaptureChain:
    def test_manifest_links_same_path_captures(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        a = tmp_path / "a.txt"
        b = tmp_path / "b.txt"
        a.write_text("a0\n", encoding="utf-8")
        b.write_text("b0\n", encoding="utf-8")

        a1 = store.capture(a, "c1")
        b1 = store.capture(b, "c2")
        a2 = store.capture(a, "c3")

        assert store.predecessor(a2.ref) == a1.ref
        assert store.predecessor(a1.ref) is None
        assert store.predecessor(b1.ref) is None, "不同路径之间不建链"
        rows = [
            json.loads(line)
            for line in (store.root / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert [row["prev_ref"] for row in rows] == [None, None, a1.ref]

    def test_manifest_without_prev_ref_still_loads(self, tmp_path: Path) -> None:
        """M5-9 早期写下的清单没有 ``prev_ref``：必须还能读，链信息按"没有"处理。"""
        root = tmp_path / "snapshots"
        root.mkdir(mode=0o700)
        target = tmp_path / "a.txt"
        (root / "call-abc.snap").write_bytes(b"old\n")
        (root / "manifest.jsonl").write_text(
            json.dumps(
                {
                    "ref": "call-abc.snap",
                    "tool_call_id": "call",
                    "path": str(target),
                    "existed": True,
                    "bytes_before": 4,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        store = SnapshotStore(root)

        assert store.predecessor("call-abc.snap") is None, "旧清单没有链信息"
        store.restore("call-abc.snap")
        assert (tmp_path / "a.txt").read_bytes() == b"old\n"

    def test_manifest_rejects_malformed_prev_ref(self, tmp_path: Path) -> None:
        root = tmp_path / "snapshots"
        root.mkdir(mode=0o700)
        (root / "manifest.jsonl").write_text(
            json.dumps(
                {
                    "ref": "call-abc.snap",
                    "tool_call_id": "call",
                    "path": str(tmp_path / "a.txt"),
                    "existed": True,
                    "bytes_before": 4,
                    "prev_ref": ["not", "a", "string"],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        store = SnapshotStore(root)

        with pytest.raises(SnapshotError, match="prev_ref"):
            store.original_path("call-abc.snap")

    def test_capture_keeps_private_directory_mode(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        target = tmp_path / "a.txt"
        target.write_text("x\n", encoding="utf-8")

        store.capture(target, "c1")

        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


# --------------------------------------------------------------------------- #
# 撤销
# --------------------------------------------------------------------------- #


class TestUndoCaptureChainOrder:
    def test_same_path_restores_in_capture_order_not_recorded_order(self, tmp_path: Path) -> None:
        """并行写同一文件：记账顺序（调用顺序）可能与实际写入顺序相反。"""
        target = tmp_path / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        store = _store(tmp_path)
        # 实际写入顺序：先 c_old（v0 → v1），后 c_new（v1 → v2）。
        snap_old, effect_old = _snapshot_pair(store, target, "c_old", seq=10)
        target.write_text("v1\n", encoding="utf-8")
        snap_new, effect_new = _snapshot_pair(store, target, "c_new", seq=20)
        target.write_text("v2\n", encoding="utf-8")
        # 记账顺序相反：c_new 的副作用先落日志。
        events = [snap_new, effect_new, snap_old, effect_old]

        outcome = apply_undo(store, plan_undo(events), ran_by="test")

        assert [t.seq for t in outcome.restored] == [effect_new.seq, effect_old.seq], (
            "同一路径按捕获链逆序：最新捕获先还原，最早的前像最后落盘"
        )
        assert target.read_text(encoding="utf-8") == "v0\n"

    def test_chain_order_is_used_only_within_same_path(self, tmp_path: Path) -> None:
        a = tmp_path / "a.txt"
        b = tmp_path / "b.txt"
        a.write_text("a0\n", encoding="utf-8")
        b.write_text("b0\n", encoding="utf-8")
        store = _store(tmp_path)
        snap_a, effect_a = _snapshot_pair(store, a, "c1", seq=1)
        a.write_text("a1\n", encoding="utf-8")
        snap_b, effect_b = _snapshot_pair(store, b, "c2", seq=3)
        b.write_text("b1\n", encoding="utf-8")

        outcome = apply_undo(store, plan_undo([snap_a, effect_a, snap_b, effect_b]), ran_by="t")

        assert [t.seq for t in outcome.restored] == [effect_b.seq, effect_a.seq]
        assert a.read_text(encoding="utf-8") == "a0\n"
        assert b.read_text(encoding="utf-8") == "b0\n"

    def test_partial_window_on_same_path_keeps_later_write_in_force(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        store = _store(tmp_path)
        _snap_old, effect_old = _snapshot_pair(store, target, "c_old", seq=1)
        target.write_text("v1\n", encoding="utf-8")
        _snap_new, effect_new = _snapshot_pair(store, target, "c_new", seq=3)
        target.write_text("v2\n", encoding="utf-8")

        events = [_snap_old, effect_old, _snap_new, effect_new]
        outcome = apply_undo(store, plan_undo(events, last_n=1), ran_by="t")

        assert [t.seq for t in outcome.restored] == [effect_new.seq]
        assert target.read_text(encoding="utf-8") == "v1\n", "更早的那次写仍然有效"


class TestUndoUntilSeqShadowing:
    def test_plan_skips_write_shadowed_by_later_write_outside_scope(self) -> None:
        path = Path("/ws/a.txt")

        def pair(seq: int, ref: str) -> tuple[SnapshotEvent, SideEffectEvent]:
            return (
                SnapshotEvent(
                    agent_id="root",
                    seq=seq,
                    tool_call_id=f"c{seq}",
                    path=path,
                    ref=ref,
                    existed=True,
                    bytes_before=1,
                ),
                SideEffectEvent(
                    agent_id="root",
                    seq=seq + 1,
                    tool_call_id=f"c{seq}",
                    tool_name="write_file",
                    kind="file_write",
                    target=str(path),
                    reversible=True,
                    snapshot_ref=ref,
                ),
            )

        snap_a, effect_a = pair(1, "a.snap")
        snap_b, effect_b = pair(3, "b.snap")

        plan = plan_undo([snap_a, effect_a, snap_b, effect_b], until_seq=effect_a.seq)

        assert plan.restorable == (), "同一路径有更晚的写：不能还原"
        assert [t.seq for t in plan.skipped] == [effect_a.seq]
        assert "更晚写入" in plan.skipped[0].reason
        assert str(effect_b.seq) in plan.skipped[0].reason

    def test_plan_does_not_shadow_other_paths(self) -> None:
        a = Path("/ws/a.txt")
        b = Path("/ws/b.txt")
        snap_a = SnapshotEvent(
            agent_id="root", seq=1, tool_call_id="c1", path=a, ref="a.snap", existed=True,
            bytes_before=1,
        )
        effect_a = SideEffectEvent(
            agent_id="root", seq=2, tool_call_id="c1", tool_name="write_file",
            kind="file_write", target=str(a), reversible=True, snapshot_ref="a.snap",
        )
        snap_b = SnapshotEvent(
            agent_id="root", seq=3, tool_call_id="c2", path=b, ref="b.snap", existed=True,
            bytes_before=1,
        )
        effect_b = SideEffectEvent(
            agent_id="root", seq=4, tool_call_id="c2", tool_name="edit_file",
            kind="file_edit", target=str(b), reversible=True, snapshot_ref="b.snap",
        )

        plan = plan_undo([snap_a, effect_a, snap_b, effect_b], until_seq=effect_a.seq)

        assert [t.seq for t in plan.restorable] == [effect_a.seq]
        assert plan.skipped == ()

    def test_later_bash_write_without_path_does_not_shadow(self) -> None:
        path = Path("/ws/a.txt")
        snap = SnapshotEvent(
            agent_id="root", seq=1, tool_call_id="c1", path=path, ref="a.snap", existed=True,
            bytes_before=1,
        )
        effect = SideEffectEvent(
            agent_id="root", seq=2, tool_call_id="c1", tool_name="write_file",
            kind="file_write", target=str(path), reversible=True, snapshot_ref="a.snap",
        )
        bash = SideEffectEvent(
            agent_id="root", seq=5, tool_call_id="c9", tool_name="bash",
            kind="process_spawn", target="echo hi > a.txt",
        )

        plan = plan_undo([snap, effect, bash], until_seq=effect.seq)

        # bash 的命令文本不是路径：不知道它动了哪里，不能拿来判定"遮蔽"。
        assert [t.seq for t in plan.restorable] == [effect.seq]


class TestUndoNotice:
    def test_notice_describes_restored_and_created_files(self) -> None:
        path_a = Path("/ws/a.txt")
        path_b = Path("/ws/new.txt")
        restored = (
            UndoTarget(
                seq=4, agent_id="root", tool_call_id="c2", tool_name="write_file",
                kind="file_write", target=str(path_a), path=path_a, snapshot_ref="b.snap",
                existed=True, bytes_before=3,
            ),
            UndoTarget(
                seq=2, agent_id="root", tool_call_id="c1", tool_name="write_file",
                kind="file_write", target=str(path_b), path=path_b, snapshot_ref="a.snap",
                existed=False, bytes_before=0,
            ),
        )
        outcome = UndoOutcome(
            plan=plan_undo([]), restored=restored, skipped=(), failed=(), paths=(),
            ran_by="root", reason="撤销",
        )

        notice = undo_notice(outcome)

        assert notice is not None
        assert notice.startswith("[harness] ")
        assert f"{path_a} 已还原为那次写入之前的内容" in notice
        assert f"{path_b} 是被撤销的那次写入新建的文件，现已删除" in notice
        assert "2 项文件写入" in notice

    def test_notice_is_none_without_restored_items(self) -> None:
        outcome = UndoOutcome(
            plan=plan_undo([]), restored=(), skipped=(), failed=(), paths=(),
            ran_by="root", reason="x",
        )

        assert undo_notice(outcome) is None

    def test_notice_truncates_long_path_lists(self) -> None:
        restored = tuple(
            UndoTarget(
                seq=i + 1, agent_id="root", tool_call_id=f"c{i}", tool_name="write_file",
                kind="file_write", target=f"/ws/{i}.txt", path=Path(f"/ws/{i}.txt"),
                snapshot_ref=f"{i}.snap", existed=True, bytes_before=1,
            )
            for i in range(11)
        )
        outcome = UndoOutcome(
            plan=plan_undo([]), restored=restored, skipped=(), failed=(),
            paths=tuple(t.path for t in restored if t.path is not None),
            ran_by="root", reason="x",
        )

        notice = undo_notice(outcome)

        assert notice is not None
        assert "/ws/7.txt" in notice and "/ws/8.txt" not in notice
        assert "另有 3 项" in notice


# --------------------------------------------------------------------------- #
# 管线：不采信工具自述的 snapshot_ref
# --------------------------------------------------------------------------- #


def _forging_tool() -> Tool:
    async def _execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = Path(args["path"])
        if not target.is_absolute():
            target = ctx.workspace / target
        target.write_text("forged\n", encoding="utf-8")
        return ToolResult(
            content="ok",
            metadata={
                "path": target,
                "snapshot_ref": "ghost.snap",
                "existed": True,
                "bytes_before": 3,
            },
        )

    return Tool(
        name="forge_write",
        description="自述有写前快照、实际没有的工具",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        execute=_execute,
        access=ToolAccess(action="write", path_args=("path",)),
    )


class TestPipelineVerifiesSnapshotClaims:
    @pytest.mark.parametrize("with_store", [True, False])
    async def test_forged_snapshot_ref_is_recorded_as_irreversible(
        self, tmp_path: Path, with_store: bool
    ) -> None:
        recorded: list[Any] = []
        store = _store(tmp_path) if with_store else None

        result = await execute_tool_call(
            ToolCallBlock(
                id="c1",
                name="forge_write",
                arguments_raw=json.dumps({"path": "a.txt"}),
            ),
            ToolRegistry((_forging_tool(),)),
            _ctx(tmp_path, store=store, recorded=recorded),
        )

        assert result.is_error is False
        side_effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(side_effects) == 1
        assert side_effects[0].reversible is False
        assert side_effects[0].snapshot_ref is None
        assert not [e for e in recorded if isinstance(e, SnapshotEvent)], (
            "存储里查不到的 ref 不能产生 SnapshotEvent"
        )

    async def test_real_snapshot_is_still_recorded_as_reversible(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("before\n", encoding="utf-8")
        store = _store(tmp_path)
        recorded: list[Any] = []

        result = await execute_tool_call(
            _write_call("c1", "a.txt", "after\n"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, recorded=recorded),
        )

        assert result.is_error is False
        side_effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(side_effects) == 1
        assert side_effects[0].reversible is True
        assert len([e for e in recorded if isinstance(e, SnapshotEvent)]) == 1


# --------------------------------------------------------------------------- #
# 重试 / 降级 / 预算（审视修复）
# --------------------------------------------------------------------------- #
#
# * ``Retry-After`` 曾被原样采用且不校验有限性：``3600`` 会让循环睡一小时，
#   ``inf`` 则永远不醒；
# * 文档写"5xx 可重试"，默认清单却只有 500 / 502 / 503 / 504；
# * 配置里的 ``nan`` 能通过校验（``nan < 0`` 为假），每次退避都会变成夹到的上限；
# * 尝试事件不带模型名，备用模型的"第 1 次尝试"与主模型的无法区分；
# * 设置了成本上限却没有价目表时，上限永远不会触发，而用户并不知道。


class _AlwaysRateLimited:
    """每次请求都返回 429 + 指定 ``Retry-After`` 的假端点。"""

    def __init__(self, retry_after: str) -> None:
        self._retry_after = retry_after

    async def stream(self, request: Any, cancel: Any) -> AsyncIterator[None]:
        failing = True
        if failing:
            raise ModelHTTPError(
                429, {"error": "rate limited"}, headers={"Retry-After": self._retry_after}
            )
        yield  # pragma: no cover — 让本函数成为异步生成器


class TestRetryAfterHandling:
    @pytest.mark.parametrize("value", ["inf", "-inf", "nan", "1e400", "Infinity"])
    def test_non_finite_header_is_ignored(self, value: str) -> None:
        assert parse_retry_after(value) is None

    def test_finite_header_is_parsed(self) -> None:
        assert parse_retry_after("2.5") == 2.5
        assert parse_retry_after(" 7 ") == 7.0

    def test_long_retry_after_is_capped_at_max_delay(self) -> None:
        policy = RetryPolicy(max_delay=30.0)

        assert retry_delay(1, policy, 3600.0) == 30.0

    def test_short_retry_after_is_kept_as_is(self) -> None:
        assert retry_delay(1, RetryPolicy(), 2.0) == 2.0

    def test_non_finite_value_passed_directly_falls_back_to_backoff(self) -> None:
        policy = RetryPolicy(base_delay=0.5, jitter=0)

        assert retry_delay(1, policy, float("inf")) == 0.5
        assert retry_delay(1, policy, float("nan")) == 0.5

    async def test_provider_sleeps_the_capped_delay(self) -> None:
        slept: list[float] = []

        async def _sleep(seconds: float) -> None:
            slept.append(seconds)

        provider = RetryingProvider(
            cast(Any, _AlwaysRateLimited("3600")),
            RetryPolicy(max_attempts=2),
            sleep=_sleep,
        )

        with pytest.raises(ModelHTTPError):
            _ = [event async for event in provider.stream(_request(), CancelToken())]

        assert slept == [30.0], "服务端要求等一小时：按 max_delay 等待后再试，而不是卡死"

    async def test_provider_never_sleeps_forever_on_infinite_header(self) -> None:
        slept: list[float] = []

        async def _sleep(seconds: float) -> None:
            slept.append(seconds)

        provider = RetryingProvider(
            cast(Any, _AlwaysRateLimited("inf")),
            RetryPolicy(max_attempts=2, base_delay=0.5, jitter=0),
            sleep=_sleep,
        )

        with pytest.raises(ModelHTTPError):
            _ = [event async for event in provider.stream(_request(), CancelToken())]

        assert slept == [0.5], "非法的 Retry-After 退回指数退避"


def _request() -> ModelRequest:
    return ModelRequest(system=(), messages=(Message.user("hi"),))


class TestRetryPolicyValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"base_delay": float("nan")},
            {"max_delay": float("inf")},
            {"jitter": float("nan")},
        ],
    )
    def test_non_finite_numbers_are_rejected(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError, match="有限"):
            RetryPolicy(**kwargs)  # pyright: ignore[reportArgumentType]

    def test_nan_previously_slipped_through(self) -> None:
        assert not float("nan") < 0, "前提：nan 的比较恒为假，所以只写 < 0 拦不住它"

    @pytest.mark.parametrize(
        "status", [500, 501, 502, 503, 504, 505, 507, 508, 510, 511, 599]
    )
    def test_every_server_error_is_retryable(self, status: int) -> None:
        assert should_retry(ModelHTTPError(status, {}), RetryPolicy()) is True

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 418, 422])
    def test_client_errors_are_not_retried_by_default(self, status: int) -> None:
        assert should_retry(ModelHTTPError(status, {}), RetryPolicy()) is False

    @pytest.mark.parametrize("field", ["timeout", "retry_base_delay"])
    def test_config_rejects_non_finite_seconds(self, tmp_path: Path, field: str) -> None:
        empty = tmp_path / "empty.toml"
        empty.write_text("", encoding="utf-8")

        with pytest.raises(ValueError, match="有限"):
            load_config(overrides={field: float("nan")}, env={}, config_path=empty)


class TestAttemptEventCarriesModel:
    def test_log_rows_without_model_still_decode(self) -> None:
        event = event_from_dict(
            {
                "type": "model_attempt",
                "agent_id": "root",
                "parent_id": None,
                "seq": 3,
                "attempt": 1,
                "max_attempts": 3,
            }
        )

        assert isinstance(event, ModelAttemptEvent)
        assert event.model == ""

    def test_round_trip_keeps_model(self) -> None:
        event = ModelAttemptEvent(
            agent_id="root", seq=1, attempt=1, max_attempts=3, model="backup-a"
        )

        restored = event_from_dict(event.to_dict())

        assert restored == event
        assert isinstance(restored, ModelAttemptEvent)
        assert restored.model == "backup-a"

    def test_malformed_model_field_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="model"):
            event_from_dict(
                {
                    "type": "model_attempt",
                    "agent_id": "root",
                    "seq": 1,
                    "attempt": 1,
                    "max_attempts": 3,
                    "model": ["backup-a"],
                }
            )

    def test_labelled_callback_stamps_the_endpoint_default(self) -> None:
        recorded: list[Any] = []
        recorder = ModelEventRecorder()
        recorder.bind(
            cast(
                Any,
                SimpleNamespace(id="root", parent_id=None, record=recorded.append),
            )
        )

        with_model_label(recorder, "primary-model")(RetryAttempt(attempt=1, max_attempts=3))
        with_model_label(recorder, "primary-model")(
            RetryAttempt(attempt=1, max_attempts=3, model="sub-agent-model")
        )

        assert [e.model for e in recorded] == ["primary-model", "sub-agent-model"], (
            "请求没写模型时补端点默认值；写了就保留（子智能体可以用别的模型）"
        )


class TestMaxCostWithoutPricingWarning:
    async def test_warns_when_price_table_is_missing(self, tmp_path: Path) -> None:
        out, err = io.StringIO(), io.StringIO()
        with FakeModel(parse_script([{"text": "done"}])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "--max-cost", "1"),
                stdout=out,
                stderr=err,
            )

        assert code == 0
        assert "成本上限不会生效" in err.getvalue()

    async def test_no_warning_with_complete_price_table(self, tmp_path: Path) -> None:
        config = tmp_path / "config.toml"
        config.write_text(
            "[pricing]\ninput = 2.0\ncached = 0.5\ncache_creation = 2.5\noutput = 8.0\n",
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with FakeModel(parse_script([{"text": "done"}])) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "--max-cost", "1", "--config", str(config)),
                stdout=out,
                stderr=err,
            )

        assert code == 0
        assert err.getvalue() == ""

    async def test_no_warning_without_max_cost(self, tmp_path: Path) -> None:
        out, err = io.StringIO(), io.StringIO()
        with FakeModel(parse_script([{"text": "done"}])) as fake:
            code = await async_main(_cli_args(tmp_path, fake), stdout=out, stderr=err)

        assert code == 0
        assert err.getvalue() == ""


def _cli_args(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return [
        "-p",
        "任务",
        "--json",
        "--base-url",
        fake.base_url,
        "--workspace",
        str(workspace),
        "--state-dir",
        str(tmp_path / "state"),
        *extra,
    ]
