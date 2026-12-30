"""M5-8 目录与宪法层：spill 迁到 ADR-0018 位置、快照目录、旧路径迁移与 constitutional_extra。"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, fork_agent, restore_agent
from meteor.app.permissions import wire_permissions
from meteor.app.session_wiring import (
    fork_session,
    resume_latest_session,
    resume_session,
    start_new_session,
)
from meteor.cancel import CancelToken
from meteor.context import FileSessionLog, ForkPoint
from meteor.permission import AccessRequest, PermissionEngine, load_rules
from meteor.session import (
    SESSION_TEMP_DIR_NAME,
    SNAPSHOT_DIR_NAME,
    TEMP_DIR_NAME,
    SessionInfo,
    ensure_session_temp_dir,
    ensure_snapshot_dir,
    migrate_legacy_temp_dir,
    new_session,
    snapshot_dir,
    session_temp_dir,
)
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    SandboxMode,
    Message,
    ModelRequest,
    ModelStreamEvent,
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


def _info(tmp_path: Path, *, session_id: str = "s1") -> SessionInfo:
    return new_session(
        model="deepseek-chat",
        workspace=_ws(tmp_path),
        state_dir=_state(tmp_path),
        session_id=session_id,
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# --------------------------------------------------------------------------- #
# 1. 新目录位置与权限
# --------------------------------------------------------------------------- #


class TestDirLayout:
    def test_temp_dir_is_under_state_tmp_not_session_dir(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        expected = _state(tmp_path) / TEMP_DIR_NAME / info.session_id
        assert info.temp_dir == expected
        assert info.temp_dir != info.path / SESSION_TEMP_DIR_NAME
        assert info.path.resolve() not in info.temp_dir.resolve().parents, (
            "spill 目录不得复用会话日志目录（宪法层）"
        )
        assert session_temp_dir(info) == expected

    def test_snapshot_dir_is_under_state_snapshots(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        expected = _state(tmp_path) / SNAPSHOT_DIR_NAME / info.session_id
        assert info.snapshot_dir == expected
        assert snapshot_dir(info) == expected
        assert expected != info.path
        assert info.path.resolve() not in expected.resolve().parents

    def test_new_session_creates_all_three_dirs(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        assert info.path.is_dir()
        assert info.temp_dir.is_dir()
        assert info.snapshot_dir.is_dir()

    @pytest.mark.skipif(not IS_POSIX, reason="POSIX 权限位断言")
    def test_all_dirs_are_0700(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        assert _mode(info.path) == 0o700
        assert _mode(info.temp_dir) == 0o700
        assert _mode(info.snapshot_dir) == 0o700
        assert _mode(info.temp_dir.parent) == 0o700
        assert _mode(info.snapshot_dir.parent) == 0o700

    def test_state_dir_property_is_two_levels_up(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        assert info.state_dir == _state(tmp_path)

    def test_temp_and_snapshot_dirs_are_per_session(self, tmp_path: Path) -> None:
        a = _info(tmp_path, session_id="a")
        b = _info(tmp_path, session_id="b")
        assert a.temp_dir != b.temp_dir
        assert a.snapshot_dir != b.snapshot_dir

    def test_dirs_are_outside_workspace(self, tmp_path: Path) -> None:
        ws = _ws(tmp_path)
        info = _info(tmp_path)
        for directory in (info.path, info.temp_dir, info.snapshot_dir):
            resolved = directory.resolve()
            assert resolved != ws.resolve()
            assert ws.resolve() not in resolved.parents

    def test_state_dir_inside_workspace_rejected_before_creating_anything(
        self, tmp_path: Path
    ) -> None:
        from meteor.session import SessionLocationError

        ws = _ws(tmp_path)
        bad = ws / ".state"
        with pytest.raises(SessionLocationError):
            new_session(model="m", workspace=ws, state_dir=bad, session_id="s1")
        assert not (bad / "sessions").exists()
        assert not (bad / TEMP_DIR_NAME).exists()
        assert not (bad / SNAPSHOT_DIR_NAME).exists()

    def test_ensure_helpers_create_missing_dirs_for_old_sessions(self, tmp_path: Path) -> None:
        """旧会话没有新目录：按需创建，权限 0o700，且仍在工作区外。"""
        info = _info(tmp_path)
        # 模拟 M4 旧会话：只有会话日志目录，没有 tmp/ 与 snapshots/ 子目录。
        info.temp_dir.rmdir()
        info.snapshot_dir.rmdir()
        (info.temp_dir.parent).rmdir()
        (info.snapshot_dir.parent).rmdir()

        assert not info.temp_dir.exists() and not info.snapshot_dir.exists()
        assert ensure_session_temp_dir(info) == info.temp_dir
        assert ensure_snapshot_dir(info) == info.snapshot_dir
        assert info.temp_dir.is_dir() and info.snapshot_dir.is_dir()
        if IS_POSIX:
            assert _mode(info.temp_dir) == 0o700
            assert _mode(info.snapshot_dir) == 0o700

    def test_ensure_rejects_old_session_whose_new_dir_falls_in_workspace(
        self, tmp_path: Path
    ) -> None:
        """手工构造的旧会话若解析到工作区内，按需创建新目录时必须拒绝。"""
        from meteor.session import SessionLocationError

        ws = _ws(tmp_path)
        # 会话目录在工作区外，但状态目录被改指到工作区里（模拟被移动/篡改的旧会话）。
        fake = SessionInfo(
            session_id="old",
            path=_state(tmp_path) / "sessions" / "old",
            created="2026-01-01T00:00:00+00:00",
            model="m",
            workspace=ws,
        )
        assert fake.temp_dir.parent == _state(tmp_path) / TEMP_DIR_NAME
        # 让 temp_dir 落到工作区：把 path 放进工作区的 sessions 下。
        inside = SessionInfo(
            session_id="old",
            path=ws / "sessions" / "old",
            created="2026-01-01T00:00:00+00:00",
            model="m",
            workspace=ws,
        )
        with pytest.raises(SessionLocationError):
            ensure_session_temp_dir(inside)
        with pytest.raises(SessionLocationError):
            ensure_snapshot_dir(inside)

    def test_container_permissions_not_changed_if_preexisting(self, tmp_path: Path) -> None:
        """已存在的容器目录（如指向系统 /tmp）不能被悄悄改权限。"""
        state = _state(tmp_path)
        state.mkdir()
        tmp_container = state / TEMP_DIR_NAME
        tmp_container.mkdir()
        before = tmp_container.stat().st_mode
        if IS_POSIX:
            tmp_container.chmod(0o1777)  # 模拟 /tmp 粘滞位
            before = _mode(tmp_container)
        info = new_session(
            model="m", workspace=_ws(tmp_path), state_dir=state, session_id="s1"
        )
        if IS_POSIX:
            assert _mode(tmp_container) == before, "已有容器目录权限不应被改动"
            assert _mode(info.temp_dir) == 0o700, "会话自己的临时目录必须 0o700"


# --------------------------------------------------------------------------- #
# 3. 旧路径迁移
# --------------------------------------------------------------------------- #


class TestLegacyTempMigration:
    def _seed_legacy(self, info: SessionInfo, files: dict[str, str]) -> Path:
        legacy = info.legacy_temp_dir
        legacy.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (legacy / name).write_text(content, encoding="utf-8")
        return legacy

    @pytest.mark.skipif(not IS_POSIX, reason="符号链接与空目录断言")
    def test_moves_files_moves_nothing_lost_and_removes_empty_legacy(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        legacy = self._seed_legacy(
            info, {"bash-c1.txt": "old full output", "edit-c2.txt": "old edit output"}
        )
        warnings = migrate_legacy_temp_dir(info)
        assert any("已迁移" in w for w in warnings)
        assert (info.temp_dir / "bash-c1.txt").read_text(encoding="utf-8") == "old full output"
        assert (info.temp_dir / "edit-c2.txt").read_text(encoding="utf-8") == "old edit output"
        assert not legacy.exists(), "空旧目录应被移除"
        assert not (legacy / "bash-c1.txt").exists()

    def test_no_legacy_dir_returns_empty(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        assert migrate_legacy_temp_dir(info) == ()

    def test_conflict_keeps_old_file_and_warns(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        legacy = self._seed_legacy(info, {"bash-c1.txt": "old version"})
        (info.temp_dir / "bash-c1.txt").write_text("new version", encoding="utf-8")

        warnings = migrate_legacy_temp_dir(info)

        assert any("同名" in w and "保留旧文件" in w for w in warnings)
        assert (info.temp_dir / "bash-c1.txt").read_text(encoding="utf-8") == "new version"
        assert legacy.is_dir(), "有未迁移文件时旧目录保留"
        assert (legacy / "bash-c1.txt").read_text(encoding="utf-8") == "old version"

    def test_subdirectory_kept_with_warning(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        legacy = info.legacy_temp_dir
        sub = legacy / "nested"
        sub.mkdir(parents=True)
        (sub / "keep.txt").write_text("keep", encoding="utf-8")

        warnings = migrate_legacy_temp_dir(info)

        assert any("子目录未迁移" in w and "nested" in w for w in warnings)
        assert (sub / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert legacy.is_dir()

    def test_mixed_migrates_files_and_keeps_subdir(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        legacy = info.legacy_temp_dir
        (legacy / "sub").mkdir(parents=True)
        (legacy / "sub" / "x.txt").write_text("x", encoding="utf-8")
        (legacy / "bash-c1.txt").write_text("full", encoding="utf-8")

        warnings = migrate_legacy_temp_dir(info)

        assert (info.temp_dir / "bash-c1.txt").read_text(encoding="utf-8") == "full"
        assert legacy.is_dir() and (legacy / "sub" / "x.txt").exists()
        assert any("子目录未迁移" in w for w in warnings)
        assert any("已迁移" in w for w in warnings)

    @pytest.mark.skipif(not IS_POSIX, reason="符号链接")
    def test_symlink_legacy_is_not_followed(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        target = tmp_path / "elsewhere"
        target.mkdir()
        (target / "precious.txt").write_text("do not move", encoding="utf-8")
        info.legacy_temp_dir.symlink_to(target, target_is_directory=True)

        warnings = migrate_legacy_temp_dir(info)

        assert any("符号链接" in w for w in warnings)
        assert (target / "precious.txt").exists(), "不跟随符号链接搬文件"
        assert not (info.temp_dir / "precious.txt").exists()

    def test_legacy_file_not_dir_warns(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        info.legacy_temp_dir.write_text("surprise", encoding="utf-8")
        warnings = migrate_legacy_temp_dir(info)
        assert any("不是目录" in w for w in warnings)
        assert info.legacy_temp_dir.read_text(encoding="utf-8") == "surprise"

    def test_migration_is_idempotent(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        self._seed_legacy(info, {"bash-c1.txt": "full"})
        first = migrate_legacy_temp_dir(info)
        second = migrate_legacy_temp_dir(info)
        assert any("已迁移" in w for w in first)
        assert second == ()
        assert (info.temp_dir / "bash-c1.txt").read_text(encoding="utf-8") == "full"


    def test_symlink_inside_legacy_dir_is_not_moved(self, tmp_path: Path) -> None:
        """旧目录里的符号链接不能跟随/搬移（避免把链接目标的文件搬走）。"""
        info = _info(tmp_path)
        target = tmp_path / "precious"
        target.mkdir()
        (target / "file.txt").write_text("keep", encoding="utf-8")
        legacy = info.legacy_temp_dir
        legacy.mkdir()
        (legacy / "link.txt").symlink_to(target / "file.txt")
        warnings = migrate_legacy_temp_dir(info)
        assert any("符号链接未迁移" in w for w in warnings)
        assert (target / "file.txt").read_text(encoding="utf-8") == "keep"
        assert (legacy / "link.txt").is_symlink()


# --------------------------------------------------------------------------- #
# 4. 恢复 / 新建 / 分叉接线使用新目录，旧会话迁移留痕
# --------------------------------------------------------------------------- #


class TestWiringUsesNewDirs:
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

    def test_new_session_handle_points_at_new_spill_dir(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        try:
            assert startup.agent.full_output_dir == startup.info.temp_dir
            assert startup.agent.full_output_dir == (
                _state(tmp_path) / TEMP_DIR_NAME / startup.info.session_id
            )
            assert startup.agent.full_output_dir != startup.info.path / "tmp"
        finally:
            startup.close()

    def test_resume_migrates_legacy_spill_and_reports_warning(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        info = startup.info
        startup.close()
        legacy = info.legacy_temp_dir
        legacy.mkdir()
        (legacy / "bash-c1.txt").write_text("legacy full output", encoding="utf-8")

        restored = resume_session(
            info.session_id,
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert restored.agent.full_output_dir == info.temp_dir
            assert (info.temp_dir / "bash-c1.txt").read_text(
                encoding="utf-8"
            ) == "legacy full output", "旧会话的 spill 文件必须迁移而非丢弃"
            assert any("已迁移" in w for w in restored.warnings)
            assert not legacy.exists()
        finally:
            restored.close()

    def test_fork_uses_new_branch_dirs_and_copies_no_legacy_crash(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        base = startup.info
        startup.close()
        forked = fork_session(
            base,
            ForkPoint(),
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
        )
        try:
            assert forked.agent.full_output_dir == forked.info.temp_dir
            assert forked.info.temp_dir.parent == _state(tmp_path) / TEMP_DIR_NAME
            assert forked.info.snapshot_dir.is_dir()
            assert forked.info.snapshot_dir != base.snapshot_dir
        finally:
            forked.close()

    def test_resume_latest_keeps_new_dirs(self, tmp_path: Path) -> None:
        startup = self._startup(tmp_path)
        startup.close()
        latest = resume_latest_session(
            provider=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            state_dir=_state(tmp_path),
            workspace=_ws(tmp_path),
        )
        try:
            assert latest.agent.full_output_dir == latest.info.temp_dir
        finally:
            latest.close()

    def test_restore_agent_direct_uses_new_temp_dir(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        restored = restore_agent(
            info, model=_NullProvider(), tools=create_builtin_registry()
        )
        try:
            assert restored.agent.full_output_dir == info.temp_dir
        finally:
            restored.close()

    def test_fork_agent_direct_uses_new_temp_dir(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        forked = fork_agent(
            info, ForkPoint(), model=_NullProvider(), tools=create_builtin_registry()
        )
        try:
            assert forked.agent.full_output_dir is not None
            assert forked.session is not None
            assert forked.agent.full_output_dir == forked.session.temp_dir
        finally:
            forked.close()


    def test_restore_ensures_missing_dirs_for_old_session(self, tmp_path: Path) -> None:
        """M5-8 之前的旧会话没有 tmp/ 与 snapshots/：恢复时按需创建。"""
        info = _info(tmp_path)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        info.temp_dir.rmdir()
        info.snapshot_dir.rmdir()
        info.temp_dir.parent.rmdir()
        info.snapshot_dir.parent.rmdir()
        restored = restore_agent(
            info, model=_NullProvider(), tools=create_builtin_registry()
        )
        try:
            assert info.temp_dir.is_dir()
            assert info.snapshot_dir.is_dir()
            if IS_POSIX:
                assert _mode(info.temp_dir) == 0o700
                assert _mode(info.snapshot_dir) == 0o700
        finally:
            restored.close()


# --------------------------------------------------------------------------- #
# 5. 宪法层：会话日志目录与快照目录在 danger-full-access 下仍 deny
# --------------------------------------------------------------------------- #


class TestConstitutionalLayer:
    def _wire(
        self, tmp_path: Path, info: SessionInfo, *, mode: SandboxMode | None = None
    ) -> PermissionEngine:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(
                name="root",
                model="m",
                boundary=Boundary(workspace=_ws(tmp_path)),
            ),
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
            full_output_dir=info.temp_dir,
        )
        wire_permissions(
            agent,
            workspace=_ws(tmp_path),
            mode=mode,
            rules_path=tmp_path / "no-rules.toml",
            session=info,
        )
        engine = agent.engine
        assert isinstance(engine, PermissionEngine)
        return engine

    def test_constitutional_extra_contains_log_and_snapshot_dirs(
        self, tmp_path: Path
    ) -> None:
        info = _info(tmp_path)
        engine = self._wire(tmp_path, info)
        targets = {path for path, _desc in engine.constitutional_extra}
        assert info.path in targets
        assert info.snapshot_dir in targets
        descriptions = {desc for _path, desc in engine.constitutional_extra}
        assert {"会话日志", "写前快照"} <= descriptions

    @pytest.mark.parametrize(
        "mode", ["read-only", "workspace-write", "danger-full-access"]
    )
    def test_log_and_snapshot_denied_in_every_mode(
        self, tmp_path: Path, mode: SandboxMode
    ) -> None:
        info = _info(tmp_path)
        engine = self._wire(tmp_path, info, mode=mode)
        for target in (
            info.events_path,
            info.meta_path,
            info.snapshot_dir,
            info.snapshot_dir / "manifest.jsonl",
        ):
            for action in ("read", "write"):
                decision = engine.decide(
                    AccessRequest(
                        "write_file" if action == "write" else "read_file",
                        action,  # type: ignore[arg-type]
                        paths=(str(target),),
                    )
                )
                assert decision.verdict == "deny", (
                    f"{mode}/{action} {target.name} 必须被宪法层拒绝，实际 {decision.verdict}"
                )
                assert "宪法层" in decision.reason

    def test_danger_full_access_still_denies_log_deletion_via_bash_grant(
        self, tmp_path: Path
    ) -> None:
        """`danger-full-access` + bash 显式 grant 也绕不过宪法层。"""
        info = _info(tmp_path)
        engine = self._wire(tmp_path, info, mode="danger-full-access")
        decision = engine.decide(
            AccessRequest(
                "bash",
                "exec",
                paths=(str(info.events_path),),
                opaque=True,
            )
        )
        assert decision.verdict == "deny"
        assert "会话日志" in decision.reason

    def test_allow_all_rule_cannot_bypass_constitutional_layer(self, tmp_path: Path) -> None:
        """规则文件写 allow / 也救不回会话日志与快照目录。"""
        info = _info(tmp_path)
        rules = load_rules(
            rules=[
                {"tool": "*", "action": "write", "prefix": "/", "verdict": "allow"},
                {"tool": "*", "action": "read", "prefix": "/", "verdict": "allow"},
            ]
        )
        for mode in ("workspace-write", "danger-full-access"):
            engine = PermissionEngine(
                boundary=Boundary(workspace=_ws(tmp_path), mode=mode),  # type: ignore[arg-type]
                rules=rules,
                extra_roots=(info.temp_dir,),
                constitutional_extra=(
                    (info.path, "会话日志"),
                    (info.snapshot_dir, "写前快照"),
                ),
            )
            for target in (info.events_path, info.snapshot_dir):
                for action in ("read", "write"):
                    decision = engine.decide(
                        AccessRequest(
                            "write_file" if action == "write" else "read_file",
                            action,  # type: ignore[arg-type]
                            paths=(str(target),),
                        )
                    )
                    assert decision.verdict == "deny", (
                        f"{mode}/{action} 下规则 allow 不能豁免宪法层"
                    )

    def test_spill_dir_remains_allowed(self, tmp_path: Path) -> None:
        """spill 目录仍算边界内、模型可读（M4 截断落盘端到端依赖它）。"""
        info = _info(tmp_path)
        engine = self._wire(tmp_path, info)
        output = info.temp_dir / "big_exec-c1.txt"
        output.write_text("完整输出", encoding="utf-8")
        decision = engine.decide(
            AccessRequest("read_file", "read", paths=(str(output),))
        )
        assert decision.verdict == "allow", "会话临时目录必须在能力边界内"

    def test_snapshot_dir_denied_even_though_sibling_of_allowed_spill(
        self, tmp_path: Path
    ) -> None:
        """允许 tmp/ 不代表允许 snapshots/：宪法层优先于边界内判定。"""
        info = _info(tmp_path)
        engine = self._wire(tmp_path, info)
        allowed = engine.decide(
            AccessRequest("read_file", "read", paths=(str(info.temp_dir / "x.txt"),))
        )
        denied = engine.decide(
            AccessRequest("read_file", "read", paths=(str(info.snapshot_dir / "x.txt"),))
        )
        assert allowed.verdict == "allow"
        assert denied.verdict == "deny"

    def test_wire_permissions_adds_session_temp_dir_to_extra_roots(
        self, tmp_path: Path
    ) -> None:
        """即使调用方没设置 full_output_dir，传了 session 也要把 spill 目录算边界内。"""
        info = _info(tmp_path)
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(
                name="root", model="m", boundary=Boundary(workspace=_ws(tmp_path))
            ),
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
        )
        wire_permissions(
            agent,
            workspace=_ws(tmp_path),
            rules_path=tmp_path / "no-rules.toml",
            session=info,
        )
        assert isinstance(agent.engine, PermissionEngine)
        assert info.temp_dir in agent.engine.extra_roots
        assert info.snapshot_dir not in agent.engine.extra_roots
        decision = agent.engine.decide(
            AccessRequest("read_file", "read", paths=(str(info.temp_dir / "out.txt"),))
        )
        assert decision.verdict == "allow"

    def test_wire_without_session_keeps_previous_behavior(self, tmp_path: Path) -> None:
        """不传 session 时行为与 M3/M4 一致（内存入口无会话身份）。

        ADR-0027 起配置档案文件（``keys.toml``，可能含回退的明文 API Key）始终进
        宪法层——即使没有会话身份；除此之外没有会话日志 / 快照目录。
        """
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(
                name="root", model="m", boundary=Boundary(workspace=_ws(tmp_path))
            ),
            model=_NullProvider(),  # type: ignore[arg-type]
            tools=create_builtin_registry(),
        )
        wire_permissions(agent, rules_path=tmp_path / "none.toml", workspace=_ws(tmp_path))
        assert isinstance(agent.engine, PermissionEngine)
        from meteor.credentials import default_keys_path

        assert agent.engine.constitutional_extra == (
            (default_keys_path(), "API Key 配置档案"),
        )

    async def test_cli_wires_session_into_permissions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """产品路径：CLI 的权限装配必须把本次会话身份传进去（否则宪法层缺日志/快照目录）。"""
        import io

        from meteor.app import cli as cli_module
        from meteor.testing.fake_model import FakeModel
        from meteor.testing.script import parse_replies

        captured: dict[str, Any] = {}
        original: Any = getattr(cli_module, "wire_permissions")

        def spy(agent: AgentHandle, **kwargs: Any) -> tuple[list[str], list[str]]:
            captured["session"] = kwargs.get("session")
            return original(agent, **kwargs)

        monkeypatch.setattr(cli_module, "wire_permissions", spy)
        ws = _ws(tmp_path)
        script = parse_replies([{"text": "答"}])
        with FakeModel(script) as fake:
            code = await cli_module.async_main(
                [
                    "-p",
                    "问",
                    "--json",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(_state(tmp_path)),
                ],
                stdout=io.StringIO(),
            )
        assert code == 0
        session = captured["session"]
        assert isinstance(session, SessionInfo)
        assert session.session_id
        assert session.path.parent.parent == _state(tmp_path)
        assert session.temp_dir.parent == _state(tmp_path) / TEMP_DIR_NAME
        assert session.snapshot_dir.parent == _state(tmp_path) / SNAPSHOT_DIR_NAME
