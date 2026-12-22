"""M2-7 故障注入：会话日志在各种坏掉的方式下都必须是**可诊断**的。

五种故障各有断言（施工单逐条）：

1. 写入中途进程被杀（尾部半行）；
2. 磁盘只读（日志目录不可写）;
3. 日志文件被截断（中间行不完整）;
4. 格式版本不匹配（``version: 99``）;
5. ``session.json`` 缺失或损坏。

共同纪律：**能救的救（半行），不能救的明确报错（中间行损坏、版本不匹配）**，
绝不能静默跳过——那等于伪造历史。
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from meteor.agent import RecoveryError, fork_agent, restore_agent
from meteor.app.session_wiring import SessionWiringError, resume_session
from meteor.cancel import CancelToken
from meteor.context import FileSessionLog, ForkPoint, LogCorruptedError, LogFormatError
from meteor.context.log import read_events_readonly
from meteor.session import (
    SessionInfo,
    SessionMetaError,
    SessionNotFoundError,
    load_session,
    new_session,
)
from meteor.tools import create_builtin_registry
from meteor.types import (
    AssistantMessageEvent,
    Message,
    ModelRequest,
    ModelStreamEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
)


class _NullProvider:
    def stream(self, request: ModelRequest, cancel: CancelToken) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("故障注入测试不应调用模型")


def _session(tmp_path: Path) -> SessionInfo:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return new_session(
        model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
    )


def _seed(info: SessionInfo, *, turns: int = 1) -> None:
    """写入若干完整的 turn。"""
    log = FileSessionLog(info.events_path)
    for index in range(turns):
        log.append(UserMessageEvent(agent_id="root", message=Message.user(f"问{index}")))
        log.append(TurnStartedEvent(agent_id="root", turn_id=f"t{index}"))
        log.append(
            AssistantMessageEvent(
                agent_id="root", message=Message.assistant(f"答{index}"), finish_reason="stop"
            )
        )
        log.append(
            TurnFinishedEvent(agent_id="root", turn_id=f"t{index}", finish_reason="stop")
        )
    log.close()


# --------------------------------------------------------------------------- #
# 1. 写入中途进程被杀（尾部半行）
# --------------------------------------------------------------------------- #


class TestCrashMidWrite:
    def test_half_line_is_dropped_with_warning(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        _seed(info)
        with Path(info.events_path).open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "mess')

        with FileSessionLog(info.events_path, create=False) as log:
            assert len(log.all_events()) == 4, "完整事件一条都不能丢"
            assert any("半行" in item for item in log.warnings), "必须留痕"

    def test_half_line_does_not_break_subsequent_appends(self, tmp_path: Path) -> None:
        """丢弃半行后仍能继续追加——否则半行会和新行粘成垃圾。"""
        info = _session(tmp_path)
        _seed(info)
        with Path(info.events_path).open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "mess')

        with FileSessionLog(info.events_path, create=False) as log:
            stamped = log.append(
                UserMessageEvent(agent_id="root", message=Message.user("恢复后继续"))
            )
            assert stamped.seq == 5

        with FileSessionLog(info.events_path, create=False) as reopened:
            assert len(reopened.all_events()) == 5

    def test_restore_accepts_half_line_by_default(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        _seed(info)
        with Path(info.events_path).open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "m')

        restored = restore_agent(
            info,
            model=_NullProvider(),
            tools=create_builtin_registry(),
        )
        try:
            assert len(restored.agent.log.all_events()) == 4
            assert restored.warnings
        finally:
            restored.close()

    def test_restore_can_reject_half_line(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        _seed(info)
        with Path(info.events_path).open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "m')

        with pytest.raises(RecoveryError, match="不完整"):
            restore_agent(
                info,
                model=_NullProvider(),
                tools=create_builtin_registry(),
                allow_truncated_tail=False,
            )

    def test_fork_does_not_repair_source_half_line(self, tmp_path: Path) -> None:
        """分叉只读源日志：半行只记 warnings，不改原文件。"""
        info = _session(tmp_path)
        _seed(info)
        with Path(info.events_path).open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "seq": 99, "m')
        before = Path(info.events_path).read_bytes()

        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=_NullProvider(),
            tools=create_builtin_registry(),
        )
        try:
            assert any("残行" in item for item in forked.warnings)
        finally:
            forked.close()

        assert Path(info.events_path).read_bytes() == before


# --------------------------------------------------------------------------- #
# 2. 磁盘只读
# --------------------------------------------------------------------------- #


class TestReadOnlyDirectory:
    def test_append_to_readonly_file_raises_clearly(self, tmp_path: Path) -> None:
        """日志文件只读时追加必须报错，而不是静默丢数据。"""
        info = _session(tmp_path)
        _seed(info)
        path = Path(info.events_path)
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

        try:
            # 打开追加模式就要写权限：只读文件在打开时就明确失败，不会先成功再静默丢数据。
            with pytest.raises(PermissionError):
                log = FileSessionLog(path, create=False)
                log.append(UserMessageEvent(agent_id="root", message=Message.user("写不进去")))
        finally:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

    @pytest.mark.skipif(
        os.geteuid() == 0, reason="root 不受权限位约束，只读目录测不出效果"
    )
    def test_readonly_directory_cannot_create_session(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        state_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        try:
            with pytest.raises(PermissionError):
                new_session(
                    model="deepseek-chat",
                    workspace=tmp_path / "ws",
                    state_dir=state_dir,
                )
        finally:
            state_dir.chmod(stat.S_IRWXU)

    def test_readonly_log_is_still_readable(self, tmp_path: Path) -> None:
        """只读日志仍能读回历史——恢复不写也能完成。"""
        info = _session(tmp_path)
        _seed(info)
        path = Path(info.events_path)
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        try:
            events, _ = read_events_readonly(path)
            assert len(events) == 4
        finally:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)


# --------------------------------------------------------------------------- #
# 3. 日志文件被截断（中间行不完整）
# --------------------------------------------------------------------------- #


class TestTruncatedMiddleLine:
    def test_corrupted_middle_line_raises(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        _seed(info, turns=2)
        path = Path(info.events_path)
        lines = path.read_text(encoding="utf-8").splitlines()
        # 破坏中间一行（不是末行）。
        lines[3] = lines[3][:20]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with pytest.raises(LogCorruptedError):
            FileSessionLog(path, create=False)

    def test_truncated_file_with_missing_tail_is_readable(self, tmp_path: Path) -> None:
        """文件被截断在行边界上（末行完整）：等于丢掉后半段，仍可读。"""
        info = _session(tmp_path)
        _seed(info, turns=2)
        path = Path(info.events_path)
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(lines[:5]) + "\n", encoding="utf-8")

        events, _ = read_events_readonly(path)
        assert len(events) == 4

    def test_restore_rejects_dirty_truncated_log(self, tmp_path: Path) -> None:
        """截断在 turn 中间留下的半轮，在严格模式下被拒绝并报出具体问题。"""
        info = _session(tmp_path)
        _seed(info, turns=2)
        path = Path(info.events_path)
        lines = path.read_text(encoding="utf-8").splitlines()
        # 行 0 是日志头；砍到第 7 行 = 留下第二轮的 turn_started 但没有收尾。
        path.write_text("\n".join(lines[:7]) + "\n", encoding="utf-8")

        with pytest.raises(RecoveryError) as exc_info:
            restore_agent(
                info,
                model=_NullProvider(),
                tools=create_builtin_registry(),
            )
        assert any("缺少 TurnFinishedEvent" in item for item in exc_info.value.problems)


# --------------------------------------------------------------------------- #
# 4. 格式版本不匹配
# --------------------------------------------------------------------------- #


class TestFormatVersionMismatch:
    def test_version_99_raises_clearly(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        path = Path(info.events_path)
        path.write_text(
            json.dumps({"__meteor__": "log_header", "version": 99, "created": "x"}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(LogFormatError) as exc_info:
            FileSessionLog(path, create=False)
        assert "99" in str(exc_info.value)

    def test_version_mismatch_is_not_masked_by_non_strict(self, tmp_path: Path) -> None:
        """真损坏没有"带病继续"的选项：strict=False 也照样拒绝。"""
        info = _session(tmp_path)
        path = Path(info.events_path)
        path.write_text(
            json.dumps({"__meteor__": "log_header", "version": 99, "created": "x"}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(LogFormatError):
            restore_agent(
                info,
                model=_NullProvider(),
                tools=create_builtin_registry(),
                strict=False,
            )

    def test_readonly_reader_also_rejects_version_mismatch(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        path = Path(info.events_path)
        path.write_text(
            json.dumps({"__meteor__": "log_header", "version": 99, "created": "x"}) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(LogFormatError):
            read_events_readonly(path)

    def test_missing_header_raises(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        path = Path(info.events_path)
        path.write_text('{"type": "user_message"}\n', encoding="utf-8")
        with pytest.raises(LogFormatError, match="日志头"):
            FileSessionLog(path, create=False)


# --------------------------------------------------------------------------- #
# 5. session.json 缺失或损坏
# --------------------------------------------------------------------------- #


class TestSessionMetaBroken:
    def test_missing_meta_raises_clearly(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        Path(info.meta_path).unlink()
        with pytest.raises(SessionMetaError, match="缺少元信息"):
            load_session(info.session_id, state_dir=tmp_path / "state")

    def test_broken_json_meta_raises_clearly(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        Path(info.meta_path).write_text("{不是合法 JSON", encoding="utf-8")
        with pytest.raises(SessionMetaError, match="不是合法 JSON"):
            load_session(info.session_id, state_dir=tmp_path / "state")

    def test_meta_missing_field_raises_clearly(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        path = Path(info.meta_path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        del raw["model"]
        path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(SessionMetaError, match="字段缺失"):
            load_session(info.session_id, state_dir=tmp_path / "state")

    def test_meta_not_object_raises(self, tmp_path: Path) -> None:
        info = _session(tmp_path)
        Path(info.meta_path).write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(SessionMetaError, match="必须是 JSON 对象"):
            load_session(info.session_id, state_dir=tmp_path / "state")

    def test_unknown_session_id_raises_with_path(self, tmp_path: Path) -> None:
        with pytest.raises(SessionNotFoundError) as exc_info:
            load_session("nope", state_dir=tmp_path / "state")
        assert "nope" in str(exc_info.value)
        assert "查找路径" in str(exc_info.value)

    def test_resume_surfaces_meta_error_as_wiring_error(self, tmp_path: Path) -> None:
        """CLI 层把会话错误转成可读提示，而不是裸露的异常。"""
        info = _session(tmp_path)
        Path(info.meta_path).unlink()
        with pytest.raises(SessionMetaError):
            resume_session(
                info.session_id,
                provider=_NullProvider(),
                tools=create_builtin_registry(),
                state_dir=tmp_path / "state",
            )

    def test_list_sessions_skips_broken_meta(self, tmp_path: Path) -> None:
        """元信息损坏的会话目录被跳过（创建中途崩溃的产物），不是报错。"""
        from meteor.session import list_sessions

        good = _session(tmp_path)
        broken = new_session(
            model="deepseek-chat",
            workspace=tmp_path / "ws",
            state_dir=tmp_path / "state",
            session_id="broken",
        )
        Path(broken.meta_path).write_text("{坏掉", encoding="utf-8")

        sessions = list_sessions(state_dir=tmp_path / "state")
        ids = [item.session_id for item in sessions]
        assert good.session_id in ids
        assert "broken" not in ids


# --------------------------------------------------------------------------- #
# 恢复失败不留半成品
# --------------------------------------------------------------------------- #


class TestNoHalfBakedState:
    def test_failed_restore_does_not_leave_open_handle(self, tmp_path: Path) -> None:
        """校验失败时日志句柄被关闭、不泄漏，且文件不被改写。"""
        info = _session(tmp_path)
        _seed(info, turns=2)
        path = Path(info.events_path)
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(lines[:7]) + "\n", encoding="utf-8")  # 留下半轮

        with pytest.raises(RecoveryError):
            restore_agent(
                info,
                model=_NullProvider(),
                tools=create_builtin_registry(),
            )
        # 文件没有被改写（恢复失败不写任何东西）。
        assert len(path.read_text(encoding="utf-8").splitlines()) == 7

    def test_wiring_error_is_actionable(self, tmp_path: Path) -> None:
        with pytest.raises(SessionWiringError, match="没有可恢复的会话"):
            from meteor.app.session_wiring import resume_latest_session

            resume_latest_session(
                provider=_NullProvider(),
                tools=create_builtin_registry(),
                state_dir=tmp_path / "state",
            )
