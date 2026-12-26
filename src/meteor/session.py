"""会话身份与目录约定（ADR-0017 / ADR-0018）。

每个会话一个日志目录，位于**工作区之外**；临时目录与快照目录是同状态目录下的兄弟目录（M5-8 / ADR-0018）::

    $XDG_STATE_HOME/meteor/sessions/<session_id>/
        session.json     会话元信息（model / workspace / created / log_version / budget）
        events.jsonl     事件日志（由 FileSessionLog 写）
    $XDG_STATE_HOME/meteor/tmp/<session_id>/        会话私有临时目录（边界内、模型可读）
    $XDG_STATE_HOME/meteor/snapshots/<session_id>/  写前快照目录（宪法层、模型不可读写）

为什么必须放在工作区之外：会话日志与写前快照属于宪法层（见
``docs/20-design/boundary.md``）——模型能改自己的日志，"模型可见即已记录"
（ADR-0008）就失效了；临时目录也必须在工作区之外，才能稳定地作为能力边界的一部分。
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
import math
import os
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from meteor.permission.paths import is_within
from meteor.types import LOG_FORMAT_VERSION

__all__ = [
    "SESSION_META_NAME",
    "EVENTS_LOG_NAME",
    "SESSION_TEMP_DIR_NAME",
    "TEMP_DIR_NAME",
    "SNAPSHOT_DIR_NAME",
    "session_temp_dir",
    "snapshot_dir",
    "ensure_session_temp_dir",
    "ensure_snapshot_dir",
    "migrate_legacy_temp_dir",
    "SessionInfo",
    "SessionBudget",
    "SessionError",
    "SessionNotFoundError",
    "SessionLocationError",
    "SessionMetaError",
    "default_state_dir",
    "sessions_dir",
    "session_path",
    "new_session",
    "load_session",
    "save_session_budget",
    "list_sessions",
]

#: 会话元信息文件名。
SESSION_META_NAME = "session.json"

#: 事件日志文件名。
EVENTS_LOG_NAME = "events.jsonl"

#: 状态目录下的临时目录容器名：``<state_dir>/tmp/<session_id>/``（M5-8 按 ADR-0018 迁移）。
TEMP_DIR_NAME = "tmp"

#: 状态目录下的快照目录容器名：``<state_dir>/snapshots/<session_id>/``（模型不可读写，M5-8）。
SNAPSHOT_DIR_NAME = "snapshots"

#: 旧版（M4）会话目录内的临时目录名 ``<session>/tmp/``；保留用于旧路径迁移与兼容。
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
class SessionBudget:
    """会话里**钉住**的预算上限：只有用户显式指定的维度才有值。

    ``max_tokens`` / ``max_cost`` 是会话累计的上限——如果每次启动都以当次参数为准，
    重启一次就清零，等于重启就能绕过上限。所以显式指定过的上限要跟着会话走：
    恢复或分叉时，命令行没有再次指定的维度沿用这里的值。

    ``None`` 表示"这个维度没有钉住"，恢复时它跟随本次启动的其余配置
    （环境变量 / ``config.toml`` / 默认值）——**不是**"不限制"。
    ``max_cost`` 以元为单位，需要完整的价目表才会生效；价目表本身不在这里，
    它是每次启动的配置。
    """

    max_steps: int | None = None
    max_tokens: int | None = None
    max_cost: float | None = None

    @property
    def is_empty(self) -> bool:
        """三个维度都没有钉住。"""
        return self.max_steps is None and self.max_tokens is None and self.max_cost is None

    def to_dict(self) -> dict[str, Any]:
        """只写出钉住的维度（没有钉任何维度时调用方不写 ``budget`` 键）。"""
        data: dict[str, Any] = {}
        for name in ("max_steps", "max_tokens", "max_cost"):
            value = getattr(self, name)
            if value is not None:
                data[name] = value
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> SessionBudget:
        """严格解析 ``session.json`` 的 ``budget``；``None``（旧文件没有这个键）视为空。

        Raises:
            SessionMetaError: 类型不对、不是正数，或含有未知的维度。
        """
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise SessionMetaError(f"session.json 的 budget 必须是对象，实际为 {type(raw).__name__}")
        unknown = sorted(set(raw) - {"max_steps", "max_tokens", "max_cost"})
        if unknown:
            raise SessionMetaError(f"session.json 的 budget 含未知字段：{', '.join(unknown)}")
        values: dict[str, Any] = {}
        for name in ("max_steps", "max_tokens", "max_cost"):
            value = raw.get(name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SessionMetaError(
                    f"session.json 的 budget.{name} 必须是正数或 null，实际为 {value!r}"
                )
            if name == "max_cost":
                number = float(value)
            else:
                if not isinstance(value, int):
                    raise SessionMetaError(
                        f"session.json 的 budget.{name} 必须是正整数或 null，实际为 {value!r}"
                    )
                number = value
            if not math.isfinite(number) or number <= 0:
                raise SessionMetaError(
                    f"session.json 的 budget.{name} 必须是正数，实际为 {value!r}"
                )
            values[name] = number
        return cls(**values)


@dataclass(frozen=True)
class SessionInfo:
    """一个会话的身份与元信息。"""

    session_id: str
    path: Path
    created: str
    model: str
    workspace: Path
    log_version: int = LOG_FORMAT_VERSION
    #: 显式指定过、需要跟着会话走的预算上限（旧会话没有记录时为空）。
    budget: SessionBudget = field(default_factory=SessionBudget)

    @property
    def events_path(self) -> Path:
        """事件日志文件路径。"""
        return self.path / EVENTS_LOG_NAME

    @property
    def meta_path(self) -> Path:
        """会话元信息文件路径。"""
        return self.path / SESSION_META_NAME

    @property
    def state_dir(self) -> Path:
        """会话状态目录（``<state_dir>/sessions/<session_id>`` 的上两级）。"""
        return self.path.parent.parent

    @property
    def temp_dir(self) -> Path:
        """会话私有临时目录：``<state_dir>/tmp/<session_id>/``（权限 0o700，边界内可读）。

        按 ADR-0018 约定不复用会话日志目录（那是宪法层，模型不许碰）。
        旧会话（M4）的 ``<session>/tmp`` 由 ``migrate_legacy_temp_dir`` 迁移。
        """
        return self.state_dir / TEMP_DIR_NAME / self.session_id

    @property
    def snapshot_dir(self) -> Path:
        """写前快照目录：``<state_dir>/snapshots/<session_id>/``（0o700，宪法层不可读写）。"""
        return self.state_dir / SNAPSHOT_DIR_NAME / self.session_id

    @property
    def legacy_temp_dir(self) -> Path:
        """旧版（M4）会话目录内的临时目录 ``<session>/tmp``，仅用于迁移。"""
        return self.path / SESSION_TEMP_DIR_NAME

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 ``session.json`` 的字典（没有钉住预算时不写 ``budget`` 键）。"""
        data: dict[str, Any] = {
            "session_id": self.session_id,
            "created": self.created,
            "model": self.model,
            "workspace": str(self.workspace),
            "log_version": self.log_version,
        }
        if not self.budget.is_empty:
            data["budget"] = self.budget.to_dict()
        return data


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
    """硬约束：会话日志 / 临时 / 快照目录都不得落在工作区之内。

    能力边界文档写明"边界必须由模型够不到的东西来执行"。日志进了工作区，
    模型就能改自己的历史，边界只是装饰。所以这里主动校验并拒绝——
    典型触发场景是用户把 ``XDG_STATE_HOME`` 指到了项目目录里。
    """
    if workspace is None:
        return
    # 与权限判定同一套比较（macOS 上大小写不敏感）：Proj 与 proj 是同一个目录。
    if is_within(path, workspace):
        resolved = path.expanduser().resolve()
        ws = workspace.expanduser().resolve()
        raise SessionLocationError(
            f"会话目录 {resolved} 位于工作区 {ws} 之内——会话日志/临时/快照目录"
            + "属于宪法层与边界约定，必须放在工作区之外。"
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


def _ensure_private_dir(path: Path, *, workspace: Path | None) -> Path:
    """确保目录存在、位于工作区之外、权限 ``0o700``。

    容器目录（``<state_dir>/tmp`` / ``<state_dir>/snapshots``）只在**本次新建**时收紧到
    ``0o700``：已存在的容器可能是用户自选目录（极端情况如 ``--state-dir /`` 会撞上系统
    ``/tmp``），不能悄悄改别人的权限位。
    """
    _ensure_outside_workspace(path, workspace)
    if path.exists() and not path.is_dir():
        raise SessionError(f"会话目录路径被文件占用：{path}")
    container = path.parent
    if container.name in (TEMP_DIR_NAME, SNAPSHOT_DIR_NAME):
        _ensure_outside_workspace(container, workspace)
        if container.exists() and not container.is_dir():
            raise SessionError(f"会话目录容器被文件占用：{container}")
        if not container.exists():
            container.mkdir(parents=True, exist_ok=True)
            _secure_directory(container)
    path.mkdir(parents=True, exist_ok=True)
    _secure_directory(path)
    return path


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
    budget: SessionBudget | None = None,
) -> SessionInfo:
    """创建一个新会话目录并写入 ``session.json``。

    Args:
        budget: 需要跟着会话走的预算上限（显式指定过的维度）；``None`` 表示不记录。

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

    # 先校验三处目录都在工作区之外，再创建任何一个——避免半成品目录留在工作区内。
    temp_dir = path.parent.parent / TEMP_DIR_NAME / sid
    snapshot_dir_path = path.parent.parent / SNAPSHOT_DIR_NAME / sid
    _ensure_outside_workspace(temp_dir, resolved_workspace)
    _ensure_outside_workspace(snapshot_dir_path, resolved_workspace)

    temp_existed = temp_dir.exists()
    snapshot_existed = snapshot_dir_path.exists()
    # 悬空符号链接：exists() 为假，但 mkdir 会抛裸的 FileExistsError。
    if path.is_symlink():
        raise SessionError(f"会话 {sid!r} 的位置被符号链接占用：{path}")
    container = path.parent
    container_existed = container.is_dir()
    try:
        path.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise SessionError(f"会话 {sid!r} 已存在：{path}") from exc
    try:
        if not container_existed:
            # 会话 ID（含创建时间）不必让本机其他用户看到；只在本次新建容器时收紧。
            _secure_directory(container)
        _secure_directory(path)
        moment = now if now is not None else datetime.now(timezone.utc)
        info = SessionInfo(
            session_id=sid,
            path=path,
            created=moment.isoformat(timespec="seconds"),
            model=model,
            workspace=resolved_workspace,
            budget=budget if budget is not None else SessionBudget(),
        )
        path.joinpath(SESSION_META_NAME).write_text(
            json.dumps(info.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _ensure_private_dir(info.temp_dir, workspace=resolved_workspace)
        _ensure_private_dir(info.snapshot_dir, workspace=resolved_workspace)
    except BaseException:
        # 创建中途失败（只读/磁盘满等）不能留下半成品会话目录与空目录。
        # 失败前已存在的孤儿临时/快照目录不动（可能是别的崩溃会话留下的文件）。
        if not snapshot_existed:
            shutil.rmtree(snapshot_dir_path, ignore_errors=True)
        if not temp_existed:
            shutil.rmtree(temp_dir, ignore_errors=True)
        shutil.rmtree(path, ignore_errors=True)
        for container in (temp_dir.parent, snapshot_dir_path.parent):
            try:
                container.rmdir()
            except OSError:
                pass
        raise
    return info


def session_temp_dir(info: SessionInfo) -> Path:
    """返回会话私有临时目录路径（按 ADR-0018 位于 ``<state_dir>/tmp/<session_id>``）。"""
    return info.temp_dir


def snapshot_dir(info: SessionInfo) -> Path:
    """返回会话写前快照目录路径（``<state_dir>/snapshots/<session_id>``）。"""
    return info.snapshot_dir


def ensure_session_temp_dir(info: SessionInfo) -> Path:
    """确保会话临时目录存在、在工作区之外且权限 ``0o700``（旧会话按需创建）。"""
    return _ensure_private_dir(info.temp_dir, workspace=info.workspace)


def ensure_snapshot_dir(info: SessionInfo) -> Path:
    """确保快照目录存在、在工作区之外且权限 ``0o700``（旧会话按需创建）。"""
    return _ensure_private_dir(info.snapshot_dir, workspace=info.workspace)


def migrate_legacy_temp_dir(info: SessionInfo) -> tuple[str, ...]:
    """把旧版 ``<session>/tmp`` 里的文件迁移到 ``<state_dir>/tmp/<session_id>``。

    M4 把 spill 目录放在会话目录内；M5-8 按 ADR-0018 迁到状态目录下的独立 ``tmp/``
    （日志目录回到纯宪法层）。旧会话恢复时调用本函数：

    * **移动而非删除**：文件搬到新位置，内容不丢；
    * **冲突不覆盖**：新位置已有同名文件时保留旧文件并给出警告；
    * 子目录 / 符号链接 / 移动失败的文件全部留在原处并给出警告，绝不静默丢文件；
    * 迁移完成后若旧目录已空则移除，否则保留并已在上面的警告里说明。

    Returns:
        人可读的迁移警告（无旧目录时为空元组）。
    """
    legacy = info.legacy_temp_dir
    if not legacy.exists() and not legacy.is_symlink():
        return ()
    if legacy.is_symlink():
        try:
            if legacy.resolve() == info.temp_dir.resolve():
                return ()
        except OSError:
            pass
        # 不跟随符号链接迁移：旧路径是链接时留在原处并明确提示，绝不搬走链接目标里的文件。
        return (f"旧临时路径 {legacy} 是符号链接，跳过迁移（请人工确认后处理）。",)
    if not legacy.is_dir():
        return (f"旧临时路径 {legacy} 不是目录，未迁移。",)

    try:
        new_dir = _ensure_private_dir(info.temp_dir, workspace=info.workspace)
    except SessionLocationError:
        raise
    except OSError as exc:
        return (
            f"无法创建新临时目录 {info.temp_dir}：{exc}（旧临时文件保留在 {legacy}）",
        )
    warnings: list[str] = []
    migrated = 0
    try:
        entries = sorted(legacy.iterdir())
    except OSError as exc:
        return (f"无法读取旧临时目录 {legacy}：{exc}（未迁移）",)
    for entry in entries:
        if entry.is_symlink():
            # 绝不跟随/搬移符号链接（跨文件系统移动目录链接时 shutil.move 会遍历目标）。
            warnings.append(
                f"旧临时目录里的符号链接未迁移：{entry.name}（仍留在 {legacy}）"
            )
            continue
        if entry.is_dir():
            warnings.append(
                f"旧临时目录里的子目录未迁移：{entry.name}（仍留在 {legacy}）"
            )
            continue
        target = new_dir / entry.name
        if target.exists() or target.is_symlink():
            warnings.append(
                f"旧临时文件 {entry.name} 与新位置同名，已保留旧文件未覆盖（{legacy}）"
            )
            continue
        try:
            shutil.move(str(entry), str(target))
            migrated += 1
        except OSError as exc:
            warnings.append(
                f"迁移旧临时文件 {entry.name} 失败：{exc}（文件保留在 {legacy}）"
            )

    if migrated:
        warnings.append(
            f"旧临时目录的 {migrated} 个文件已迁移到 {new_dir}（来自 {legacy}）"
        )
    try:
        legacy.rmdir()
    except OSError:
        # 还有未迁移的文件/子目录：保留旧目录（已有对应警告）。
        pass
    return tuple(warnings)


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
        budget = SessionBudget.from_dict(raw.get("budget"))
    except SessionMetaError as exc:
        raise SessionMetaError(f"会话 {session_id!r} 的元信息有误：{exc}") from exc
    # 元信息里的 ID 决定临时/快照目录的位置：它必须与正在载入的目录一致，
    # 否则一个被改过的 session.json 就能把目录指到状态目录之外。
    recorded_id = str(raw.get("session_id", ""))
    if recorded_id != session_id:
        raise SessionMetaError(
            f"会话 {session_id!r} 的元信息记录了另一个 ID {recorded_id!r}，拒绝载入"
        )
    try:
        return SessionInfo(
            session_id=recorded_id,
            path=path,
            created=str(raw["created"]),
            model=str(raw["model"]),
            workspace=Path(str(raw["workspace"])),
            log_version=int(raw.get("log_version", LOG_FORMAT_VERSION)),
            budget=budget,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionMetaError(f"会话 {session_id!r} 的元信息字段缺失或类型不对：{exc}") from exc


def save_session_budget(info: SessionInfo, budget: SessionBudget) -> SessionInfo:
    """把预算记录写回 ``session.json``（原子替换），返回更新后的 ``SessionInfo``。

    只改 ``budget`` 键，其余内容（包括将来版本可能添加的未知字段）原样保留。
    """
    meta_path = info.meta_path
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionMetaError(f"会话 {info.session_id!r} 的元信息无法读取：{exc}") from exc
    if not isinstance(raw, dict):
        raise SessionMetaError(
            f"会话 {info.session_id!r} 的元信息必须是 JSON 对象，实际为 {type(raw).__name__}"
        )
    if budget.is_empty:
        raw.pop("budget", None)
    else:
        raw["budget"] = budget.to_dict()
    payload = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".session.", suffix=".tmp", dir=str(info.path))
    tmp_path = Path(tmp_name)
    try:
        # 临时文件默认 0600；换上去之后保持 session.json 原有的权限位，不悄悄改权限。
        os.chmod(fd, stat.S_IMODE(meta_path.stat().st_mode))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, meta_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return replace(info, budget=budget)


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
