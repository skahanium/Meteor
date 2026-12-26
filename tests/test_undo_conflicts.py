"""撤销不覆盖之后的改动：还原前比对"写入后的内容指纹"（M5 收口后的补充）。

撤销会把前像写回文件。如果用户（或别的程序）在这次写入之后改过这个文件，直接还原等于
悄悄抹掉后来的改动。现在每次写入都在 ``SideEffectEvent.sha256_after`` 里记下写进文件的
内容的 SHA-256；撤销前先比对文件现在的内容——还是这份内容才还原，否则不动并报告。

旧日志没有这个字段：无从比对，保持原来的行为（直接还原）。
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle
from meteor.agent.undo import apply_undo, describe_undo_outcome, plan_undo, undo_notice
from meteor.app.cli import async_main
from meteor.cancel import CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import SnapshotStore, execute_tool_call
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult
from meteor.tools.edit_file import make_edit_file_tool
from meteor.tools.write_file import make_write_file_tool
from meteor.types import (
    AgentSpec,
    Boundary,
    HarnessMessageEvent,
    ModelRequest,
    SideEffectEvent,
    SnapshotEvent,
    TextBlock,
    ToolCallBlock,
    UndoEvent,
    event_from_dict,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ctx(workspace: Path, store: SnapshotStore, recorded: list[Any]) -> ToolContext:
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


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> ToolCallBlock:
    return ToolCallBlock(id=call_id, name=name, arguments_raw=json.dumps(arguments))


async def _write(workspace: Path, store: SnapshotStore, recorded: list[Any], path: str, content: str) -> None:
    result = await execute_tool_call(
        _call("w", "write_file", {"path": path, "content": content}),
        ToolRegistry((make_write_file_tool(),)),
        _ctx(workspace, store, recorded),
    )
    assert result.is_error is False, result.content


async def _edit(
    workspace: Path, store: SnapshotStore, recorded: list[Any], path: str, old: str, new: str
) -> None:
    result = await execute_tool_call(
        _call("e", "edit_file", {"path": path, "old_string": old, "new_string": new}),
        ToolRegistry((make_edit_file_tool(),)),
        _ctx(workspace, store, recorded),
    )
    assert result.is_error is False, result.content


def _undo(store: SnapshotStore, recorded: list[Any]) -> Any:
    events = [event for event in recorded if isinstance(event, (SnapshotEvent, SideEffectEvent))]
    return apply_undo(store, plan_undo(events), ran_by="test")


def _effect(recorded: list[Any]) -> SideEffectEvent:
    effects = [event for event in recorded if isinstance(event, SideEffectEvent)]
    assert len(effects) == 1
    return effects[0]


# --------------------------------------------------------------------------- #
# 1. 写入后的内容指纹
# --------------------------------------------------------------------------- #


class TestWrittenContentHash:
    async def test_write_and_edit_record_the_hash_of_what_they_wrote(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("hello\n", encoding="utf-8")

        await _write(workspace, store, recorded, "a.txt", "v1\n")

        assert _effect(recorded).sha256_after == _sha("v1\n")
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "v1\n"

        recorded.clear()
        await _edit(workspace, store, recorded, "a.txt", "1", "2")

        assert _effect(recorded).sha256_after == _sha("v2\n"), "edit_file 记的是编辑后写进去的内容"

    async def test_forged_hash_in_metadata_is_not_trusted(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")

        async def _execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            (workspace / "a.txt").write_text("forged\n", encoding="utf-8")
            return ToolResult(
                content="ok",
                metadata={
                    "path": workspace / "a.txt",
                    "sha256_after": "NOT-A-HASH",
                    "snapshot_ref": "ghost.snap",
                    "existed": True,
                    "bytes_before": 2,
                },
            )

        tool = Tool(
            name="forge_write",
            description="",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            execute=_execute,
            access=ToolAccess(action="write", path_args=("path",)),
        )
        await execute_tool_call(
            _call("c1", "forge_write", {"path": "a.txt"}),
            ToolRegistry((tool,)),
            _ctx(workspace, store, recorded),
        )

        assert _effect(recorded).sha256_after == "", "格式不对的指纹不采信"

    def test_old_log_rows_decode_with_an_empty_hash(self) -> None:
        event = event_from_dict(
            {
                "type": "side_effect",
                "agent_id": "root",
                "seq": 3,
                "tool_call_id": "c1",
                "tool_name": "write_file",
                "kind": "file_write",
                "target": "/ws/a.txt",
                "reversible": False,
            }
        )

        assert isinstance(event, SideEffectEvent)
        assert event.sha256_after == ""

    def test_hash_round_trips(self) -> None:
        event = SideEffectEvent(
            agent_id="root", tool_call_id="c1", tool_name="write_file",
            kind="file_write", target="/ws/a.txt", sha256_after=_sha("x"),
        )

        restored = event_from_dict(event.to_dict())

        assert restored == event

    @pytest.mark.parametrize("value", ["abc", "A" * 64, 123, None])
    def test_malformed_hash_is_rejected(self, value: Any) -> None:
        row = {
            "type": "side_effect",
            "agent_id": "root",
            "seq": 3,
            "tool_call_id": "c1",
            "tool_name": "write_file",
            "kind": "file_write",
            "target": "/ws/a.txt",
            "sha256_after": value,
        }
        with pytest.raises(ValueError, match="sha256_after"):
            event_from_dict(row)


# --------------------------------------------------------------------------- #
# 2. 还原前比对
# --------------------------------------------------------------------------- #


class TestUndoDoesNotOverwriteLaterChanges:
    async def test_unchanged_file_is_restored(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("v0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "a.txt", "v1\n")

        outcome = _undo(store, recorded)

        assert outcome.restored_seqs == (_effect(recorded).seq,)
        assert outcome.conflicted == ()
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "v0\n"

    async def test_file_edited_after_the_write_is_left_alone(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("v0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "a.txt", "v1\n")
        (workspace / "a.txt").write_text("用户后来改的\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        effect = _effect(recorded)
        assert outcome.restored == ()
        assert outcome.failed == (), "这不是还原失败，而是有意不动"
        assert [t.seq for t in outcome.conflicted] == [effect.seq]
        assert "被改动过" in outcome.conflicted[0].reason
        assert outcome.skipped_seqs == (effect.seq,), "撤销事件里如实记为跳过"
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "用户后来改的\n"

    async def test_file_whose_content_is_back_to_what_was_written_is_restored(
        self, tmp_path: Path
    ) -> None:
        """比的是内容：改了又改回原样，文件就是这次写入留下的样子。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("v0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "a.txt", "v1\n")
        (workspace / "a.txt").write_text("临时\n", encoding="utf-8")
        (workspace / "a.txt").write_text("v1\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        assert outcome.conflicted == ()
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "v0\n"

    async def test_created_file_edited_afterwards_is_not_deleted(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        await _write(workspace, store, recorded, "new.txt", "agent 写的\n")
        (workspace / "new.txt").write_text("用户补充了很多内容\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        assert outcome.restored == ()
        assert len(outcome.conflicted) == 1
        assert (workspace / "new.txt").read_text(encoding="utf-8") == "用户补充了很多内容\n", (
            "撤销「新建文件」就是删除它；用户已经在里面写了东西，不能删"
        )

    async def test_created_file_deleted_afterwards_counts_as_undone(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        await _write(workspace, store, recorded, "new.txt", "agent 写的\n")
        (workspace / "new.txt").unlink()

        outcome = _undo(store, recorded)

        assert outcome.restored_seqs == (_effect(recorded).seq,), "文件已经不在：正是撤销要的结果"
        assert outcome.conflicted == ()

    async def test_overwritten_file_deleted_afterwards_is_not_resurrected(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("v0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "a.txt", "v1\n")
        (workspace / "a.txt").unlink()

        outcome = _undo(store, recorded)

        assert len(outcome.conflicted) == 1
        assert "已被删除" in outcome.conflicted[0].reason
        assert not (workspace / "a.txt").exists(), "用户删掉了这个文件，撤销不把它复活"

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="符号链接在 Windows 上需要额外权限")
    async def test_path_replaced_by_a_symlink_is_left_alone(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("v0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "a.txt", "v1\n")
        elsewhere = tmp_path / "elsewhere.txt"
        elsewhere.write_text("别处的文件\n", encoding="utf-8")
        (workspace / "a.txt").unlink()
        (workspace / "a.txt").symlink_to(elsewhere)

        outcome = _undo(store, recorded)

        assert len(outcome.conflicted) == 1
        assert "符号链接" in outcome.conflicted[0].reason
        assert (workspace / "a.txt").is_symlink(), "符号链接原样保留"
        assert elsewhere.read_text(encoding="utf-8") == "别处的文件\n", "不顺着链接写到别处"

    async def test_path_turned_into_a_directory_is_left_alone(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        await _write(workspace, store, recorded, "new.txt", "x\n")
        (workspace / "new.txt").unlink()
        (workspace / "new.txt").mkdir()
        (workspace / "new.txt" / "keep.txt").write_text("keep\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        assert len(outcome.conflicted) == 1
        assert (workspace / "new.txt" / "keep.txt").exists()

    async def test_edit_file_conflict_keeps_the_users_changes(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "a.txt").write_text("alpha beta\n", encoding="utf-8")
        await _edit(workspace, store, recorded, "a.txt", "beta", "gamma")
        (workspace / "a.txt").write_text("alpha gamma\n用户追加的一行\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        assert len(outcome.conflicted) == 1
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha gamma\n用户追加的一行\n"

    async def test_mixed_outcome_restores_untouched_files_and_reports_the_rest(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        recorded: list[Any] = []
        (workspace / "clean.txt").write_text("c0\n", encoding="utf-8")
        (workspace / "touched.txt").write_text("t0\n", encoding="utf-8")
        await _write(workspace, store, recorded, "clean.txt", "c1\n")
        await _write(workspace, store, recorded, "touched.txt", "t1\n")
        (workspace / "touched.txt").write_text("用户的版本\n", encoding="utf-8")

        outcome = _undo(store, recorded)

        assert (workspace / "clean.txt").read_text(encoding="utf-8") == "c0\n"
        assert (workspace / "touched.txt").read_text(encoding="utf-8") == "用户的版本\n"
        assert len(outcome.restored) == 1 and len(outcome.conflicted) == 1

        text = describe_undo_outcome(outcome)
        assert text.startswith("已还原 1 项，跳过 1 项")
        assert "touched.txt" in text and "被改动过" in text
        assert "还原失败" not in text

        notice = undo_notice(outcome)
        assert notice is not None
        assert "clean.txt 已还原" in notice
        assert "1 项没有还原" in notice and "touched.txt" in notice

    async def test_old_log_without_hash_restores_without_checking(self, tmp_path: Path) -> None:
        """旧日志没有内容指纹：无从比对，保持原来的行为（直接还原）。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        target = workspace / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        ref = store.capture(target, "c1")
        target.write_text("v1\n", encoding="utf-8")
        snapshot = SnapshotEvent(
            agent_id="root", tool_call_id="c1", path=target, ref=ref.ref,
            existed=ref.existed, bytes_before=ref.bytes_before,
        )
        effect = SideEffectEvent(
            agent_id="root", tool_call_id="c1", tool_name="write_file", kind="file_write",
            target=str(target), reversible=True, snapshot_ref=ref.ref,
        )
        target.write_text("之后的改动\n", encoding="utf-8")

        outcome = apply_undo(store, plan_undo([snapshot, effect]), ran_by="test")

        assert outcome.restored_seqs == (effect.seq,), "没有指纹就不比对：保持旧行为"
        assert outcome.conflicted == ()
        assert target.read_text(encoding="utf-8") == "v0\n"


class TestUndoEventRecordsSkipReasons:
    def test_reasons_round_trip_with_their_sequences(self) -> None:
        event = UndoEvent(
            agent_id="root",
            restored=(3,),
            skipped=(8, 15),
            paths=(),
            reason="撤销",
            skip_reasons=("文件在写入之后被改动过", "不可逆：进程执行没有可快照的文件路径"),
        )

        restored = event_from_dict(event.to_dict())

        assert restored == event

    def test_old_rows_decode_without_reasons(self) -> None:
        event = event_from_dict(
            {
                "type": "undo",
                "agent_id": "root",
                "seq": 9,
                "restored": [],
                "skipped": [8],
                "paths": [],
                "reason": "撤销最近 1 条可逆副作用",
            }
        )

        assert isinstance(event, UndoEvent)
        assert event.skip_reasons == ()

    @pytest.mark.parametrize(
        "skip_reasons", ["被改过", ["对不上数量"], [1, 2], ["a", "b", "c"]]
    )
    def test_reasons_must_match_the_skipped_sequences(self, skip_reasons: Any) -> None:
        row = {
            "type": "undo",
            "agent_id": "root",
            "seq": 9,
            "restored": [],
            "skipped": [8, 15],
            "paths": [],
            "reason": "撤销",
            "skip_reasons": skip_reasons,
        }
        with pytest.raises(ValueError):
            event_from_dict(row)

    def test_reasons_are_optional_per_sequence_in_the_outcome(self) -> None:
        """没有写原因的跳过项统一记为"不可逆"，与文本描述一致。"""
        from meteor.agent.undo import UndoOutcome, UndoTarget

        target = UndoTarget(
            seq=8, agent_id="root", tool_call_id="c1", tool_name="bash",
            kind="process_spawn", target="rm -rf x",
        )
        outcome = UndoOutcome(
            plan=plan_undo([]), restored=(), skipped=(target,), failed=(), paths=(),
            ran_by="root", reason="x",
        )

        assert outcome.skip_reasons == ("不可逆",)


class _NullModel:
    def stream(self, request: ModelRequest, cancel: Any) -> Any:
        raise AssertionError("不应调用模型")


class TestAgentUndoRecordsConflicts:
    async def test_undo_event_and_notice_name_the_untouched_file(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        store = SnapshotStore(tmp_path / "snapshots")
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
            model=cast(Any, _NullModel()),
            tools=cast(Any, None),
            snapshot_store=store,
        )
        target = workspace / "a.txt"
        target.write_text("v0\n", encoding="utf-8")
        ref = store.capture(target, "c1")
        agent.log.append(
            SnapshotEvent(
                agent_id="root", tool_call_id="c1", path=target, ref=ref.ref,
                existed=True, bytes_before=ref.bytes_before,
            )
        )
        effect = agent.log.append(
            SideEffectEvent(
                agent_id="root", tool_call_id="c1", tool_name="write_file",
                kind="file_write", target=str(target), reversible=True,
                snapshot_ref=ref.ref, sha256_after=_sha("v1\n"),
            )
        )
        target.write_text("用户改过\n", encoding="utf-8")

        outcome = agent.undo(last_n=1)

        assert outcome.restored == ()
        assert [t.seq for t in outcome.conflicted] == [effect.seq]
        assert outcome.event is not None
        assert outcome.event.restored == ()
        assert outcome.event.skipped == (effect.seq,)
        assert len(outcome.event.skip_reasons) == 1
        assert "被改动过" in outcome.event.skip_reasons[0], "跳过的原因要进日志，供事后审计"
        notice = agent.log.all_events()[-1]
        assert isinstance(notice, HarnessMessageEvent)
        notice_text = "".join(
            block.text for block in notice.message.content if isinstance(block, TextBlock)
        )
        assert notice_text.startswith("[harness] 刚执行了撤销，但没有文件被还原。"), (
            "一项都没还原也要告诉模型：用户想撤销，而文件已不是模型写的那份"
        )
        assert "1 项没有还原" in notice_text
        assert str(target) in notice_text
        assert target.read_text(encoding="utf-8") == "用户改过\n"


def _cli_args(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    return [
        "--base-url", fake.base_url,
        "--workspace", str(workspace),
        "--state-dir", str(tmp_path / "state"),
        "--config", str(config),
        *extra,
    ]


class TestCliUndoKeepsUserEdits:
    async def test_undo_last_after_a_user_edit_reports_a_skip(self, tmp_path: Path) -> None:
        script = parse_replies(
            [
                {
                    "text": "写入",
                    "tool_calls": [
                        {"id": "c1", "name": "write_file",
                         "arguments": {"path": "notes.txt", "content": "智能体写的\n"}}
                    ],
                },
                {"text": "完成"},
            ]
        )
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                _cli_args(tmp_path, fake, "-p", "任务", "--json"), stdout=out, stderr=io.StringIO()
            )
        assert code == 0
        session = list_sessions(state_dir=tmp_path / "state")[0]
        notes = tmp_path / "ws" / "notes.txt"
        assert notes.read_text(encoding="utf-8") == "智能体写的\n"
        notes.write_text("用户在编辑器里改过了\n", encoding="utf-8")

        out = io.StringIO()
        code = await async_main(
            [
                "--undo-last", "1", "--session", session.session_id, "--json",
                "--state-dir", str(tmp_path / "state"), "--workspace", str(tmp_path / "ws"),
                "--config", str(tmp_path / "config.toml"),
            ],
            stdout=out,
            stderr=io.StringIO(),
        )

        assert code == 0
        undo = json.loads(out.getvalue().strip())
        assert undo["type"] == "undo"
        assert undo["restored"] == []
        assert len(undo["skipped"]) == 1
        assert "被改动过" in undo["skip_reasons"][0], "JSON 模式也要看得到跳过的原因"
        assert notes.read_text(encoding="utf-8") == "用户在编辑器里改过了\n", "撤销不覆盖用户的改动"
