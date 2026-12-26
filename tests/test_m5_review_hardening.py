"""M5 收尾审视的回归用例：权限路径、会话目录与清理。

每个用例对应审视中发现的一个具体缺陷（见 ``docs/90-roadmap.md`` 的 M5 复盘修复表）：

* macOS 上文件系统大小写不敏感，而路径包含判定区分大小写——把路径改成
  ``SESSIONS/<id>/EVENTS.jsonl`` 就能绕过宪法层（日志 / 快照"模型不可读写"）；
* ``session.json`` 里的 ``session_id`` 未校验，可把临时 / 快照目录指到状态目录之外；
* 新建的 ``sessions/`` 容器权限是 umask 默认值（0755），会话 ID 可被本机其他用户列出；
* 会话目录位置被悬空符号链接占用时抛出裸的 ``FileExistsError``；
* spill 根目录被换成符号链接后，会话关闭会跟着链接删除目标里的文件；
* 清理回调在执行期间被反注册后仍会执行；
* ``abort_unfinished_turn`` 在收尾事件写失败时仍返回"已补写"；
* 分叉失败时的清理会删掉分叉之前就存在的孤儿 ``tmp/<id>`` / ``snapshots/<id>``。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any, cast

import pytest

import meteor.permission.paths as paths_module
from meteor.agent import AgentHandle
from meteor.agent.cleanup import CleanupRegistry, abort_unfinished_turn, clear_spill_dir
from meteor.agent.fork import fork_agent
from meteor.app.session_wiring import SessionStartup
from meteor.cancel import CancelToken
from meteor.context.fork import ForkPoint
from meteor.context.log import FileSessionLog
from meteor.permission import AccessRequest, PermissionEngine, load_rules
from meteor.session import (
    SNAPSHOT_DIR_NAME,
    TEMP_DIR_NAME,
    SessionError,
    SessionLocationError,
    SessionMetaError,
    load_session,
    new_session,
)
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    LogEvent,
    Message,
    ModelRequest,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
    UserMessageEvent,
)


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ws


def _info(tmp_path: Path, *, session_id: str | None = None) -> Any:
    return new_session(
        model="deepseek-chat",
        workspace=_ws(tmp_path),
        state_dir=tmp_path / "state",
        session_id=session_id,
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _case_variant(text: str) -> str:
    """只改变 ASCII 字母的大小写：在不敏感的文件系统上指向同一个文件。"""
    return "".join(ch.lower() if ch.isupper() else ch.upper() for ch in text)


# --------------------------------------------------------------------------- #
# 1. 路径包含判定与大小写
# --------------------------------------------------------------------------- #


class TestPathContainmentCaseFolding:
    def test_folding_treats_case_variants_as_same_path(self) -> None:
        """模型把受保护目录写成 ``SESSIONS/<id>``：必须仍被认成会话目录之内。"""
        root = Path("/Users/someone/.local/state/meteor")
        variant_root = Path(_case_variant(str(root)))

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", True)
            assert paths_module.is_within(root / "sessions" / "a", variant_root)
            assert paths_module.is_within(variant_root / "sessions" / "a", root)
            assert paths_module.is_within(root / "sessions" / "a", root)

    def test_case_sensitive_platforms_keep_distinct_paths(self) -> None:
        root = Path("/srv/state")
        variant_root = Path(_case_variant(str(root)))

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", False)
            assert paths_module.is_within(root / "sessions" / "a", root)
            assert not paths_module.is_within(root / "sessions" / "a", variant_root)

    def test_unicode_normal_forms_are_the_same_name(self) -> None:
        composed = "é"
        decomposed = "e\u0301"

        assert paths_module.is_within(f"/Users/x/{decomposed}/log.jsonl", f"/Users/x/{composed}")

    def test_folding_does_not_create_prefix_matches(self) -> None:
        root = Path("/srv/state/sessions")

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", True)
            assert not paths_module.is_within("/srv/state/sessions-evil/x", root)
            assert not paths_module.is_within("/srv/state/sessions2", root)

    @pytest.mark.skipif(
        sys.platform != "darwin", reason="只有 macOS 默认大小写不敏感，才是真实漏洞环境"
    )
    def test_on_macos_the_variant_really_is_the_same_file(self, tmp_path: Path) -> None:
        target = tmp_path / "Events.jsonl"
        target.write_text("x", encoding="utf-8")
        variant = Path(_case_variant(str(target)))

        assert variant.exists(), "前提：本机文件系统大小写不敏感"
        assert os.path.samefile(variant, target)
        assert paths_module.is_within(variant, tmp_path)

    def test_state_dir_inside_workspace_detected_ignoring_case(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "Proj"
        workspace.mkdir()
        state_dir = tmp_path / "proj" / ".state"

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", True)
            with pytest.raises(SessionLocationError, match="工作区"):
                new_session(model="m", workspace=workspace, state_dir=state_dir)

    def test_case_sensitive_platforms_still_accept_sibling_named_differently(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "Proj"
        workspace.mkdir()
        state_dir = tmp_path / "proj" / ".state"

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", False)
            info = new_session(model="m", workspace=workspace, state_dir=state_dir)

        assert info.path.is_dir()


class TestConstitutionalLayerCaseVariant:
    def _engine(self, info: Any, workspace: Path) -> PermissionEngine:
        rules = load_rules(
            rules=[
                {"tool": "*", "action": "write", "prefix": "/", "verdict": "allow"},
                {"tool": "*", "action": "read", "prefix": "/", "verdict": "allow"},
            ]
        )
        return PermissionEngine(
            boundary=Boundary(workspace=workspace, mode="danger-full-access"),
            rules=rules,
            extra_roots=(info.temp_dir,),
            constitutional_extra=(
                (info.path, "会话日志"),
                (info.snapshot_dir, "写前快照"),
            ),
        )

    @pytest.mark.skipif(sys.platform != "darwin", reason="验证真实的 macOS 漏洞环境")
    def test_case_variant_of_log_and_snapshot_dirs_is_denied(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        engine = self._engine(info, _ws(tmp_path))
        variant_dir = Path(_case_variant(str(info.path)))

        assert os.path.samefile(variant_dir, info.path), "前提：大小写变体就是会话目录本身"
        for target in (variant_dir / "events.jsonl", Path(_case_variant(str(info.snapshot_dir)))):
            for action in ("read", "write"):
                decision = engine.decide(
                    AccessRequest(
                        "write_file" if action == "write" else "read_file",
                        action,  # type: ignore[arg-type]
                        paths=(str(target),),
                    )
                )
                assert decision.verdict == "deny", f"{action} {target} 必须被宪法层拒绝"

    def test_folding_is_applied_by_the_engine_on_case_insensitive_platforms(
        self, tmp_path: Path
    ) -> None:
        info = _info(tmp_path)
        engine = self._engine(info, _ws(tmp_path))
        variant = Path(_case_variant(str(info.events_path)))

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(paths_module, "_CASE_INSENSITIVE", True)
            decision = engine.decide(
                AccessRequest("write_file", "write", paths=(str(variant),))
            )

        assert decision.verdict == "deny"


# --------------------------------------------------------------------------- #
# 2. 会话元信息与目录
# --------------------------------------------------------------------------- #


class TestSessionMetadataValidation:
    def test_recorded_id_must_match_directory(self, tmp_path: Path) -> None:
        info = _info(tmp_path)
        meta = info.path / "session.json"
        raw = json.loads(meta.read_text(encoding="utf-8"))
        raw["session_id"] = "../../escaped"
        meta.write_text(json.dumps(raw), encoding="utf-8")

        with pytest.raises(SessionMetaError, match="另一个 ID"):
            load_session(info.session_id, state_dir=tmp_path / "state")

    def test_untampered_metadata_still_loads(self, tmp_path: Path) -> None:
        info = _info(tmp_path)

        loaded = load_session(info.session_id, state_dir=tmp_path / "state")

        assert loaded.temp_dir == info.temp_dir
        assert loaded.snapshot_dir == info.snapshot_dir


class TestSessionDirectoryHardening:
    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows 用 ACL，无 POSIX 权限位")
    def test_new_sessions_container_is_private(self, tmp_path: Path) -> None:
        info = new_session(
            model="m", workspace=_ws(tmp_path), state_dir=tmp_path / "fresh-state"
        )

        assert _mode(info.path.parent) == 0o700, "会话 ID（含时间）不该让本机其他用户列出"
        assert _mode(info.path) == 0o700

    @pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows 用 ACL，无 POSIX 权限位")
    def test_existing_container_keeps_its_mode(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        container = state_dir / "sessions"
        container.mkdir(parents=True)
        os.chmod(container, 0o755)

        new_session(model="m", workspace=_ws(tmp_path), state_dir=state_dir)

        assert _mode(container) == 0o755, "已存在的容器可能是用户自选目录，不改权限位"

    def test_dangling_symlink_at_session_path_is_a_session_error(
        self, tmp_path: Path
    ) -> None:
        _info(tmp_path)
        victim = tmp_path / "state" / "sessions" / "20260101-000000-abcdef"
        target = tmp_path / "does-not-exist"
        victim.symlink_to(target)

        with pytest.raises(SessionError) as exc_info:
            new_session(
                model="m",
                workspace=_ws(tmp_path),
                state_dir=tmp_path / "state",
                session_id="20260101-000000-abcdef",
            )

        assert type(exc_info.value) is SessionError, "不能泄漏裸的 FileExistsError"
        assert "符号链接" in str(exc_info.value)
        assert not target.exists(), "悬空链接的目标不能被顺手创建"

    @pytest.mark.skipif(
        sys.platform.startswith("win"), reason="符号链接在 Windows 上需要额外权限"
    )
    def test_symlink_occupying_session_path_is_rejected(self, tmp_path: Path) -> None:
        _info(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        link = tmp_path / "state" / "sessions" / "20260101-000000-abcdee"
        link.symlink_to(elsewhere)

        with pytest.raises(SessionError, match="已存在"):
            new_session(
                model="m",
                workspace=_ws(tmp_path),
                state_dir=tmp_path / "state",
                session_id="20260101-000000-abcdee",
            )

        assert list(elsewhere.iterdir()) == [], "不能透过符号链接往别处写会话"


# --------------------------------------------------------------------------- #
# 3. 清理
# --------------------------------------------------------------------------- #


class TestCleanupRegistryUnsubscribeDuringRun:
    def test_callback_unsubscribed_while_running_is_skipped(self) -> None:
        registry = CleanupRegistry()
        ran: list[str] = []
        unsubscribers: dict[str, Any] = {}

        unsubscribers["a"] = registry.register(lambda reason: ran.append("a"), name="a")
        unsubscribers["b"] = registry.register(lambda reason: ran.append("b"), name="b")

        def _last(reason: str) -> None:
            ran.append("last")
            unsubscribers["b"]()  # LIFO：b 还没执行，现在反注册它

        registry.register(_last, name="last")

        registry.run("test")

        assert ran == ["last", "a"], "反注册之后的回调不能再执行"

    def test_unsubscribe_before_run_still_works(self) -> None:
        registry = CleanupRegistry()
        ran: list[str] = []
        unsubscribe = registry.register(lambda reason: ran.append("x"), name="x")
        unsubscribe()

        registry.run("test")

        assert ran == []


class TestClearSpillDirDoesNotFollowSymlinkedRoot:
    @pytest.mark.skipif(
        sys.platform.startswith("win"), reason="符号链接在 Windows 上需要额外权限"
    )
    def test_symlinked_spill_root_leaves_target_untouched(self, tmp_path: Path) -> None:
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "important.txt").write_text("keep", encoding="utf-8")
        spill = tmp_path / "tmp" / "sid"
        spill.mkdir(parents=True)
        spill.rmdir()
        spill.symlink_to(victim)

        assert clear_spill_dir(spill) == 0
        assert (victim / "important.txt").read_text(encoding="utf-8") == "keep"

    def test_regular_spill_files_are_still_cleared(self, tmp_path: Path) -> None:
        spill = tmp_path / "tmp" / "sid"
        spill.mkdir(parents=True)
        (spill / "a.txt").write_text("x", encoding="utf-8")
        (spill / "keep-dir").mkdir()
        (spill / "keep-dir" / "nested.txt").write_text("y", encoding="utf-8")

        assert clear_spill_dir(spill) == 1
        assert not (spill / "a.txt").exists()
        assert (spill / "keep-dir" / "nested.txt").exists(), "子目录不递归删除"

    @pytest.mark.skipif(
        sys.platform.startswith("win"), reason="符号链接在 Windows 上需要额外权限"
    )
    def test_session_close_with_symlinked_spill_dir_does_not_delete_target(
        self, tmp_path: Path
    ) -> None:
        info = _info(tmp_path)
        log = FileSessionLog(info.events_path)
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=_ws(tmp_path))),
            model=cast(Any, _NullProvider()),
            tools=create_builtin_registry(),
            full_output_dir=info.temp_dir,
        )
        startup = SessionStartup(agent=agent, info=info, kind="new", log_owner=log)
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "important.txt").write_text("keep", encoding="utf-8")
        shutil.rmtree(info.temp_dir)
        info.temp_dir.symlink_to(victim)

        startup.close()

        assert (victim / "important.txt").read_text(encoding="utf-8") == "keep"


class _NullProvider:
    """永不该被调用的模型：一调用就说明测试路径错了。"""

    def stream(self, request: ModelRequest, cancel: CancelToken) -> Any:
        raise AssertionError("不应调用模型")


class TestAbortUnfinishedTurnReportsWriteFailure:
    def test_failed_finish_event_is_reported_as_not_written(self, tmp_path: Path) -> None:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=cast(Any, _NullProvider()),
            tools=create_builtin_registry(),
        )
        agent.log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        original = agent.log

        class _BrokenLog:
            def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
                return original.events_for(agent_id)

            def append(self, event: Any) -> Any:
                raise OSError("disk full")

        object.__setattr__(agent, "log", _BrokenLog())
        agent.status = "running"
        agent.active_tool_calls = ()

        assert abort_unfinished_turn(agent, "t1", Usage()) is False, "写失败就不能说'已补写'"
        assert agent.status == "error"

    def test_successful_abort_still_returns_true(self, tmp_path: Path) -> None:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=cast(Any, _NullProvider()),
            tools=create_builtin_registry(),
        )
        agent.log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))

        assert abort_unfinished_turn(agent, "t1", Usage()) is True


class TestForkFailurePreservesOrphanDirs:
    @pytest.mark.parametrize("failure", ["copy", "log"])
    def test_preexisting_sibling_dirs_survive_a_failed_fork(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        info = _info(tmp_path)
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            AssistantMessageEvent(agent_id="root", message=Message.assistant("答"), finish_reason="stop")
        )
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop")
        )
        log.close()
        state_root = info.path.parent.parent
        sid = "20260101-000000-abcddd"
        orphan_tmp = state_root / TEMP_DIR_NAME / sid
        orphan_snap = state_root / SNAPSHOT_DIR_NAME / sid
        orphan_tmp.mkdir(parents=True)
        orphan_snap.mkdir(parents=True)
        (orphan_tmp / "precious.txt").write_text("keep", encoding="utf-8")
        (orphan_snap / "keep.snap").write_bytes(b"old")

        import meteor.agent.fork as fork_module

        if failure == "copy":
            def _boom(*args: Any, **kwargs: Any) -> None:
                raise OSError("模拟：复制前缀失败")

            monkeypatch.setattr(fork_module, "_copy_prefix", _boom)
        else:
            class _ExplodingLog:
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    raise OSError("模拟：日志打不开")

            monkeypatch.setattr(fork_module, "FileSessionLog", _ExplodingLog)

        with pytest.raises(OSError):
            fork_agent(
                info,
                ForkPoint.at_seq(4),
                model=cast(Any, _NullProvider()),
                tools=create_builtin_registry(),
                session_id=sid,
            )

        assert (orphan_tmp / "precious.txt").read_text(encoding="utf-8") == "keep"
        assert (orphan_snap / "keep.snap").read_bytes() == b"old"
        assert not (state_root / "sessions" / sid).exists(), "半成品会话目录仍要清掉"

    def test_dirs_created_by_the_fork_are_still_cleaned_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        info = _info(tmp_path)
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("问")))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            AssistantMessageEvent(agent_id="root", message=Message.assistant("答"), finish_reason="stop")
        )
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop")
        )
        log.close()
        state_root = info.path.parent.parent
        sid = "20260101-000000-abcccc"

        import meteor.agent.fork as fork_module

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("模拟：复制前缀失败")

        monkeypatch.setattr(fork_module, "_copy_prefix", _boom)

        with pytest.raises(OSError):
            fork_agent(
                info,
                ForkPoint.at_seq(4),
                model=cast(Any, _NullProvider()),
                tools=create_builtin_registry(),
                session_id=sid,
            )

        assert not (state_root / TEMP_DIR_NAME / sid).exists()
        assert not (state_root / SNAPSHOT_DIR_NAME / sid).exists()
        assert not (state_root / "sessions" / sid).exists()
