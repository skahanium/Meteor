"""默认档写隔离的私有目录（M7-7 / ADR-0004 / ADR-0024）。

默认档（``write_isolation == "private-dir"``）让子智能体**读工作区、只写**
``<工作区>/.meteor/agents/<agent_id>/``：

* **创建与权限**：目录（以及容器 ``.meteor`` / ``.meteor/agents`` 在新建时）
  收紧到 ``0o700``；``agent_id`` 必须是单段安全名字（不能含路径分隔符或 ``..``）；
* **残留处理**：创建前若同名目录已存在（上一次异常中断留下的），先清掉再重建；
* **清理策略（按会话保留）**：子智能体结束后的目录在**会话内保留**，供父智能体
  审查与合并产物；根句柄登记本会话创建的目录，``SessionStartup.close()`` 调
  ``cleanup_private_dirs`` 删除并回收空的 ``.meteor/agents`` / ``.meteor``；
  会话异常中断来不及跑关闭清理时，下次派生同名子智能体前会清掉残留；
* **产物清单**：``scan_private_dir`` 从目录扫描得出（不靠模型自报），路径相对工作区
  （形如 ``.meteor/agents/<id>/out.md``），供回传的 ``changes`` 使用；
  **缓存 / 元数据目录不进清单**（``__pycache__`` / ``.pytest_cache`` 等，与工程档
  ``worktrees.EXCLUDED_DIRS`` 同口径——子智能体自跑测试的副产物不该被父合并回主工作区）。

本模块只依赖标准库与 ``permission.paths``（路径包含判定与 M3/M5 同口径）。
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from pathlib import Path
from typing import Any

from meteor.permission.paths import is_within, normalize

__all__ = [
    "EXCLUDED_DIR_NAMES",
    "fold_name",
    "PRIVATE_AGENTS_DIR",
    "PrivateDirError",
    "private_dir_for",
    "prepare_private_dir",
    "register_private_dir",
    "cleanup_private_dirs",
    "scan_private_dir",
    "collect_private_changes",
]

#: 工作区内的私有目录容器的相对路径（``.meteor/agents``）。
PRIVATE_AGENTS_DIR = Path(".meteor") / "agents"

#: 不进改动清单的缓存 / 元数据目录名（与工程档 ``agent/worktrees.py::EXCLUDED_DIRS``
#: 同口径）。**这里不能排除 ``.meteor``**——私有目录本身就在 ``.meteor/agents/<id>/`` 里。
EXCLUDED_DIR_NAMES: tuple[str, ...] = (
    ".git",
    ".pytest_cache",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
)

#: POSIX 上私有目录的权限：仅本人可读写执行。
_PRIVATE_MODE = 0o700


class PrivateDirError(ValueError):
    """私有目录无法安全创建或清理（非法 id / 容器被符号链接占用等）。"""


def fold_name(name: str) -> str:
    """文件系统眼的"同名"（NFC 规范化 + 大小写折叠）——与 ``worktrees.fold_name`` 同口径。"""
    return unicodedata.normalize("NFC", name).casefold()


def _validate_agent_component(agent_id: str) -> str:
    if not agent_id or agent_id in (".", ".."):
        raise PrivateDirError(f"非法的子智能体 id：{agent_id!r}")
    if any(char in agent_id for char in ("/", "\\", "\x00")):
        raise PrivateDirError(
            f"非法的子智能体 id {agent_id!r}：不能包含路径分隔符（私有目录必须是工作区内的单段目录名）。"
        )
    return agent_id


def private_dir_for(workspace: Path, agent_id: str) -> Path:
    """返回工作区内该子智能体的私有目录路径（不碰文件系统；规范化）。"""
    return normalize(
        Path(workspace) / PRIVATE_AGENTS_DIR / _validate_agent_component(agent_id)
    )


def _container(workspace: Path) -> Path:
    return Path(workspace) / PRIVATE_AGENTS_DIR


def _check_container(workspace: Path) -> None:
    """容器路径必须是真实目录（或尚不存在）；符号链接 / 文件占用一律拒绝。

    防止模型预先在工作区里放一个 ``.meteor`` / ``.meteor/agents`` 符号链接，
    把"私有目录"指到工作区外（例如宪法层目录）。
    """
    workspace_path = Path(workspace)
    for component in (workspace_path / ".meteor", workspace_path / PRIVATE_AGENTS_DIR):
        if component.is_symlink():
            raise PrivateDirError(
                f"私有目录容器 {component} 是符号链接——写隔离目录必须是工作区内的真实目录。"
            )
        if component.exists() and not component.is_dir():
            raise PrivateDirError(f"私有目录容器 {component} 被文件占用，无法创建私有目录。")


def _secure_dir(path: Path) -> None:
    if sys.platform != "win32":
        os.chmod(path, _PRIVATE_MODE)


def _remove_path(path: Path) -> None:
    """删除私有目录（不跟随符号链接；文件/悬空链接直接 unlink）。"""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        path.unlink(missing_ok=True)
        return
    if path.is_dir():
        shutil.rmtree(path)


def prepare_private_dir(workspace: Path, agent_id: str) -> Path:
    """创建（或重建）该子智能体的私有目录，权限 ``0o700``。

    若同名目录已存在（上次异常中断的残留），先清掉内容再重建——不把上一轮的
    产物混进这一轮的回传清单。
    """
    _check_container(workspace)
    workspace_path = Path(workspace)
    meteor_dir = workspace_path / ".meteor"
    agents_dir = _container(workspace)
    path = private_dir_for(workspace_path, agent_id)
    try:
        if not meteor_dir.exists():
            meteor_dir.mkdir(mode=_PRIVATE_MODE)
        # 已存在的容器同样收紧到 0o700：权限不取决于目录是不是本次会话创建的。
        _secure_dir(meteor_dir)
        if not agents_dir.exists():
            agents_dir.mkdir(mode=_PRIVATE_MODE)
        _secure_dir(agents_dir)
        # "同名残留"只指名字逐字节相同的目录：容器里若有折叠后同名、实际名字不同的
        # 目录（``Writer`` vs ``writer``——文件系统眼里是同一个），那是另一个子智能体的
        # 私有目录，清掉它就是抹掉别人的产物。
        for sibling in agents_dir.iterdir():
            if sibling.name != path.name and fold_name(sibling.name) == fold_name(path.name):
                raise PrivateDirError(
                    f"私有目录容器里已有与 {agent_id!r} 仅大小写 / Unicode 规范化不同的目录 "
                    + f"{sibling.name!r}——文件系统会把它们当成同一个目录，拒绝创建。"
                )
        if path.exists() or path.is_symlink():
            _remove_path(path)
        path.mkdir(mode=_PRIVATE_MODE)
        _secure_dir(path)
    except OSError as exc:
        raise PrivateDirError(f"无法创建私有目录 {path}：{exc}") from exc
    return normalize(path)


def register_private_dir(root: Any, path: Path) -> None:
    """把私有目录登记到**根句柄**（会话关闭时统一清理）。"""
    private_dirs = getattr(root, "private_dirs", None)
    if private_dirs is None:
        return
    target = normalize(path)
    if target not in private_dirs:
        private_dirs.append(target)


def cleanup_private_dirs(root: Any, *, reason: str = "session_close") -> list[str]:
    """会话关闭时删除本会话的私有目录，并清理容器里遗留的孤儿目录。

    清理策略（M7-7）：
    * 本会话登记的目录优先删除（必须在 ``<工作区>/.meteor/agents/`` 内——防御纵深：
      即使句柄上的列表被篡改也不会删到工作区别处）；
    * 容器里的其余子目录视为**异常中断会话留下的孤儿**一并回收（``.meteor`` 是
      本工作区的私有约定目录；文档已注明不要在同一工作区并发跑多个会话）；
    * 容器被符号链接占用时不跟随、只报告错误；
    * 最后回收空的 ``.meteor/agents`` 与 ``.meteor`` 容器目录。
    返回清理错误列表，不抛异常。
    """
    errors: list[str] = []
    workspace = getattr(getattr(root, "spec", None), "boundary", None)
    workspace_path = getattr(workspace, "workspace", None)
    private_dirs = list(getattr(root, "private_dirs", ()) or ())
    if workspace_path is None:
        return errors
    workspace_norm = normalize(Path(workspace_path))
    raw_container = workspace_norm / PRIVATE_AGENTS_DIR
    if (workspace_norm / ".meteor").is_symlink() or raw_container.is_symlink():
        errors.append(f"私有目录容器 {raw_container} 是符号链接，拒绝清理")
        return errors
    container = normalize(raw_container)
    for path in private_dirs:
        candidate = normalize(Path(path))
        if candidate == container or not is_within(candidate, container):
            errors.append(f"拒绝清理不在私有目录容器内的路径：{candidate}")
            continue
        try:
            _remove_path(candidate)
        except OSError as exc:
            errors.append(f"清理私有目录 {candidate} 失败：{exc}")
    if container.is_dir() and not container.is_symlink():
        try:
            leftovers = list(container.iterdir())
        except OSError as exc:
            errors.append(f"读取私有目录容器 {container} 失败：{exc}")
            leftovers = []
        for entry in leftovers:
            try:
                _remove_path(entry)
            except OSError as exc:
                errors.append(f"清理孤儿私有目录 {entry} 失败：{exc}")
    for directory in (container, workspace_norm / ".meteor"):
        try:
            if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
    try:
        root.private_dirs.clear()
    except Exception:  # noqa: BLE001 - 清理失败不阻断收尾
        pass
    return errors


def scan_private_dir(workspace: Path, agent_id: str) -> tuple[str, ...]:
    """扫描私有目录里的实际文件，返回相对工作区的 POSIX 路径（排序、确定性）。

    **缓存 / 元数据目录不进清单**（与工程档 ``worktrees.EXCLUDED_DIRS`` 同口径）：
    子智能体自跑测试留下的 ``__pycache__`` / ``.pytest_cache`` 等是"跑测试的副产物"，
    不是"任务写出的产物"——父按清单合并时不该把它们带回主工作区。
    """
    try:
        path = private_dir_for(workspace, agent_id)
    except PrivateDirError:
        return ()
    if path.is_symlink() or not path.is_dir():
        return ()
    workspace_path = normalize(Path(workspace))
    found: list[str] = []
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs.sort()
        files.sort()
        root_path = Path(root)
        for name in files:
            entry = root_path / name
            # 私有目录里的符号链接文件也不进清单：它可能指向工作区外，
            # 清单只应描述子智能体真正写出的产物（父按清单合并时不会跟着链接跑）。
            # 非普通文件（FIFO / 套接字 / 设备）也不进清单：父按清单去读一个 FIFO 会
            # 一直阻塞到有写入者出现——清单只描述子智能体真正写出的**文件**。
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                relative = entry.relative_to(workspace_path).as_posix()
            except ValueError:  # pragma: no cover - path 由 workspace 拼出
                relative = entry.as_posix()
            found.append(relative)
        # 目录剪枝（一次赋值同时管两件事）：
        # * 符号链接目录不跟随、也不当作文件列出（防止清单把工作区外内容带进来）；
        # * 缓存 / 元数据目录整个跳过（``EXCLUDED_DIR_NAMES``）。
        dirs[:] = [
            name
            for name in dirs
            if name not in EXCLUDED_DIR_NAMES and not (root_path / name).is_symlink()
        ]
    return tuple(sorted(found))


def collect_private_changes(
    workspace: Path, agent_ids: tuple[str, ...]
) -> tuple[str, ...]:
    """按 agent 顺序汇总子树各私有目录的文件清单（去重）。"""
    changes: list[str] = []
    seen: set[str] = set()
    for agent_id in agent_ids:
        for relative in scan_private_dir(workspace, agent_id):
            if relative not in seen:
                seen.add(relative)
                changes.append(relative)
    return tuple(changes)
