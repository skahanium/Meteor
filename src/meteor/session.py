"""会话身份与目录约定（ADR-0017）。

每个会话一个目录，位于**工作区之外**::

    $XDG_STATE_HOME/meteor/sessions/<session_id>/
        session.json     会话元信息（model / workspace / created / log_version）
        events.jsonl     事件日志（由 FileSessionLog 写）

为什么必须放在工作区之外：会话日志属于宪法层（见 ``docs/20-design/boundary.md``）——
模型能改自己的日志，"模型可见即已记录"（ADR-0008）就失效了。
这不是约定而是硬约束，所以这里做了**主动校验**：
只要解析出的会话目录落在工作区之内，就直接拒绝，而不是默默接受。

为什么用 XDG 状态目录而不是 ``~/.meteor``：XDG 规范把"机器产生的状态"
（``~/.local/state``）与"人为写的配置"（``~/.config``，M1 已用）分开，
十年后仍然成立，也让备份与清理策略天然分离。

权限：POSIX 上目录 ``0o700``（日志含用户输入，可能敏感）；
Windows 的 ACL 语义不同，只留接口并如实说明降级，不假装等价。
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from meteor.types import LOG_FORMAT_VERSION

__all__ = [
    "SESSION_META_NAME",
    "EVENTS_LOG_NAME",
    "SESSION_TEMP_DIR_NAME",
    "session_temp_dir",
    "SessionInfo",
    "SessionError",
    "SessionNotFoundError",
    "SessionLocationError",
    "SessionMetaError",
    "default_state_dir",
    "sessions_dir",
    "session_path",
    "new_session",
    "load_session",
    "list_sessions",
]

#: 会话元信息文件名。
SESSION_META_NAME = "session.json"

#: 事件日志文件名。
EVENTS_LOG_NAME = "events.jsonl"

#: 会话私有临时目录名（工具完整输出落盘等；在会话目录内、工作区外）。
SESSION_TEMP_DIR_NAME = "tmp"

#: POSIX 上会话目录的权限位：只有本人可读写执行。
SESSION_DIR_MODE = 0o700


class SessionError(Exception):
    """会话身份与目录操作的基类异常。"""


class SessionNotFoundError(SessionError):
    """指定的会话不存在。"""


class SessionLocationError(SessionError):
    """会话目录落在工作区之内——违反宪法层硬约束，必须拒绝。"""


class SessionMetaError(SessionError):
    """``session.json`` 缺失或损坏。"""


@dataclass(frozen=True)
class SessionInfo:
    """一个会话的身份与元信息。"""

    session_id: str
    path: Path
    created: str
    model: str
    workspace: Path
    log_version: int = LOG_FORMAT_VERSION

    @property
    def events_path(self) -> Path:
        """事件日志文件路径。"""
        return self.path / EVENTS_LOG_NAME

    @property
    def meta_path(self) -> Path:
        """会话元信息文件路径。"""
        return self.path / SESSION_META_NAME

    @property
    def temp_dir(self) -> Path:
        """会话私有临时目录（按需创建；权限 0o700）。"""
        return self.path / SESSION_TEMP_DIR_NAME

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 ``session.json`` 的字典。"""
        return {
            "session_id": self.session_id,
            "created": self.created,
            "model": self.model,
            "workspace": str(self.workspace),
            "log_version": self.log_version,
        }


def default_state_dir(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """按平台返回 Meteor 的状态目录。

    * POSIX：``$XDG_STATE_HOME``（须为绝对路径），未设置时回落 ``~/.local/state``；
    * Windows：``%LOCALAPPDATA%``，未设置时回落 ``~/AppData/Local``。

    两个参数只为可测试性：测试用 ``env`` / ``platform`` 模拟各平台，不依赖真实环境。
    """
    environ = os.environ if env is None else env
    target = sys.platform if platform is None else platform

    if target.startswith("win"):
        local = environ.get("LOCALAPPDATA", "").strip()
        if local:
            return Path(local) / "meteor"
        return Path.home() / "AppData" / "Local" / "meteor"

    xdg = environ.get("XDG_STATE_HOME", "").strip()
    # XDG 规范：相对路径无效，必须忽略并回落默认值。
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "meteor"
    return Path.home() / ".local" / "state" / "meteor"


def sessions_dir(
    *,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """返回存放全部会话目录的父目录。"""
    base = state_dir if state_dir is not None else default_state_dir(env=env, platform=platform)
    return base / "sessions"


def _validate_session_id(session_id: str) -> None:
    """拒绝空串或带路径分隔符的 session_id，防止逃逸出 sessions 目录。"""
    if (
        not session_id
        or not session_id.strip()
        or "/" in session_id
        or "\\" in session_id
        or session_id in (".", "..")
        or Path(session_id).name != session_id
    ):
        raise SessionError(f"非法的会话 ID：{session_id!r}（不能包含路径分隔符或 '..'）")


def session_path(
    session_id: str,
    *,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """返回指定会话的目录路径（不检查是否存在）。"""
    _validate_session_id(session_id)
    return sessions_dir(state_dir=state_dir, env=env, platform=platform) / session_id


def _ensure_outside_workspace(path: Path, workspace: Path | None) -> None:
    """硬约束：会话目录不得落在工作区之内。

    能力边界文档写明"边界必须由模型够不到的东西来执行"。日志进了工作区，
    模型就能改自己的历史，边界只是装饰。所以这里主动校验并拒绝——
    典型触发场景是用户把 ``XDG_STATE_HOME`` 指到了项目目录里。
    """
    if workspace is None:
        return
    resolved = path.resolve()
    ws = workspace.resolve()
    if resolved == ws or ws in resolved.parents:
        raise SessionLocationError(
            f"会话目录 {resolved} 位于工作区 {ws} 之内——会话日志属于宪法层，"
            + "必须放在模型够不到的工作区之外。"
            + "请检查 XDG_STATE_HOME / LOCALAPPDATA 是否指向了项目目录。"
        )


def _make_session_id(now: datetime | None = None) -> str:
    """生成会话 ID：UTC 时间戳 + 随机后缀，字典序即时间序。"""
    moment = now if now is not None else datetime.now(timezone.utc)
    return f"{moment.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _secure_directory(path: Path) -> bool:
    """把目录权限收紧到 ``0o700``；Windows 上无法等价做到，返回 False。"""
    if sys.platform.startswith("win"):
        # Windows 用 ACL 而非权限位，语义不同：留接口并如实说明，不假装等价。
        return False
    os.chmod(path, SESSION_DIR_MODE)
    return True


def new_session(
    *,
    model: str,
    workspace: Path,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    session_id: str | None = None,
    now: datetime | None = None,
    id_factory: Callable[[], str] | None = None,
) -> SessionInfo:
    """创建一个新会话目录并写入 ``session.json``。

    Raises:
        SessionLocationError: 会话目录落在工作区之内（宪法层硬约束）。
        SessionError: ``session_id`` 已被占用。
    """
    if not model or not model.strip():
        raise SessionError("会话必须记录 model，否则无法恢复")

    resolved_workspace = workspace.expanduser().resolve()
    sid = session_id if session_id is not None else (id_factory() if id_factory is not None else _make_session_id(now))
    path = session_path(sid, state_dir=state_dir, env=env, platform=platform)
    _ensure_outside_workspace(path, resolved_workspace)

    if path.exists():
        raise SessionError(f"会话 {sid!r} 已存在：{path}")

    path.mkdir(parents=True, exist_ok=False)
    _secure_directory(path)

    moment = now if now is not None else datetime.now(timezone.utc)
    info = SessionInfo(
        session_id=sid,
        path=path,
        created=moment.isoformat(timespec="seconds"),
        model=model,
        workspace=resolved_workspace,
    )
    path.joinpath(SESSION_META_NAME).write_text(
        json.dumps(info.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return info


def session_temp_dir(info: SessionInfo) -> Path:
    """返回会话私有临时目录路径（不保证已存在，写入方按需创建并收紧权限）。"""
    return info.temp_dir


def load_session(
    session_id: str,
    *,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> SessionInfo:
    """按 ID 载入会话元信息。

    Raises:
        SessionNotFoundError: 会话目录不存在（错误信息带 ID 与实际查找路径）。
        SessionMetaError: ``session.json`` 缺失、不是合法 JSON 或缺字段。
    """
    path = session_path(session_id, state_dir=state_dir, env=env, platform=platform)
    if not path.is_dir():
        raise SessionNotFoundError(f"会话 {session_id!r} 不存在（查找路径：{path}）")

    meta_path = path / SESSION_META_NAME
    if not meta_path.is_file():
        raise SessionMetaError(f"会话 {session_id!r} 缺少元信息文件：{meta_path}")

    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SessionMetaError(f"会话 {session_id!r} 的元信息不是合法 JSON：{exc.msg}") from exc
    if not isinstance(raw, dict):
        raise SessionMetaError(
            f"会话 {session_id!r} 的元信息必须是 JSON 对象，实际为 {type(raw).__name__}"
        )

    try:
        return SessionInfo(
            session_id=str(raw["session_id"]),
            path=path,
            created=str(raw["created"]),
            model=str(raw["model"]),
            workspace=Path(str(raw["workspace"])),
            log_version=int(raw.get("log_version", LOG_FORMAT_VERSION)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionMetaError(f"会话 {session_id!r} 的元信息字段缺失或类型不对：{exc}") from exc


def list_sessions(
    *,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    workspace: Path | None = None,
) -> list[SessionInfo]:
    """列出全部会话，按创建时间倒序（最近的在前）。

    ``workspace`` 非空时只返回该工作区的会话——多个项目共用同一个状态目录时需要过滤。

    元信息缺失或损坏的会话目录会被跳过：那是创建中途崩溃的产物，
    不知道 model / workspace 就无法恢复。目录本身留着不删，留给人工判断。
    """
    root = sessions_dir(state_dir=state_dir, env=env, platform=platform)
    if not root.is_dir():
        return []

    wanted = workspace.expanduser().resolve() if workspace is not None else None
    sessions: list[SessionInfo] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            info = load_session(child.name, state_dir=state_dir, env=env, platform=platform)
        except (SessionNotFoundError, SessionMetaError):
            continue
        if wanted is not None and info.workspace.resolve() != wanted:
            continue
        sessions.append(info)

    sessions.sort(key=lambda item: (item.created, item.session_id), reverse=True)
    return sessions
