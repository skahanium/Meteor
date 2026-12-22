"""会话身份与目录约定（meteor.session）的测试。

最关键的一条：**会话日志不得落在工作区之内**（宪法层硬约束）。
这不是靠约定，而是靠 ``_ensure_outside_workspace`` 的主动校验 + 这里的断言双重锁死。
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from meteor.session import (
    EVENTS_LOG_NAME,
    SESSION_META_NAME,
    SessionError,
    SessionLocationError,
    SessionMetaError,
    SessionNotFoundError,
    default_state_dir,
    list_sessions,
    load_session,
    new_session,
    session_path,
    sessions_dir,
)
from meteor.types import LOG_FORMAT_VERSION

IS_POSIX = not sys.platform.startswith("win")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    return ws


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


class TestDefaultStateDir:
    def test_posix_uses_xdg_state_home_when_absolute(self) -> None:
        result = default_state_dir(env={"XDG_STATE_HOME": "/abs/state"}, platform="linux")
        assert result == Path("/abs/state") / "meteor"

    def test_posix_ignores_relative_xdg_state_home(self) -> None:
        """XDG 规范：相对路径无效，必须忽略并回落默认值。"""
        result = default_state_dir(env={"XDG_STATE_HOME": "relative/dir"}, platform="linux")
        assert result == Path.home() / ".local" / "state" / "meteor"

    def test_posix_falls_back_when_unset(self) -> None:
        assert default_state_dir(env={}, platform="linux") == (
            Path.home() / ".local" / "state" / "meteor"
        )

    def test_windows_uses_localappdata(self) -> None:
        result = default_state_dir(
            env={"LOCALAPPDATA": r"C:\Users\me\AppData\Local"}, platform="win32"
        )
        assert result.parts[-1] == "meteor"
        assert "AppData" in str(result)

    def test_windows_falls_back_when_unset(self) -> None:
        result = default_state_dir(env={}, platform="win32")
        assert result.parts[-3:] == ("AppData", "Local", "meteor")

    def test_sessions_dir_and_session_path_compose(self, state_dir: Path) -> None:
        assert sessions_dir(state_dir=state_dir) == state_dir / "sessions"
        assert session_path("abc", state_dir=state_dir) == state_dir / "sessions" / "abc"


class TestNewSession:
    def test_creates_directory_with_meta_and_paths(
        self, workspace: Path, state_dir: Path
    ) -> None:
        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=state_dir)

        assert info.path.is_dir()
        assert info.meta_path == info.path / SESSION_META_NAME
        assert info.events_path == info.path / EVENTS_LOG_NAME
        assert info.model == "deepseek-chat"
        assert info.workspace == workspace.resolve()
        assert info.log_version == LOG_FORMAT_VERSION

        meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
        assert meta["session_id"] == info.session_id
        assert meta["model"] == "deepseek-chat"
        assert meta["log_version"] == LOG_FORMAT_VERSION

    @pytest.mark.skipif(not IS_POSIX, reason="POSIX 权限位断言")
    def test_directory_mode_is_0700(self, workspace: Path, state_dir: Path) -> None:
        """会话日志含用户输入，可能敏感：只有本人可读写。"""
        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=state_dir)
        mode = stat.S_IMODE(os.stat(info.path).st_mode)
        assert mode == 0o700

    def test_session_id_is_time_sortable(self, workspace: Path, state_dir: Path) -> None:
        from datetime import datetime, timezone

        earlier = new_session(
            model="m",
            workspace=workspace,
            state_dir=state_dir,
            now=datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc),
        )
        later = new_session(
            model="m",
            workspace=workspace,
            state_dir=state_dir,
            now=datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc),
        )
        assert earlier.session_id < later.session_id

    def test_random_suffix_avoids_collision(self, workspace: Path, state_dir: Path) -> None:
        from datetime import datetime, timezone

        fixed = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        ids = {
            new_session(model="m", workspace=workspace, state_dir=state_dir, now=fixed).session_id
            for _ in range(10)
        }
        assert len(ids) == 10

    def test_duplicate_session_id_rejected(self, workspace: Path, state_dir: Path) -> None:
        new_session(model="m", workspace=workspace, state_dir=state_dir, session_id="dup")
        with pytest.raises(SessionError, match="已存在"):
            new_session(model="m", workspace=workspace, state_dir=state_dir, session_id="dup")

    def test_empty_model_rejected(self, workspace: Path, state_dir: Path) -> None:
        with pytest.raises(SessionError, match="model"):
            new_session(model="   ", workspace=workspace, state_dir=state_dir)

    def test_workspace_is_resolved(self, workspace: Path, state_dir: Path) -> None:
        info = new_session(
            model="m", workspace=workspace / ".." / workspace.name, state_dir=state_dir
        )
        assert info.workspace == workspace.resolve()


class TestOutsideWorkspaceConstraint:
    """宪法层硬约束：会话日志必须放在模型够不到的地方。"""

    def test_normal_session_is_outside_workspace(
        self, workspace: Path, state_dir: Path
    ) -> None:
        info = new_session(model="m", workspace=workspace, state_dir=state_dir)
        resolved = info.path.resolve()
        assert resolved != workspace.resolve()
        assert workspace.resolve() not in resolved.parents

    def test_state_dir_inside_workspace_is_rejected(self, workspace: Path) -> None:
        """典型触发场景：用户把 XDG_STATE_HOME 指到了项目目录里。"""
        inside = workspace / ".state"
        with pytest.raises(SessionLocationError) as exc_info:
            new_session(model="m", workspace=workspace, state_dir=inside)
        assert "工作区" in str(exc_info.value)
        assert "XDG_STATE_HOME" in str(exc_info.value)

    def test_state_dir_equal_to_workspace_is_rejected(self, workspace: Path) -> None:
        with pytest.raises(SessionLocationError):
            new_session(model="m", workspace=workspace, state_dir=workspace)

    def test_rejected_session_leaves_no_directory(self, workspace: Path) -> None:
        inside = workspace / ".state"
        with pytest.raises(SessionLocationError):
            new_session(model="m", workspace=workspace, state_dir=inside)
        assert not (inside / "sessions").exists()


class TestLoadSession:
    def test_roundtrip_equals_created_info(self, workspace: Path, state_dir: Path) -> None:
        created = new_session(model="deepseek-reasoner", workspace=workspace, state_dir=state_dir)
        assert load_session(created.session_id, state_dir=state_dir) == created

    def test_missing_session_raises_with_id_and_path(self, state_dir: Path) -> None:
        with pytest.raises(SessionNotFoundError) as exc_info:
            load_session("no-such-session", state_dir=state_dir)
        message = str(exc_info.value)
        assert "no-such-session" in message
        assert "查找路径" in message

    def test_missing_meta_file_raises(self, state_dir: Path) -> None:
        path = state_dir / "sessions" / "orphan"
        path.mkdir(parents=True)
        with pytest.raises(SessionMetaError, match="缺少元信息"):
            load_session("orphan", state_dir=state_dir)

    def test_corrupt_meta_json_raises(self, state_dir: Path) -> None:
        path = state_dir / "sessions" / "broken"
        path.mkdir(parents=True)
        (path / SESSION_META_NAME).write_text("{不是 JSON", encoding="utf-8")
        with pytest.raises(SessionMetaError, match="不是合法 JSON"):
            load_session("broken", state_dir=state_dir)

    def test_meta_missing_field_raises(self, state_dir: Path) -> None:
        path = state_dir / "sessions" / "partial"
        path.mkdir(parents=True)
        (path / SESSION_META_NAME).write_text(
            json.dumps({"session_id": "partial"}), encoding="utf-8"
        )
        with pytest.raises(SessionMetaError, match="字段缺失"):
            load_session("partial", state_dir=state_dir)

    def test_meta_non_object_raises(self, state_dir: Path) -> None:
        path = state_dir / "sessions" / "listy"
        path.mkdir(parents=True)
        (path / SESSION_META_NAME).write_text('["not", "object"]', encoding="utf-8")
        with pytest.raises(SessionMetaError, match="必须是 JSON 对象"):
            load_session("listy", state_dir=state_dir)


class TestListSessions:
    def test_empty_when_no_sessions_dir(self, state_dir: Path) -> None:
        assert list_sessions(state_dir=state_dir) == []

    def test_returns_newest_first(self, workspace: Path, state_dir: Path) -> None:
        from datetime import datetime, timezone

        for day in (1, 3, 2):
            new_session(
                model="m",
                workspace=workspace,
                state_dir=state_dir,
                now=datetime(2026, 12, day, 10, 0, 0, tzinfo=timezone.utc),
            )

        listed = list_sessions(state_dir=state_dir)
        assert len(listed) == 3
        assert [s.created for s in listed] == sorted(
            (s.created for s in listed), reverse=True
        )

    def test_filters_by_workspace(self, tmp_path: Path, state_dir: Path) -> None:
        ws_a = tmp_path / "a"
        ws_b = tmp_path / "b"
        ws_a.mkdir()
        ws_b.mkdir()
        new_session(model="m", workspace=ws_a, state_dir=state_dir, session_id="in-a")
        new_session(model="m", workspace=ws_b, state_dir=state_dir, session_id="in-b")

        only_a = list_sessions(state_dir=state_dir, workspace=ws_a)
        assert [s.session_id for s in only_a] == ["in-a"]

        only_b = list_sessions(state_dir=state_dir, workspace=ws_b)
        assert [s.session_id for s in only_b] == ["in-b"]

    def test_skips_directories_without_valid_meta(self, workspace: Path, state_dir: Path) -> None:
        """创建中途崩溃的产物：不知道 model / workspace 就无法恢复，跳过但不删。"""
        good = new_session(model="m", workspace=workspace, state_dir=state_dir)
        orphan = state_dir / "sessions" / "crashed-midway"
        orphan.mkdir(parents=True)

        listed = list_sessions(state_dir=state_dir)
        assert [s.session_id for s in listed] == [good.session_id]
        assert orphan.is_dir()  # 留着给人工判断

    def test_ignores_files_in_sessions_dir(self, workspace: Path, state_dir: Path) -> None:
        good = new_session(model="m", workspace=workspace, state_dir=state_dir)
        (state_dir / "sessions" / "stray.txt").write_text("x", encoding="utf-8")
        assert [s.session_id for s in list_sessions(state_dir=state_dir)] == [good.session_id]


class TestIntegrationWithFileSessionLog:
    def test_session_log_writes_into_session_dir(self, workspace: Path, state_dir: Path) -> None:
        """会话身份与落盘日志接得上：events.jsonl 就在会话目录里。"""
        from meteor.context import FileSessionLog
        from meteor.types import Message, UserMessageEvent

        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=state_dir)
        with FileSessionLog(info.events_path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("你好")))

        assert info.events_path.is_file()
        with FileSessionLog(info.events_path) as reopened:
            events = reopened.all_events()
            assert len(events) == 1
            first = events[0]
            assert isinstance(first, UserMessageEvent)
            assert first.message.text == "你好"

    def test_session_info_is_frozen(self, workspace: Path, state_dir: Path) -> None:
        from dataclasses import FrozenInstanceError

        info = new_session(model="m", workspace=workspace, state_dir=state_dir)
        with pytest.raises(FrozenInstanceError):
            setattr(info, "model", "other")


class TestSessionIdValidation:
    @pytest.mark.parametrize("bad_id", ["", "   ", ".", "..", "../escape", "a/b", "a\\b"])
    def test_rejects_invalid_or_traversal_session_id(
        self, bad_id: str, workspace: Path, state_dir: Path
    ) -> None:
        with pytest.raises(SessionError, match="非法"):
            session_path(bad_id, state_dir=state_dir)
        with pytest.raises(SessionError, match="非法"):
            new_session(
                model="deepseek-chat",
                workspace=workspace,
                state_dir=state_dir,
                session_id=bad_id,
            )
        with pytest.raises(SessionError, match="非法"):
            load_session(bad_id, state_dir=state_dir)
