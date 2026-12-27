"""M5-10 撤销端到端：真实循环多步写后还原、不可逆跳过、只追加日志与 CLI/REPL。"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from rich.console import Console

from meteor.agent import fork_agent
from meteor.agent.undo import describe_undo_outcome
from meteor.app.cli import async_main
from meteor.app.repl import run_repl
from meteor.app.session_wiring import (
    fork_session,
    resume_session,
    start_new_session,
    undo_session,
)
from meteor.cancel import CancelToken
from meteor.context import ForkPoint, read_events_readonly, validate_log
from meteor.session import list_sessions, load_session
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    ModelRequest,
    ModelStreamEvent,
    SandboxDegradedEvent,
    SideEffectEvent,
    UndoEvent,
)


class _NullProvider:
    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("本测试不应调用模型")


class _ScriptedSession:
    def __init__(self, inputs: list[str]) -> None:
        self._inputs = list(inputs)

    async def prompt_async(self, _message: str = "") -> str:
        if not self._inputs:
            raise EOFError
        return self._inputs.pop(0)


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    return [
        "--base-url",
        fake.base_url,
        "--workspace",
        str(_ws(tmp_path)),
        "--state-dir",
        str(_state(tmp_path)),
        *extra,
    ]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _multi_step_script() -> Any:
    """create -> edit -> overwrite 三步写，再回复完成。"""
    return parse_replies(
        [
            {
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "write_file",
                        "arguments": {"path": "new.txt", "content": "created\n"},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "c2",
                        "name": "write_file",
                        "arguments": {"path": "existing.txt", "content": "v1\n"},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "c3",
                        "name": "edit_file",
                        "arguments": {
                            "path": "existing.txt",
                            "old_string": "v1",
                            "new_string": "v2",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "c4",
                        "name": "write_file",
                        "arguments": {"path": "existing.txt", "content": "v3\n"},
                    }
                ]
            },
            {"text": "三步都写完了"},
        ]
    )


async def _run_writes(tmp_path: Path) -> tuple[str, str]:
    """跑真实 CLI 会话，返回 (session_id, 起始 existing.txt 的哈希)。"""
    ws = _ws(tmp_path)
    existing = ws / "existing.txt"
    existing.write_text("ORIGINAL\n", encoding="utf-8")
    original_digest = _digest(existing)
    with FakeModel(_multi_step_script()) as fake:
        out = io.StringIO()
        code = await async_main(
            ["-p", "多步写", "--json", *_argv(tmp_path, fake)], stdout=out
        )
    assert code == 0, out.getvalue()
    session = list_sessions(state_dir=_state(tmp_path))[0]
    return session.session_id, original_digest


class TestMultiStepUndoRestoresByteExact:
    async def test_create_edit_overwrite_undo_returns_to_initial_state(
        self, tmp_path: Path
    ) -> None:
        sid, original_digest = await _run_writes(tmp_path)
        ws = _ws(tmp_path)
        existing = ws / "existing.txt"
        created = ws / "new.txt"
        assert existing.read_text(encoding="utf-8") == "v3\n"
        assert created.read_text(encoding="utf-8") == "created\n"

        info = load_session(sid, state_dir=_state(tmp_path))
        outcome = undo_session(info, last_n=4, reason="测试撤销")
        assert len(outcome.restored) == 4
        assert outcome.failed == ()
        assert outcome.skipped == ()
        assert existing.read_text(encoding="utf-8") == "ORIGINAL\n"
        assert _digest(existing) == original_digest, "多步写后 undo 必须逐字节回到起点"
        assert not created.exists(), "created 的文件被删除"

        events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(events) == []
        undo_events = [e for e in events if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1
        assert undo_events[0].reason == "测试撤销"
        assert len(undo_events[0].restored) == 4
        assert undo_events[0].skipped == ()
        side_effects = [e for e in events if isinstance(e, SideEffectEvent)]
        assert set(undo_events[0].restored) == {e.seq for e in side_effects}

    async def test_undo_last_n_partial_steps(self, tmp_path: Path) -> None:
        sid, _ = await _run_writes(tmp_path)
        ws = _ws(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        # 只撤销最后两步（edit + overwrite）：回到 v1
        outcome = undo_session(info, last_n=2)
        assert len(outcome.restored) == 2
        assert (ws / "existing.txt").read_text(encoding="utf-8") == "v1\n"
        assert (ws / "new.txt").read_text(encoding="utf-8") == "created\n", (
            "更早的创建不在本次窗口内，不应被删除"
        )

    async def test_undo_to_seq_refuses_to_clobber_later_writes(self, tmp_path: Path) -> None:
        sid, _ = await _run_writes(tmp_path)
        ws = _ws(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        events, _ = read_events_readonly(info.events_path)
        effects = [e for e in events if isinstance(e, SideEffectEvent)]
        # 范围到第 2 个副作用（写 existing.txt = v1）为止：existing.txt 上还有更晚的
        # v2 / v3 两次写不在范围内。还原 v1 的前像会把它们抹掉——必须跳过并说明。
        cutoff = effects[1].seq
        outcome = undo_session(info, until_seq=cutoff)
        assert [t.seq for t in outcome.restored] == [effects[0].seq], (
            "new.txt 上没有更晚的写，创建照常撤销"
        )
        assert not (ws / "new.txt").exists()
        assert (ws / "existing.txt").read_text(encoding="utf-8") == "v3\n", (
            "范围内更早的写不能静默覆盖范围外更晚的写"
        )
        shadowed = [t for t in outcome.skipped if t.seq == effects[1].seq]
        assert len(shadowed) == 1
        assert "未撤销的更晚写入" in shadowed[0].reason
        events_after, _ = read_events_readonly(info.events_path)
        undo_events = [e for e in events_after if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1
        assert undo_events[0].restored == (effects[0].seq,)
        assert undo_events[0].skipped == (effects[1].seq,)

    async def test_undo_to_seq_restores_everything_up_to_boundary(self, tmp_path: Path) -> None:
        sid, original_digest = await _run_writes(tmp_path)
        ws = _ws(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        events, _ = read_events_readonly(info.events_path)
        effects = [e for e in events if isinstance(e, SideEffectEvent)]
        # 范围覆盖该路径上的全部写入：逐字节回到起点。
        outcome = undo_session(info, until_seq=effects[-1].seq)
        assert [t.seq for t in outcome.restored] == [e.seq for e in reversed(effects)]
        assert outcome.skipped == ()
        assert _digest(ws / "existing.txt") == original_digest
        assert not (ws / "new.txt").exists()

    async def test_source_log_prefix_and_hash_unchanged_except_appended_event(
        self, tmp_path: Path
    ) -> None:
        sid, _ = await _run_writes(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        before_bytes = info.events_path.read_bytes()
        before_hash = _digest(info.events_path)
        outcome = undo_session(info, last_n=1)
        after_bytes = info.events_path.read_bytes()
        assert outcome.event is not None
        assert after_bytes.startswith(before_bytes), "原日志前缀必须逐字节不变"
        appended = after_bytes[len(before_bytes):]
        appended_rows = [
            json.loads(line) for line in appended.decode("utf-8").splitlines() if line
        ]
        assert [row["type"] for row in appended_rows] == ["undo", "harness_message"]
        assert appended_rows[0]["seq"] == outcome.event.seq
        assert appended_rows[1]["seq"] == outcome.event.seq + 1, "提示紧跟撤销事件"
        assert _digest(info.events_path) != before_hash, "只追加了撤销事件与提示"
        # 再读一次：validate_log 干净、无告警
        events, warnings = read_events_readonly(info.events_path)
        assert warnings == ()
        assert validate_log(events) == []

    async def test_repeated_undo_same_batch_is_idempotent(self, tmp_path: Path) -> None:
        sid, original_digest = await _run_writes(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        first = undo_session(info, last_n=4)
        assert len(first.restored) == 4
        existing = _ws(tmp_path) / "existing.txt"
        assert _digest(existing) == original_digest
        before_bytes = info.events_path.read_bytes()

        second = undo_session(info, last_n=4)
        assert second.restored == ()
        assert second.skipped == ()
        assert second.failed == ()
        assert second.event is not None
        assert second.event.restored == ()
        assert "没有可撤销项" in second.event.reason
        after_bytes = info.events_path.read_bytes()
        assert after_bytes.startswith(before_bytes)
        assert _digest(existing) == original_digest

    async def test_undo_current_view_agent_handle_end_to_end(self, tmp_path: Path) -> None:
        """恢复会话后用 AgentHandle.undo（同一进程增量路径）也能还原。"""
        sid, original_digest = await _run_writes(tmp_path)
        restored = resume_session(
            sid,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            outcome = restored.agent.undo(last_n=4, reason="恢复后撤销")
            assert len(outcome.restored) == 4
            assert outcome.event is not None
            assert outcome.event.reason == "恢复后撤销"
        finally:
            restored.close()
        assert _digest(_ws(tmp_path) / "existing.txt") == original_digest
        assert not (_ws(tmp_path) / "new.txt").exists()
        events, _ = read_events_readonly(load_session(sid, state_dir=_state(tmp_path)).events_path)
        assert validate_log(events) == []
        assert any(isinstance(e, UndoEvent) for e in events)


class TestIrreversibleSkippedAndReported:
    async def test_bash_effect_is_skipped_and_listed_in_undo_event(
        self, tmp_path: Path
    ) -> None:
        ws = _ws(tmp_path)
        (ws / "a.txt").write_text("old\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "bash",
                            "arguments": {"command": "echo hi"},
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "id": "c2",
                            "name": "write_file",
                            "arguments": {"path": "a.txt", "content": "new\n"},
                        }
                    ]
                },
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            code = await async_main(
                ["-p", "跑命令再写", "--json", *_argv(tmp_path, fake)], stdout=io.StringIO()
            )
        assert code == 0
        info = list_sessions(state_dir=_state(tmp_path))[0]
        events, _ = read_events_readonly(info.events_path)
        effects = [e for e in events if isinstance(e, SideEffectEvent)]
        bash_effect = next(e for e in effects if e.kind == "process_spawn")
        write_effect = next(e for e in effects if e.kind == "file_write")

        outcome = undo_session(info, last_n=10)
        # 窗口内可逆项 1 条（write）；更早的 bash 也在全部撤销范围内 → skipped
        assert [t.seq for t in outcome.restored] == [write_effect.seq]
        assert [t.seq for t in outcome.skipped] == [bash_effect.seq]
        assert outcome.failed == ()
        assert (ws / "a.txt").read_text(encoding="utf-8") == "old\n"

        events_after, _ = read_events_readonly(info.events_path)
        undo_events = [e for e in events_after if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1
        assert undo_events[0].skipped == (bash_effect.seq,)
        assert undo_events[0].restored == (write_effect.seq,)
        assert validate_log(events_after) == []

    async def test_undo_without_snapshots_skips_writes_honestly(
        self, tmp_path: Path
    ) -> None:
        """没有 SnapshotStore 的写（如手工构造日志）→ undo 跳过且不崩。"""
        ws = _ws(tmp_path)
        target = ws / "a.txt"
        target.write_text("old", encoding="utf-8")
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        try:
            # 模拟一条无快照的可逆写副作用（旧日志/无存储）
            startup.agent.log.append(
                SideEffectEvent(
                    agent_id="root",
                    tool_call_id="legacy",
                    tool_name="write_file",
                    kind="file_write",
                    target=str(target),
                    reversible=False,
                )
            )
        finally:
            startup.close()
        target.write_text("changed", encoding="utf-8")
        info = load_session(startup.info.session_id, state_dir=_state(tmp_path))
        outcome = undo_session(info, last_n=1)
        assert outcome.restored == ()
        assert len(outcome.skipped) == 1
        assert "没有写前快照" in outcome.skipped[0].reason
        assert outcome.event is not None
        assert outcome.event.skipped == (outcome.skipped[0].seq,)
        assert target.read_text(encoding="utf-8") == "changed"
        events, _ = read_events_readonly(info.events_path)
        assert validate_log(events) == []

    async def test_missing_snapshot_file_is_skipped_and_reported(
        self, tmp_path: Path
    ) -> None:
        await _run_writes(tmp_path)
        info = list_sessions(state_dir=_state(tmp_path))[0]
        # 删掉所有前像文件（existed=False 的新建快照本来就没有 .snap 文件）
        for snapshot_file in info.snapshot_dir.glob("*.snap"):
            snapshot_file.unlink()
        outcome = undo_session(info, last_n=4)
        assert len(outcome.failed) == 3
        assert len(outcome.skipped) == 3
        assert all("快照缺失" in t.reason for t in outcome.skipped)
        # 新建文件（existed=False）的撤销不依赖前像文件，仍会删除
        assert [t.target for t in outcome.restored] == [str(_ws(tmp_path) / "new.txt")]
        assert not (_ws(tmp_path) / "new.txt").exists()
        assert outcome.event is not None
        assert outcome.event.restored == outcome.restored_seqs
        assert len(outcome.event.skipped) == 3
        assert (_ws(tmp_path) / "existing.txt").read_text(encoding="utf-8") == "v3\n"
        events, _ = read_events_readonly(info.events_path)
        assert validate_log(events) == []


class TestCliUndoMode:
    async def test_cli_undo_last_by_session(self, tmp_path: Path) -> None:
        sid, original_digest = await _run_writes(tmp_path)
        out = io.StringIO()
        err = io.StringIO()
        code = await async_main(
            [
                "--undo-last",
                "4",
                "--session",
                sid,
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        assert "已还原 4 项" in out.getvalue()
        assert _digest(_ws(tmp_path) / "existing.txt") == original_digest
        assert not (_ws(tmp_path) / "new.txt").exists()

    async def test_cli_undo_to_seq_json_emits_undo_event(self, tmp_path: Path) -> None:
        sid, _ = await _run_writes(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        events, _ = read_events_readonly(info.events_path)
        effects = [e for e in events if isinstance(e, SideEffectEvent)]
        out = io.StringIO()
        err = io.StringIO()
        code = await async_main(
            [
                "--undo-to",
                str(effects[0].seq),
                "--json",
                "--session",
                sid,
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=out,
            stderr=err,
        )
        assert code == 0, err.getvalue()
        lines = _json_lines(out.getvalue())
        assert len(lines) == 1
        assert lines[0]["type"] == "undo"
        assert lines[0]["restored"] == [effects[0].seq]
        assert not (_ws(tmp_path) / "new.txt").exists()
        assert (_ws(tmp_path) / "existing.txt").read_text(encoding="utf-8") == "v3\n"

    async def test_cli_undo_latest_session_without_explicit_id(self, tmp_path: Path) -> None:
        await _run_writes(tmp_path)
        out = io.StringIO()
        code = await async_main(
            [
                "--undo-last",
                "1",
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=out,
            stderr=io.StringIO(),
        )
        assert code == 0
        # 最近一次写是 existing.txt=v3；撤销回 v2
        assert (_ws(tmp_path) / "existing.txt").read_text(encoding="utf-8") == "v2\n"

    async def test_cli_undo_errors(self, tmp_path: Path) -> None:
        fake = FakeModel(parse_replies([{"text": "x"}]))
        cases: list[tuple[list[str], str]] = [
            (["--undo-last", "1", "--undo-to", "2"], "二选一"),
            (["--undo-last", "0"], "大于 0"),
            (["--undo-to", "-1"], "非负"),
            (["--undo-last", "1", "--fork-at", "1"], "不能与 --fork-at"),
            (["--undo-last", "1", "--resume"], "不能与 --resume"),
            (["--undo-last", "1", "-p", "任务"], "不能与 -p"),
        ]
        with fake:
            for args, expected in cases:
                err = io.StringIO()
                code = await async_main(
                    [*args, "--state-dir", str(_state(tmp_path)), "--workspace", str(_ws(tmp_path))],
                    stdout=io.StringIO(),
                    stderr=err,
                )
                assert code == 2, (args, err.getvalue())
                assert expected in err.getvalue(), (args, err.getvalue())

    async def test_cli_undo_unknown_session_returns_2(self, tmp_path: Path) -> None:
        err = io.StringIO()
        code = await async_main(
            [
                "--undo-last",
                "1",
                "--session",
                "missing",
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=io.StringIO(),
            stderr=err,
        )
        assert code == 2
        assert "撤销错误" in err.getvalue()

    async def test_cli_undo_with_corrupted_log_does_not_modify_file(
        self, tmp_path: Path
    ) -> None:
        sid, _ = await _run_writes(tmp_path)
        info = load_session(sid, state_dir=_state(tmp_path))
        # 追加一条尾部半行（崩溃残行）。read_events_readonly 只读告警，绝不修文件。
        with info.events_path.open("ab") as fh:
            fh.write(b'{"type": "user_message", "agent_id": "root", "seq": 999')
        before = _digest(info.events_path)
        err = io.StringIO()
        code = await async_main(
            [
                "--undo-last",
                "1",
                "--session",
                sid,
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=io.StringIO(),
            stderr=err,
        )
        assert code == 2
        assert "尾部不完整" in err.getvalue()
        assert _digest(info.events_path) == before, "undo 读源日志不能修改文件（不修尾）"

    async def test_undo_session_rejects_log_without_requested_agent(
        self, tmp_path: Path
    ) -> None:
        ws = _ws(tmp_path)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        info = startup.info
        try:
            startup.agent.add_user_message("问")
        finally:
            startup.close()
        before = info.events_path.read_bytes()
        from meteor.app.session_wiring import SessionWiringError as WiringError

        try:
            undo_session(info, last_n=1, agent_id="ghost")
        except WiringError as exc:
            assert "ghost" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("没有该智能体事件时应拒绝")
        assert info.events_path.read_bytes() == before
        # root 视角：有事件但没有副作用 → 成功追加“没有可撤销项”的 UndoEvent
        outcome = undo_session(info, last_n=1)
        assert outcome.restored == () and outcome.skipped == ()
        assert outcome.event is not None
        assert "没有可撤销项" in outcome.event.reason
        assert info.events_path.read_bytes().startswith(before)

    async def test_cli_undo_no_sessions_returns_2(self, tmp_path: Path) -> None:
        err = io.StringIO()
        code = await async_main(
            [
                "--undo-last",
                "1",
                "--state-dir",
                str(_state(tmp_path)),
                "--workspace",
                str(_ws(tmp_path)),
            ],
            stdout=io.StringIO(),
            stderr=err,
        )
        assert code == 2
        assert "没有可撤销的会话" in err.getvalue()


class TestReplUndo:
    async def test_repl_undo_command_restores_and_prints(self, tmp_path: Path) -> None:
        ws = _ws(tmp_path)
        target = ws / "a.txt"
        target.write_text("old\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "write_file",
                            "arguments": {"path": "a.txt", "content": "new\n"},
                        }
                    ]
                },
                {"text": "写好了"},
            ]
        )
        buffer = io.StringIO()
        console = Console(file=buffer, force_terminal=False, width=160, markup=False)
        with FakeModel(script) as fake:
            from meteor.app.model_wiring import build_model_stack
            from meteor.config import load_config

            config = load_config(
                overrides={
                    "base_url": fake.base_url,
                    "workspace": str(ws),
                    "model": "deepseek-chat",
                },
                env={},
                config_path=None,
            )
            stack = build_model_stack(config)
            startup = start_new_session(
                model=config.model,
                workspace=ws,
                provider=stack.provider,
                tools=create_builtin_registry(),
                spec=AgentSpec(
                    name="root", model=config.model, boundary=Boundary(workspace=ws)
                ),
                state_dir=_state(tmp_path),
            )
            try:
                code = await run_repl(
                    startup.agent,
                    console=console,
                    session=_ScriptedSession(["写 a.txt", "/undo", "/exit"]),
                    state_dir=_state(tmp_path),
                    session_info=startup.info,
                )
            finally:
                startup.close()
                await stack.aclose()
        assert code == 0
        rendered = buffer.getvalue()
        assert "已还原 1 项" in rendered
        assert target.read_text(encoding="utf-8") == "old\n"
        info = list_sessions(state_dir=_state(tmp_path))[0]
        events, _ = read_events_readonly(info.events_path)
        assert validate_log(events) == []
        undo_events = [e for e in events if isinstance(e, UndoEvent)]
        assert len(undo_events) == 1
        assert undo_events[0].reason == "REPL /undo 1"

    async def test_repl_undo_bad_usage_keeps_session_alive(self, tmp_path: Path) -> None:
        ws = _ws(tmp_path)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=ws)),
            state_dir=_state(tmp_path),
        )
        try:
            buffer = io.StringIO()
            console = Console(file=buffer, force_terminal=False, width=160, markup=False)
            code = await run_repl(
                startup.agent,
                console=console,
                session=_ScriptedSession(["/undo 0", "/undo x", "/undo", "/exit"]),
                state_dir=_state(tmp_path),
                session_info=startup.info,
            )
        finally:
            startup.close()
        assert code == 0
        rendered = buffer.getvalue()
        assert "用法：/undo" in rendered
        assert "没有可撤销的副作用" in rendered


class TestConversationDimensionForkRegression:
    async def test_fork_at_still_produces_clean_branch_after_undo_support(
        self, tmp_path: Path
    ) -> None:
        """对话维度仍复用 ForkPoint + fork_agent，不新造机制。"""
        sid, _ = await _run_writes(tmp_path)
        base = load_session(sid, state_dir=_state(tmp_path))
        # 先在原会话 undo，确认不影响分叉读前缀
        undo_session(base, last_n=1)

        forked = fork_session(
            base,
            ForkPoint.before_user_message(1),
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert forked.info.session_id != base.session_id
            events, _ = read_events_readonly(forked.info.events_path)
            assert validate_log(events) == []
            assert not any(isinstance(e, UndoEvent) for e in events)
            # M6-2 之后会话日志开头有一条沙箱状态事件（会话头）。"从第一条用户消息之前
            # 分叉"复制的是它，对话内容一条都没有——原断言的意图（不含第一次任务）不变。
            conversation = [e for e in events if not isinstance(e, SandboxDegradedEvent)]
            assert conversation == [], "从第一条用户消息之前分叉：只剩会话头事件"
        finally:
            forked.close()

        # at_seq 也保持原有语义（选在干净 turn 边界上）
        events_base, _ = read_events_readonly(base.events_path)
        turn_finished = next(e for e in events_base if e.event_type == "turn_finished")
        direct = fork_agent(
            base,
            ForkPoint.at_seq(turn_finished.seq),
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert direct.session is not None
            copied, _ = read_events_readonly(direct.session.events_path)
            assert validate_log(copied) == []
            assert len(copied) == turn_finished.seq
        finally:
            direct.close()

    async def test_cli_fork_at_regression_still_works(self, tmp_path: Path) -> None:
        await _run_writes(tmp_path)
        base = list_sessions(state_dir=_state(tmp_path))[0]
        base_before = base.events_path.read_bytes()
        with FakeModel(parse_replies([{"text": "分支回答"}])) as fake:
            out = io.StringIO()
            code = await async_main(
                [
                    "-p",
                    "分支任务",
                    "--json",
                    "--fork-at",
                    "1",
                    "--workspace",
                    str(_ws(tmp_path)),
                    "--state-dir",
                    str(_state(tmp_path)),
                    "--base-url",
                    fake.base_url,
                ],
                stdout=out,
            )
        assert code == 0
        meta = _json_lines(out.getvalue())[0]
        assert meta["type"] == "session_restored"
        assert meta["kind"] == "forked"
        assert base.events_path.read_bytes() == base_before, "原会话日志一字不动"


class TestUndoDescriptionAndImports:
    def test_describe_plain_text_has_paths(self, tmp_path: Path) -> None:
        from meteor.agent import UndoOutcome, UndoPlan, UndoTarget

        path = tmp_path / "a.txt"
        target = UndoTarget(
            seq=3,
            agent_id="root",
            tool_call_id="c1",
            tool_name="write_file",
            kind="file_write",
            target=str(path),
            path=path,
            snapshot_ref="ref.snap",
            existed=True,
            bytes_before=2,
        )
        outcome = UndoOutcome(
            plan=UndoPlan(restorable=(target,), skipped=(), paths=(path,)),
            restored=(target,),
            skipped=(),
            failed=(),
            paths=(path,),
            ran_by="test",
            reason="test",
        )
        text = describe_undo_outcome(outcome)
        assert str(path) in text
        assert "seq=3" in text
