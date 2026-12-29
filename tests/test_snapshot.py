"""M5-9 写前快照：SnapshotStore、写原语接入、管道记账与宪法层。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import fork_agent, restore_agent
from meteor.app.cli import async_main
from meteor.app.session_wiring import (
    fork_session,
    resume_session,
    start_new_session,
)
from meteor.cancel import CancelError, CancelToken
from meteor.context import FileSessionLog, ForkPoint, read_events_readonly, validate_log
from meteor.permission import PermissionEngine, RuleSet
from meteor.session import new_session
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import (
    MANIFEST_NAME,
    SnapshotError,
    SnapshotRef,
    SnapshotStore,
    ToolContext,
    ToolRegistry,
    create_builtin_registry,
    execute_tool_call,
    make_edit_file_tool,
    make_write_file_tool,
)
from meteor.types import (
    AgentSpec,
    Boundary,
    Message,
    ModelRequest,
    ModelStreamEvent,
    PermissionDecisionEvent,
    SideEffectEvent,
    SnapshotEvent,
    ToolCallBlock,
    UserMessageEvent,
)

IS_POSIX = not sys.platform.startswith("win")


class _NullProvider:
    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("本测试不应调用模型")


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _engine(workspace: Path) -> PermissionEngine:
    return PermissionEngine(boundary=Boundary(workspace=workspace), rules=RuleSet())


def _ctx(
    workspace: Path,
    *,
    store: SnapshotStore | None = None,
    recorded: list[Any] | None = None,
    cancel: CancelToken | None = None,
    engine: Any | None = None,
    resolved_paths: tuple[str, ...] = (),
) -> ToolContext:
    record: Any = None
    if recorded is not None:
        def _record(event: Any) -> Any:
            recorded.append(event)
            return event
        record = _record
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=cancel if cancel is not None else CancelToken(),
        boundary=Boundary(workspace=workspace),
        engine=engine,
        record=record,
        resolved_paths=resolved_paths,
        snapshot_store=store,
    )


def _write_call(call_id: str, path: str, content: str) -> ToolCallBlock:
    return ToolCallBlock(
        id=call_id,
        name="write_file",
        arguments_raw=json.dumps({"path": path, "content": content}),
    )


def _edit_call(call_id: str, path: str, old: str, new: str) -> ToolCallBlock:
    return ToolCallBlock(
        id=call_id,
        name="edit_file",
        arguments_raw=json.dumps(
            {"path": path, "old_string": old, "new_string": new}
        ),
    )


def _snapshot_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.name.endswith(".snap"))


def _manifest_rows(root: Path) -> list[dict[str, Any]]:
    manifest = root / MANIFEST_NAME
    if not manifest.is_file():
        return []
    return [
        json.loads(line)
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# --------------------------------------------------------------------------- #
# 1. SnapshotStore 纯存储行为
# --------------------------------------------------------------------------- #


class TestSnapshotStore:
    def test_capture_copies_existing_file_byte_exact(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        payload = "第一行\nsecond line\n\x00binary-ish bytes".encode("utf-8")
        target.write_bytes(payload)
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        assert ref.existed is True
        assert ref.bytes_before == len(payload)
        snap_path = store.root / ref.ref
        assert snap_path.read_bytes() == payload, "快照必须与原文件逐字节相同"
        assert store.exists(ref.ref) is True

    def test_capture_missing_target_records_not_existed(self, tmp_path: Path) -> None:
        target = tmp_path / "new.txt"
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        assert ref.existed is False
        assert ref.bytes_before == 0
        assert _snapshot_files(store.root) == [], "不存在的目标无需前像内容"
        assert store.exists(ref.ref) is True
        restored = store.restore(ref.ref)
        assert restored.existed is False
        assert not target.exists(), "existed=False 的 restore 不创建目标（删除交给 undo）"

    def test_capture_empty_existing_file_keeps_empty_preimage(self, tmp_path: Path) -> None:
        target = tmp_path / "empty.txt"
        target.write_bytes(b"")
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        assert ref.existed is True
        assert ref.bytes_before == 0
        assert (store.root / ref.ref).read_bytes() == b""
        restored = store.restore(ref.ref)
        assert restored.existed is True

    def test_restore_writes_original_bytes_atomically(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_bytes(b"ORIGINAL\x00")
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        target.write_text("MODIFIED", encoding="utf-8")
        result = store.restore(ref.ref)
        assert result == SnapshotRef(ref.ref, True, len(b"ORIGINAL\x00"))
        assert target.read_bytes() == b"ORIGINAL\x00"
        leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".a.txt.")]
        assert leftovers == []

    def test_restore_recreates_missing_parent_dir(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "a.txt"
        target.parent.mkdir()
        target.write_text("keep", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        target.unlink()
        target.parent.rmdir()
        store.restore(ref.ref)
        assert target.read_text(encoding="utf-8") == "keep"

    def test_manifest_records_mapping(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        rows = _manifest_rows(store.root)
        assert len(rows) == 1
        assert rows[0] == {
            "ref": ref.ref,
            "tool_call_id": "call_1",
            "path": str(target),
            "existed": True,
            "bytes_before": 1,
            "prev_ref": None,
        }
        assert store.original_path(ref.ref) == target

    def test_refs_are_unique_across_ids_and_paths(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        a = tmp_path / "a.txt"
        b = tmp_path / "b.txt"
        a.write_text("a", encoding="utf-8")
        b.write_text("b", encoding="utf-8")
        r1 = store.capture(a, "call_1")
        r2 = store.capture(b, "call_1")
        r3 = store.capture(a, "call_2")
        assert len({r1.ref, r2.ref, r3.ref}) == 3
        assert store.exists(r1.ref) and store.exists(r2.ref) and store.exists(r3.ref)
        # 长 id 截断/净化后撞前缀也不能覆盖
        long_a = "call_" + "x" * 80 + "A"
        long_b = "call_" + "x" * 80 + "B"
        r4 = store.capture(a, long_a)
        r5 = store.capture(a, long_b)
        assert r4.ref != r5.ref

    @pytest.mark.skipif(not IS_POSIX, reason="POSIX 权限位断言")
    def test_snapshot_root_is_0700(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        store.capture(target, "call_1")
        assert _mode(store.root) == 0o700

    def test_rejects_symlink_and_directory_targets(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        real = tmp_path / "real.txt"
        real.write_text("x", encoding="utf-8")
        link = tmp_path / "link.txt"
        link.symlink_to(real)
        with pytest.raises(SnapshotError, match="符号链接"):
            store.capture(link, "call_1")
        directory = tmp_path / "dir"
        directory.mkdir()
        with pytest.raises(SnapshotError, match="普通文件"):
            store.capture(directory, "call_2")
        assert _manifest_rows(store.root) == []

    def test_capture_fails_when_root_is_a_file(self, tmp_path: Path) -> None:
        root = tmp_path / "snapshots"
        root.write_text("not a dir", encoding="utf-8")
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        store = SnapshotStore(root)
        with pytest.raises(SnapshotError):
            store.capture(target, "call_1")

    def test_restore_missing_snapshot_file_raises(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        ref = store.capture(target, "call_1")
        (store.root / ref.ref).unlink()
        assert store.exists(ref.ref) is False
        with pytest.raises(SnapshotError, match="缺失"):
            store.restore(ref.ref)

    def test_restore_unknown_ref_raises(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        with pytest.raises(SnapshotError, match="不存在"):
            store.restore("nope.snap")
        with pytest.raises(SnapshotError):
            store.restore("../escape.snap")

    def test_discard_removes_file_and_manifest_entry(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        r1 = store.capture(target, "call_1")
        r2 = store.capture(tmp_path / "missing.txt", "call_2")
        assert store.discard(r1.ref) is True
        assert store.discard(r2.ref) is True
        assert store.discard(r1.ref) is False, "重复 discard 幂等"
        assert store.exists(r1.ref) is False
        assert _snapshot_files(store.root) == []
        assert _manifest_rows(store.root) == []
        assert not (store.root / MANIFEST_NAME).exists()

    def test_manifest_corruption_is_reported(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        store.root.mkdir(parents=True)
        (store.root / MANIFEST_NAME).write_text("{bad json\n", encoding="utf-8")
        assert store.exists("x.snap") is False
        with pytest.raises(SnapshotError, match="清单"):
            store.restore("x.snap")

    def test_capture_is_deterministic_for_same_inputs(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("x", encoding="utf-8")
        r1 = SnapshotStore(tmp_path / "s1").capture(target, "call_1")
        r2 = SnapshotStore(tmp_path / "s2").capture(target, "call_1")
        assert r1.ref == r2.ref


# --------------------------------------------------------------------------- #
# 2. write_file / edit_file 接入快照
# --------------------------------------------------------------------------- #


class TestWritePrimitivesWithSnapshot:
    async def test_write_existing_records_snapshot_metadata(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_text("before\n", encoding="utf-8")
        original = target.read_bytes()
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _write_call("c1", "a.txt", "after\n"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is False
        assert target.read_text(encoding="utf-8") == "after\n"
        assert result.metadata is not None
        ref = result.metadata["snapshot_ref"]
        assert isinstance(ref, str)
        assert result.metadata["existed"] is True
        assert result.metadata["created"] is False
        assert (store.root / ref).read_bytes() == original, "写前快照必须是覆盖前的原文件"

    async def test_write_new_records_existed_false(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _write_call("c1", "new.txt", "hello\n"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is False
        assert result.metadata is not None
        assert result.metadata["created"] is True
        assert result.metadata["existed"] is False
        assert isinstance(result.metadata["snapshot_ref"], str)
        assert _snapshot_files(store.root) == [], "新建文件没有前像可存"

    async def test_write_existing_empty_file_is_overwrite_not_create(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "empty.txt"
        target.write_bytes(b"")
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _write_call("c1", "empty.txt", "filled\n"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is False
        assert "已覆盖" in result.content
        assert result.metadata is not None
        assert result.metadata["created"] is False
        assert result.metadata["existed"] is True
        ref = result.metadata["snapshot_ref"]
        assert isinstance(ref, str)
        assert (store.root / ref).read_bytes() == b""

    async def test_binary_rejection_happens_before_snapshot(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "bin.dat"
        target.write_bytes(b"\x00\x01binary")
        before = _digest(target)
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _write_call("c1", "bin.dat", "text"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is True
        assert _digest(target) == before
        assert not store.root.exists() or (
            _snapshot_files(store.root) == [] and _manifest_rows(store.root) == []
        )

    async def test_edit_records_snapshot_and_created_shape(self, tmp_path: Path) -> None:
        target = tmp_path / "a.py"
        target.write_text("value = 1\n", encoding="utf-8")
        original = target.read_bytes()
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _edit_call("c1", "a.py", "value = 1", "value = 2"),
            ToolRegistry((make_edit_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is False
        assert target.read_text(encoding="utf-8") == "value = 2\n"
        assert result.metadata is not None
        assert result.metadata["created"] is False
        assert result.metadata["existed"] is True
        ref = result.metadata["snapshot_ref"]
        assert isinstance(ref, str)
        assert (store.root / ref).read_bytes() == original

    async def test_edit_failure_takes_no_snapshot(self, tmp_path: Path) -> None:
        target = tmp_path / "a.py"
        target.write_text("abc\n", encoding="utf-8")
        before = _digest(target)
        store = SnapshotStore(tmp_path / "snapshots")
        result = await execute_tool_call(
            _edit_call("c1", "a.py", "nope", "x"),
            ToolRegistry((make_edit_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is True
        assert _digest(target) == before
        assert not store.root.exists() or (
            _snapshot_files(store.root) == [] and _manifest_rows(store.root) == []
        )

    async def test_snapshot_failure_refuses_write(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("ORIGINAL", encoding="utf-8")
        before = _digest(target)
        blocked_root = tmp_path / "blocked-snapshots"
        blocked_root.write_text("file blocks dir", encoding="utf-8")
        store = SnapshotStore(blocked_root)
        recorded: list[Any] = []
        result = await execute_tool_call(
            _write_call("c1", "a.txt", "NEW"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        assert result.is_error is True
        assert "快照" in result.content
        assert result.metadata is not None and result.metadata.get("snapshot_failed") is True
        assert _digest(target) == before, "快照失败必须拒绝写，目标一个字节不变"
        assert not any(isinstance(e, (SnapshotEvent, SideEffectEvent)) for e in recorded)

    async def test_edit_snapshot_failure_refuses_edit(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("abc", encoding="utf-8")
        before = _digest(target)
        blocked_root = tmp_path / "blocked-snapshots"
        blocked_root.write_text("file blocks dir", encoding="utf-8")
        store = SnapshotStore(blocked_root)
        recorded: list[Any] = []
        result = await execute_tool_call(
            _edit_call("c1", "a.txt", "abc", "xyz"),
            ToolRegistry((make_edit_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        assert result.is_error is True
        assert "快照" in result.content
        assert _digest(target) == before
        assert not any(isinstance(e, (SnapshotEvent, SideEffectEvent)) for e in recorded)

    async def test_write_failure_discards_snapshot(self, tmp_path: Path) -> None:
        if sys.platform.startswith("win"):
            pytest.skip("Windows 上目录权限语义不同")
        target = tmp_path / "a.txt"
        target.write_text("ORIGINAL", encoding="utf-8")
        before = _digest(target)
        store = SnapshotStore(tmp_path / "snapshots")
        os.chmod(tmp_path, 0o500)
        try:
            result = await execute_tool_call(
                _write_call("c1", "a.txt", "NEW"),
                ToolRegistry((make_write_file_tool(),)),
                _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
            )
        finally:
            os.chmod(tmp_path, 0o700)
        assert result.is_error is True
        assert _digest(target) == before
        assert _snapshot_files(store.root) == [], "失败写入不能留下半截/孤儿快照"
        assert _manifest_rows(store.root) == []

    async def test_cancelled_write_discards_snapshot_and_target_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import meteor.tools.write_file as write_module

        target = tmp_path / "a.txt"
        target.write_text("ORIGINAL", encoding="utf-8")
        before = _digest(target)
        store = SnapshotStore(tmp_path / "snapshots")
        token = CancelToken()

        def fake_write(
            target_arg: Path,
            content: str,
            *,
            cancel: CancelToken | None = None,
            strict: bool = True,
        ) -> tuple[int, int]:
            assert cancel is not None
            cancel.cancel("测试取消")
            raise CancelError("测试取消")

        monkeypatch.setattr(write_module, "_write_atomically", fake_write)
        tool = make_write_file_tool()
        ctx = _ctx(tmp_path, store=store, cancel=token)
        with pytest.raises(CancelError, match="测试取消"):
            await tool.execute({"path": "a.txt", "content": "NEW"}, ctx)
        assert _digest(target) == before
        assert _snapshot_files(store.root) == []
        assert _manifest_rows(store.root) == []

    async def test_edit_write_failure_discards_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_text("abc", encoding="utf-8")
        before = _digest(target)
        store = SnapshotStore(tmp_path / "snapshots")

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("replace failed")

        monkeypatch.setattr("os.replace", boom)
        result = await execute_tool_call(
            _edit_call("c1", "a.txt", "abc", "xyz"),
            ToolRegistry((make_edit_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path)),
        )
        assert result.is_error is True
        assert _digest(target) == before
        assert _snapshot_files(store.root) == []
        assert _manifest_rows(store.root) == []

    async def test_without_snapshot_store_keeps_m4_behavior(self, tmp_path: Path) -> None:
        target = tmp_path / "a.txt"
        target.write_text("old", encoding="utf-8")
        recorded: list[Any] = []
        result = await execute_tool_call(
            _write_call("c1", "a.txt", "new"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, engine=_engine(tmp_path), recorded=recorded),
        )
        assert result.is_error is False
        assert result.metadata is not None
        assert "snapshot_ref" not in result.metadata
        assert "existed" not in result.metadata
        events = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(events) == 1
        assert events[0].reversible is False
        assert events[0].snapshot_ref is None
        assert not any(isinstance(e, SnapshotEvent) for e in recorded)


# --------------------------------------------------------------------------- #
# 3. 管道记账：有快照才 reversible=True，顺序与边界
# --------------------------------------------------------------------------- #


class TestPipelineSnapshotAccounting:
    async def test_write_with_snapshot_records_snapshot_then_reversible_effect(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "a.txt"
        target.write_text("old", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        result = await execute_tool_call(
            _write_call("call_snap", "a.txt", "new"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        assert result.is_error is False
        snaps = [e for e in recorded if isinstance(e, SnapshotEvent)]
        effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(snaps) == 1 and len(effects) == 1
        snap = snaps[0]
        effect = effects[0]
        assert snap.tool_call_id == "call_snap"
        assert snap.path == (tmp_path / "a.txt").resolve()
        assert snap.existed is True
        assert snap.bytes_before == 3
        assert snap.ref == effect.snapshot_ref
        assert effect.reversible is True
        assert effect.kind == "file_write"
        assert effect.target == str((tmp_path / "a.txt").resolve())
        assert recorded.index(snap) < recorded.index(effect), "快照事件必须先于副作用事件"

    async def test_new_file_snapshot_event_existed_false(
        self, tmp_path: Path
    ) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        await execute_tool_call(
            _write_call("call_new", "fresh.txt", "x"),
            ToolRegistry((make_write_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        snaps = [e for e in recorded if isinstance(e, SnapshotEvent)]
        effect = next(e for e in recorded if isinstance(e, SideEffectEvent))
        assert snaps[0].existed is False
        assert snaps[0].bytes_before == 0
        assert effect.reversible is True

    async def test_edit_with_snapshot_is_reversible_file_edit(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        await execute_tool_call(
            _edit_call("call_edit", "a.py", "x = 1", "x = 2"),
            ToolRegistry((make_edit_file_tool(),)),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        snaps = [e for e in recorded if isinstance(e, SnapshotEvent)]
        effect = next(e for e in recorded if isinstance(e, SideEffectEvent))
        assert len(snaps) == 1
        assert effect.kind == "file_edit"
        assert effect.reversible is True
        assert effect.snapshot_ref == snaps[0].ref

    async def test_bash_remains_irreversible_even_with_snapshot_store(
        self, tmp_path: Path
    ) -> None:
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        result = await execute_tool_call(
            ToolCallBlock(
                id="call_bash",
                name="bash",
                arguments_raw=json.dumps({"command": "echo hi"}),
            ),
            create_builtin_registry(),
            _ctx(tmp_path, store=store, engine=_engine(tmp_path), recorded=recorded),
        )
        assert result.is_error is False
        effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(effects) == 1
        assert effects[0].kind == "process_spawn"
        assert effects[0].reversible is False
        assert effects[0].snapshot_ref is None
        assert not any(isinstance(e, SnapshotEvent) for e in recorded)

    async def test_forged_snapshot_metadata_without_valid_fields_stays_irreversible(
        self, tmp_path: Path
    ) -> None:
        """metadata 残缺（缺 path/existed/bytes_before）不能凭空记成可逆。"""
        from meteor.tools import Tool, ToolAccess, ToolResult

        async def fake(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            return ToolResult(
                content="done",
                metadata={"path": str(tmp_path / "a.txt"), "snapshot_ref": "x.snap"},
            )

        tool = Tool(
            name="weird_writer",
            description="test",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            execute=fake,
            access=ToolAccess(action="write", path_args=("path",)),
        )
        recorded: list[Any] = []
        await execute_tool_call(
            ToolCallBlock(id="c1", name="weird_writer", arguments_raw='{"path": "a.txt"}'),
            ToolRegistry((tool,)),
            _ctx(tmp_path, recorded=recorded),
        )
        effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(effects) == 1
        assert effects[0].reversible is False
        assert not any(isinstance(e, SnapshotEvent) for e in recorded)


# --------------------------------------------------------------------------- #
# 4. 会话接线、宪法层与端到端
# --------------------------------------------------------------------------- #


class TestSnapshotWiringAndConstitutionalLayer:
    def _startup(self, tmp_path: Path) -> Any:
        return start_new_session(
            model="deepseek-chat",
            workspace=_ws(tmp_path),
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=_ws(tmp_path)),
            ),
            state_dir=_state(tmp_path),
        )

    def test_new_session_injects_snapshot_store_at_session_dir(
        self, tmp_path: Path
    ) -> None:
        startup = self._startup(tmp_path)
        try:
            assert startup.agent.snapshot_store is not None
            assert startup.agent.snapshot_store.root == startup.info.snapshot_dir
            assert startup.agent.full_output_dir == startup.info.temp_dir
        finally:
            startup.close()

    def test_resume_fork_restore_inject_their_own_snapshot_store(
        self, tmp_path: Path
    ) -> None:
        startup = self._startup(tmp_path)
        base = startup.info
        with FileSessionLog(base.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        startup.close()

        restored = resume_session(
            base.session_id,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert restored.agent.snapshot_store is not None
            assert restored.agent.snapshot_store.root == base.snapshot_dir
        finally:
            restored.close()

        forked = fork_session(
            base,
            ForkPoint(),
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert forked.agent.snapshot_store is not None
            assert forked.agent.snapshot_store.root == forked.info.snapshot_dir
            assert forked.agent.snapshot_store.root != base.snapshot_dir
        finally:
            forked.close()

        restored_direct = restore_agent(
            base, model=_NullProvider(), tools=create_builtin_registry()
        )
        try:
            assert restored_direct.agent.snapshot_store is not None
            assert restored_direct.agent.snapshot_store.root == base.snapshot_dir
        finally:
            restored_direct.close()

        view_fork = fork_agent(
            base,
            ForkPoint(),
            model=_NullProvider(),
            tools=create_builtin_registry(),
            new_session=False,
        )
        assert view_fork.agent.snapshot_store is None, "未落盘视图没有快照目录"

    async def test_model_reading_snapshot_path_is_denied_by_constitutional_layer(
        self, tmp_path: Path
    ) -> None:
        info = new_session(
            model="deepseek-chat",
            workspace=_ws(tmp_path),
            state_dir=_state(tmp_path),
            session_id="snap-deny",
        )
        target = _ws(tmp_path) / "secret.txt"
        target.write_text("TOP SECRET ORIGINAL", encoding="utf-8")
        store = SnapshotStore(info.snapshot_dir)
        ref = store.capture(target, "call_1")
        snap_file = info.snapshot_dir / ref.ref
        assert snap_file.read_bytes() == b"TOP SECRET ORIGINAL"

        # 先真实写一次：工具侧快照正常（harness 行为，不经模型权限）
        result = await execute_tool_call(
            _write_call("call_1", "secret.txt", "NEW"),
            create_builtin_registry(),
            _ctx(
                _ws(tmp_path),
                store=store,
                engine=PermissionEngine(
                    boundary=Boundary(workspace=_ws(tmp_path)),
                    rules=RuleSet(),
                    extra_roots=(info.temp_dir,),
                    constitutional_extra=(
                        (info.path, "会话日志"),
                        (info.snapshot_dir, "写前快照"),
                    ),
                ),
            ),
        )
        assert result.is_error is False

        # 模型试图 read_file 快照路径：宪法层 deny，内容不出现在结果里
        recorded: list[Any] = []
        denied = await execute_tool_call(
            ToolCallBlock(
                id="call_read",
                name="read_file",
                arguments_raw=json.dumps({"path": str(snap_file)}),
            ),
            create_builtin_registry(),
            _ctx(
                _ws(tmp_path),
                engine=PermissionEngine(
                    boundary=Boundary(workspace=_ws(tmp_path)),
                    rules=RuleSet(),
                    extra_roots=(info.temp_dir,),
                    constitutional_extra=(
                        (info.path, "会话日志"),
                        (info.snapshot_dir, "写前快照"),
                    ),
                ),
                recorded=recorded,
            ),
        )
        assert denied.is_error is True
        assert "TOP SECRET ORIGINAL" not in denied.content
        assert "宪法层" in denied.content
        decisions = [e for e in recorded if isinstance(e, PermissionDecisionEvent)]
        assert decisions[0].verdict == "deny"

        # 模型试图用 write_file 篡改快照：同样 deny，前像不变
        before = snap_file.read_bytes()
        tamper = await execute_tool_call(
            _write_call("call_tamper", str(snap_file), "TAMPERED"),
            create_builtin_registry(),
            _ctx(
                _ws(tmp_path),
                engine=PermissionEngine(
                    boundary=Boundary(workspace=_ws(tmp_path)),
                    rules=RuleSet(),
                    extra_roots=(info.temp_dir,),
                    constitutional_extra=(
                        (info.path, "会话日志"),
                        (info.snapshot_dir, "写前快照"),
                    ),
                ),
            ),
        )
        assert tamper.is_error is True
        assert snap_file.read_bytes() == before

    async def test_wired_agent_uses_snapshot_store_in_real_loop(
        self, tmp_path: Path
    ) -> None:
        """真实 run_agent：write/edit 产生快照事件与可逆副作用，且日志校验干净。"""
        ws = _ws(tmp_path)
        (ws / "a.txt").write_text("start\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "write_file",
                            "arguments": {"path": "a.txt", "content": "middle\n"},
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "id": "c2",
                            "name": "edit_file",
                            "arguments": {
                                "path": "a.txt",
                                "old_string": "middle",
                                "new_string": "final",
                            },
                        }
                    ]
                },
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            out = io.StringIO()
            code = await async_main(
                [
                    "-p",
                    "改两下",
                    "--json",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(_state(tmp_path)),
                ],
                stdout=out,
            )
        assert code == 0, out.getvalue()
        from meteor.session import list_sessions

        info = list_sessions(state_dir=_state(tmp_path))[0]
        events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(events) == []
        snaps = [e for e in events if isinstance(e, SnapshotEvent)]
        effects = [e for e in events if isinstance(e, SideEffectEvent)]
        assert len(snaps) == 2
        assert len(effects) == 2
        assert all(e.reversible for e in effects)
        assert [s.ref for s in snaps] == [e.snapshot_ref for e in effects]
        assert snaps[0].bytes_before == len(b"start\n")
        assert snaps[1].bytes_before == len(b"middle\n")
        assert (ws / "a.txt").read_text(encoding="utf-8") == "final\n"
        # 快照目录在会话关闭后仍保留（spill 清空不影响快照）。
        store = SnapshotStore(info.snapshot_dir)
        assert store.exists(snaps[0].ref)
        assert store.exists(snaps[1].ref)
        assert (info.temp_dir).is_dir()

    async def test_real_loop_snapshot_failure_denies_write_and_records_no_side_effect(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """快照失败时真实循环里写工具报错、目标不变、无 SideEffectEvent。"""
        import meteor.tools.snapshot as snapshot_module

        ws = _ws(tmp_path)
        target = ws / "a.txt"
        target.write_text("ORIGINAL\n", encoding="utf-8")
        before = _digest(target)

        def fail_capture(self: SnapshotStore, target: Path, tool_call_id: str) -> SnapshotRef:
            raise SnapshotError("模拟快照失败")

        monkeypatch.setattr(snapshot_module.SnapshotStore, "capture", fail_capture)
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "write_file",
                            "arguments": {"path": "a.txt", "content": "NEW\n"},
                        }
                    ]
                },
                {"text": "写入失败了"},
            ]
        )
        with FakeModel(script) as fake:
            out = io.StringIO()
            code = await async_main(
                [
                    "-p",
                    "写文件",
                    "--json",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(_state(tmp_path)),
                ],
                stdout=out,
            )
        assert code == 0, out.getvalue()
        assert _digest(target) == before
        from meteor.session import list_sessions

        info = list_sessions(state_dir=_state(tmp_path))[0]
        events, _ = read_events_readonly(info.events_path)
        tool_results = [e for e in events if e.event_type == "tool_result"]
        assert any("快照" in str(e.to_dict()) for e in tool_results)
        assert not any(isinstance(e, SideEffectEvent) for e in events)
        assert not any(isinstance(e, SnapshotEvent) for e in events)
