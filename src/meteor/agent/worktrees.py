"""工程档写隔离的 git worktree（M7-8 / ADR-0004 / ADR-0024）。

工程档（``write_isolation == "git-worktree"``）让需要**独立改代码并自跑测试**的
子智能体在 ``<轨道工作区>/.meteor/worktrees/<agent_id>/`` 里工作：

* **创建**：``git worktree add -b meteor/<agent_id> <path> HEAD``。创建前检查：
  非 Git 仓库 / 零 commit（``HEAD`` 不存在）→ ``WorktreeUnavailable``（调用方降级为
  默认档并告知父智能体）；主工作区有未提交改动（``git status --porcelain`` 非空）→
  拒绝并给可读原因（D8，不自动 stash）；同名残留先回收（unlock → prune → branch -D）；
* **忽略与清理**：worktree 放在工作区内的 ``.meteor/`` 必须被忽略——已在 ``.gitignore``
  里就直接用；没有时退而写入本仓库的 ``.git/info/exclude``（不弄脏主工作区），
  避免 ``git status`` 把 worktree 当未跟踪；
* **合并**：父智能体显式执行，唯一路是 ``git add -N``（新文件默认不进 diff）→
  ``git diff --binary HEAD``（二进制不丢、整批原子）→ 主工作区 ``git apply``。
  失败 = 冲突，**不改主工作区、不静默覆盖**；成功后清理 worktree 与分支。
  子智能体**不提交**（在 worktree 里 commit 会写主仓库 ``.git``）；
* **回收**：``git worktree unlock`` → ``git worktree prune`` → ``git branch -D``
  三步顺序敏感（元数据还在时删分支会失败）；``remove`` 对脏 worktree 用 ``--force``；
  孤儿回收先于创建，会话关闭时也统一回收容器内的孤儿；
* **排除缓存**：子智能体自跑测试产生的 ``.pytest_cache`` / ``__pycache__`` 等
  **不进**改动清单、也不进合并补丁（清单与补丁都先按排除规则过滤未跟踪文件）。

本模块只依赖标准库与 ``permission.paths``（路径包含判定与 M3/M5 同口径）；
事件记录与工具包装分别在 ``agent/inheritance.py`` / ``agent/worktree_tool.py``。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import unicodedata
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.permission.paths import is_within, normalize

__all__ = [
    "WORKTREES_DIR",
    "WORKTREE_BRANCH_PREFIX",
    "WorktreeError",
    "WorktreeUnavailable",
    "WorktreeInfo",
    "MergeResult",
    "CleanupResult",
    "branch_for",
    "worktree_for",
    "create_worktree",
    "merge_worktree",
    "discard_worktree",
    "register_worktree",
    "cleanup_worktrees",
    "recover_orphan_worktrees",
    "collect_worktree_changes",
    "worktree_diff_stat",
    "worktree_head_info",
]

#: 工作区内的 worktree 容器（默认档私有目录的同级约定目录）。
WORKTREES_DIR = Path(".meteor") / "worktrees"

#: 工程档分支名前缀：``meteor/<agent_id>``（必须唯一，带 ``-b`` 创建）。
WORKTREE_BRANCH_PREFIX = "meteor/"

#: 不参与改动清单与合并的缓存 / 元数据目录。
EXCLUDED_DIRS: tuple[str, ...] = (
    ".git",
    ".meteor",
    ".pytest_cache",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
)

#: git 命令默认超时（秒）。避免仓库卡死时把会话拖住。
_GIT_TIMEOUT = 30.0
#: 检出 / 应用补丁这类与仓库体量相关的重操作：放宽超时（完整检出在大仓库上可能很慢）。
_GIT_HEAVY_TIMEOUT = 300.0
#: 一次 ``git diff`` 最多带多少个路径参数：避免大改动集撞上命令行长度上限
#: （macOS ``ARG_MAX`` 约 1 MiB）。补丁按块生成后拼接——``git apply`` 对拼接结果
#: 仍是整批原子应用，语义与一次生成完全一致。
_DIFF_PATH_CHUNK = 200


class WorktreeError(ValueError):
    """worktree 无法创建 / 合并 / 清理（非法 id、脏工作区、冲突等）。"""


class WorktreeUnavailable(WorktreeError):
    """工程档在当前工作区不可用（非 Git 仓库 / 零 commit）——调用方应降级并告知。"""


@dataclass(frozen=True)
class WorktreeInfo:
    """一个已创建的工程档 worktree。"""

    workspace: Path
    path: Path
    branch: str
    base_commit: str


@dataclass(frozen=True)
class MergeResult:
    """一次父智能体显式合并的结果。"""

    ok: bool
    #: 改成相对路径清单（人工可读，如 ``a.txt``）。
    files: tuple[str, ...]
    #: ``git diff --name-status`` 条目（如 ``M a.txt`` / ``A c.txt`` / ``D b.txt``）。
    entries: tuple[str, ...]
    branch: str
    path: Path
    reason: str = ""
    conflict: bool = False
    cleaned: bool = False


@dataclass(frozen=True)
class CleanupResult:
    """清理 / 孤儿回收的结果：已移除项与错误列表。"""

    removed: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


def _validate_agent_component(agent_id: str) -> str:
    if not agent_id or agent_id in (".", ".."):
        raise WorktreeError(f"非法的子智能体 id：{agent_id!r}")
    if any(char in agent_id for char in ("/", "\\", "\x00")):
        raise WorktreeError(
            f"非法的子智能体 id {agent_id!r}：不能包含路径分隔符"
            + "（worktree 必须是工作区内的单段目录名）。"
        )
    return agent_id


def worktree_for(workspace: Path, agent_id: str) -> Path:
    """返回工作区里该子智能体的 worktree 路径（不碰文件系统；规范化）。"""
    return normalize(
        Path(workspace) / WORKTREES_DIR / _validate_agent_component(agent_id)
    )


def branch_for(agent_id: str) -> str:
    """工程档分支名：``meteor/<agent_id>``（``-b`` 创建，保证唯一且可控）。"""
    return f"{WORKTREE_BRANCH_PREFIX}{_validate_agent_component(agent_id)}"


# --------------------------------------------------------------------------- #
# git 调用小工具
# --------------------------------------------------------------------------- #


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("LC_ALL", "C")
    return env


def _git(
    cwd: Path,
    *args: str,
    input_bytes: bytes | None = None,
    timeout: float = _GIT_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    """跑一条 git 命令（不抛异常，返回原始输出与返回码）。

    每条命令都带 ``-c core.quotePath=false``：默认配置下 git 会把非 ASCII / 含特殊字符的
    路径 C 转义（``"\350\257\264.md"``），把它当路径再去生成补丁就什么都匹配不到——
    合并"报成功"却没落地。关掉它之后路径按原始字节输出（再配 ``-z`` 分隔就不怕制表符）。
    用户的 ``status.showUntrackedFiles`` 之类的配置也不能替 harness 做决定（见 ``_dirty_entries``）。

    找不到 ``git`` 可执行文件按**降级**处理（:class:`WorktreeUnavailable`）——工程档的前提
    不成立，调用方应退回默认档私有目录并告知，而不是报一个无法解决的错误。
    """
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.quotePath=false", *args],
            input=input_bytes,
            capture_output=True,
            env=_git_env(),
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise WorktreeUnavailable(
            "找不到 git 可执行文件——工程档（git worktree）不可用，自动降级为默认档私有目录。"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(
            f"git {' '.join(args)} 超过 {timeout:g} 秒未结束（工作目录：{cwd}）。"
        ) from exc
    except OSError as exc:
        raise WorktreeError(f"无法执行 git {' '.join(args)}：{exc}") from exc


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _tail(data: bytes) -> str:
    lines = [line.strip() for line in _text(data).splitlines() if line.strip()]
    return " / ".join(lines[-2:]) if lines else "（无输出）"


def _tail_lines(lines: list[str]) -> str:
    """把几行状态压成一行摘要（报告里只放最关键的那几行）。"""
    return " / ".join(lines[-2:]) if lines else "（无输出）"


def _dirty_entries(ws: Path) -> list[str] | None:
    """主工作区的未提交 / 未跟踪条目（**排除 harness 自己的 ``.meteor/``**）。

    返回 ``None`` 表示 ``git status`` 本身失败。 porcelain 每行形如 ``XY path`` 或
    ``XY orig -> new``（重命名）；只看最后一个路径。
    """
    # ``--untracked-files=all``：用户的 ``status.showUntrackedFiles=no`` 不能让未跟踪文件
    # 从脏检查里消失——子 worktree 看不到它们，D8 的拒绝必须基于真实状态。
    status = _git(ws, "status", "--porcelain", "--untracked-files=all")
    if status.returncode != 0:
        return None
    dirty: list[str] = []
    for line in _text(status.stdout).splitlines():
        if not line.strip():
            continue
        # porcelain v1：前两列是状态码、第三列是空格，之后是路径（重命名写作
        # ``orig -> new``，只看新路径）；未跟踪目录带结尾斜杠（``?? .meteor/``）。
        relative = line[3:].strip() if len(line) > 3 else ""
        if " -> " in relative:
            relative = relative.rsplit(" -> ", 1)[1].strip()
        if relative.rstrip("/") == ".meteor" or relative.startswith(".meteor/"):
            continue
        dirty.append(line.rstrip())
    return dirty


def _is_git_repo(workspace: Path) -> bool:
    try:
        result = _git(workspace, "rev-parse", "--is-inside-work-tree")
    except WorktreeUnavailable:
        raise  # 找不到 git：如实按"工程档不可用"降级，而不是谎称"不是 Git 仓库"
    except WorktreeError:
        return False
    return result.returncode == 0 and result.stdout.strip() == b"true"


def _is_excluded(relative: str) -> bool:
    """路径是否落在排除目录（缓存 / .git / .meteor）里。"""
    parts = Path(relative).parts
    return any(part in EXCLUDED_DIRS for part in parts)


def _check_container(workspace: Path) -> None:
    """容器路径必须是真实目录（或尚不存在）；符号链接 / 文件占用一律拒绝。

    与 M7-7 私有目录同款防御：防止模型预先在工作区里放 ``.meteor`` /
    ``.meteor/worktrees`` 符号链接，把 worktree 或清理操作指到工作区外。
    """
    workspace_path = Path(workspace)
    for component in (workspace_path / ".meteor", workspace_path / WORKTREES_DIR):
        if component.is_symlink():
            raise WorktreeError(
                f"worktree 容器 {component} 是符号链接——worktree 必须是工作区内的真实目录。"
            )
        if component.exists() and not component.is_dir():
            raise WorktreeError(f"worktree 容器 {component} 被文件占用，无法创建 worktree。")


def _ensure_container_dirs(workspace: Path, path: Path) -> None:
    _check_container(workspace)
    meteor_dir = Path(workspace) / ".meteor"
    worktrees_dir = Path(workspace) / WORKTREES_DIR
    try:
        for directory in (meteor_dir, worktrees_dir):
            # 已存在的容器也要收紧到 0o700：用户先手建了一个 0o755 的 .meteor 时，
            # "仅本人可读写"不能取决于它是不是 harness 创建的。
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.stat().st_mode & 0o077:
                directory.chmod(0o700)
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorktreeError(f"无法创建 worktree 容器目录 {path.parent}：{exc}") from exc


def _is_ignored(workspace: Path) -> bool:
    result = _git(workspace, "check-ignore", "-q", "--", ".meteor/worktrees")
    return result.returncode == 0


def _ensure_ignored(workspace: Path) -> None:
    """确保 ``.meteor/`` 被 git 忽略：优先 .gitignore，其次本地 exclude。

    worktree 放在工作区内的 ``.meteor/worktrees/``；不忽略的话 ``git status``
    会把它当未跟踪（W3），主工作区变脏后下一次 D8 检查会拒绝创建。
    用户仓库把 ``.meteor/`` 写进 ``.gitignore`` 时直接用；没写时退而写入
    ``.git/info/exclude``（仓库本地、不弄脏工作区）。
    """
    if _is_ignored(workspace):
        return
    result = _git(workspace, "rev-parse", "--git-path", "info/exclude")
    if result.returncode != 0:
        raise WorktreeError(
            "工作区没有忽略 `.meteor/`，且无法定位 `.git/info/exclude` 来补充忽略规则："
            + f"{_tail(result.stderr)}。请把 `.meteor/` 加入 .gitignore。"
        )
    raw = _text(result.stdout).strip()
    exclude = Path(raw)
    if not exclude.is_absolute():
        exclude = normalize(Path(workspace) / exclude)
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if ".meteor/" not in existing.splitlines() and ".meteor" not in existing.splitlines():
            addition = "" if not existing or existing.endswith("\n") else "\n"
            exclude.write_text(existing + addition + ".meteor/\n", encoding="utf-8")
    except OSError as exc:
        raise WorktreeError(
            f"工作区没有忽略 `.meteor/`，且无法写入 {exclude}：{exc}。请把 `.meteor/` 加入 .gitignore。"
        ) from exc
    if not _is_ignored(workspace):
        raise WorktreeError(
            "`.meteor/` 仍未被 git 忽略——请把 `.meteor/` 加入 .gitignore 并提交，"
            + "否则 worktree 目录会让主工作区变脏。"
        )


def _branch_exists(workspace: Path, branch: str) -> bool:
    return _git(workspace, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _worktree_registered(workspace: Path, path: Path) -> bool:
    result = _git(workspace, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        return False
    target = normalize(path)
    for line in _text(result.stdout).splitlines():
        if line.startswith("worktree "):
            candidate = Path(line[len("worktree "):].strip())
            if normalize(candidate) == target:
                return True
    return False


def _safe_remove_path(path: Path) -> None:
    """删除容器内路径（不跟随符号链接；符号链接只摘掉链接本身）。"""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        path.unlink(missing_ok=True)
        return
    if path.is_dir():
        shutil.rmtree(path)


def fold_name(name: str) -> str:
    """文件系统眼的"同名"：NFC 规范化 + 大小写折叠。

    APFS / NTFS 不区分大小写，macOS 还会把 NFD / NFC 视为同一个名字——``Writer`` 与
    ``writer``、``café`` 的两种码位是**两个不同的智能体 id**，却是**同一个目录**。
    按这个键判重，才不会让后来的子智能体清掉前一个的产物。
    """
    return unicodedata.normalize("NFC", name).casefold()


def _clean_same_name(workspace: Path, agent_id: str, path: Path) -> None:
    """回收同名残留：unlock → remove/prune → branch -D（回收必须先于创建，W7）。

    **只回收名字逐字节相同的残留**：容器里如果有一个"折叠后同名、实际名字不同"的
    目录（``Writer`` vs ``writer``），那是另一个子智能体的 worktree，不是残留——拒绝，
    不能当成残留清掉。
    """
    branch = branch_for(agent_id)
    if path.parent.is_dir():
        for sibling in path.parent.iterdir():
            if sibling.name != path.name and fold_name(sibling.name) == fold_name(path.name):
                raise WorktreeError(
                    f"容器里已有与 {agent_id!r} 仅大小写 / Unicode 规范化不同的 worktree "
                    + f"{sibling.name!r}——文件系统会把它们当成同一个目录，拒绝创建。"
                )
    if not (
        path.exists()
        or path.is_symlink()
        or _worktree_registered(workspace, path)
        or _branch_exists(workspace, branch)
    ):
        return
    if path.exists() or path.is_symlink() or _worktree_registered(workspace, path):
        _git(workspace, "worktree", "unlock", str(path))
        if path.exists() and not path.is_symlink():
            _git(workspace, "worktree", "remove", "--force", str(path))
    _git(workspace, "worktree", "prune")
    if _branch_exists(workspace, branch):
        result = _git(workspace, "branch", "-D", branch)
        if result.returncode != 0:
            raise WorktreeError(
                f"无法回收同名残留分支 {branch}：{_tail(result.stderr)}"
            )
    if path.exists() or path.is_symlink():
        try:
            _safe_remove_path(path)
        except OSError as exc:
            raise WorktreeError(f"无法回收同名残留 worktree 目录 {path}：{exc}") from exc


# --------------------------------------------------------------------------- #
# 创建
# --------------------------------------------------------------------------- #


def create_worktree(workspace: Path, agent_id: str) -> WorktreeInfo:
    """基于当前 ``HEAD`` 创建该子智能体的 worktree（工程档）。

    Raises:
        WorktreeUnavailable: 工作区不是 Git 仓库或零 commit——调用方应降级并告知。
        WorktreeError: 主工作区有未提交改动（D8，不自动 stash）、非法 id、容器异常等。
    """
    ws = normalize(Path(workspace))
    if not _is_git_repo(ws):
        raise WorktreeUnavailable(
            "当前工作区不是 Git 仓库——工程档（git worktree）不可用，自动降级为默认档私有目录。"
        )
    # 工作区必须是仓库根目录：worktree 检出的是**整个仓库**。工作区只是仓库的子目录时，
    # 子智能体会通过检出内容读到工作区之外的文件——那是内容层面的边界放宽，必须降级。
    toplevel = _git(ws, "rev-parse", "--show-toplevel")
    if toplevel.returncode != 0 or normalize(_text(toplevel.stdout).strip()) != ws:
        raise WorktreeUnavailable(
            "工作区不是 Git 仓库的根目录——工程档的 worktree 会检出整个仓库"
            + "（包含工作区之外的文件），超出父边界；自动降级为默认档私有目录。"
        )
    head = _git(ws, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        raise WorktreeUnavailable(
            "当前仓库还没有任何提交（零 commit）——无法基于 HEAD 创建 worktree，"
            + "自动降级为默认档私有目录。"
        )
    _check_container(ws)
    raw_path = ws / WORKTREES_DIR / _validate_agent_component(agent_id)
    if raw_path.is_symlink():
        raise WorktreeError(
            f"目标 worktree 路径 {raw_path} 是符号链接——拒绝在其上创建 worktree。"
        )
    path = normalize(raw_path)
    branch = branch_for(agent_id)
    # 分支名必须是合法的 git ref（子智能体名可能含 ``:`` / 空格 / ``~`` 等字符）：
    # 提前用 git 自己的规则校验，给出可读原因，而不是把 git 的原始报错丢给父智能体。
    ref_ok = _git(ws, "check-ref-format", "--branch", branch)
    if ref_ok.returncode != 0:
        raise WorktreeError(
            f"子智能体 id {agent_id!r} 不能作为 git 分支名（工程档分支 {branch!r}）："
            + "请换一个只含字母、数字、连字符、下划线或点的名字。"
        )

    # D8：主工作区脏（未提交改动 / 普通未跟踪文件）→ 子 worktree 只看得到 HEAD，
    # 看不到父的改动；拒绝创建并告知，不自动 stash。先查再写 .git/info/exclude，
    # 拒绝路径不留下任何副作用。``.meteor/`` 是 harness 自己的目录（默认档私有目录 /
    # worktree 容器），不算用户的未提交改动——否则同一会话先派默认档再派工程档时，
    # 仓库没把 ``.meteor/`` 放进忽略规则就会被误拒。
    dirty = _dirty_entries(ws)
    if dirty is None:
        raise WorktreeError("无法检查主工作区状态（git status 失败）")
    if dirty:
        raise WorktreeError(
            "主工作区有未提交改动（D8）：子智能体的 worktree 只能看到 HEAD，"
            + "看不到这些改动（不自动 stash）。请先提交或暂存后再委派工程档。"
            + f"当前状态：{_tail_lines(dirty)}"
        )

    _ensure_ignored(ws)
    _clean_same_name(ws, agent_id, path)
    _ensure_container_dirs(ws, path)
    added = _git(
        ws, "worktree", "add", "-b", branch, str(path), "HEAD",
        timeout=_GIT_HEAVY_TIMEOUT,
    )
    if added.returncode != 0:
        # add 失败时不留半截目录 / 新分支。
        _git(ws, "worktree", "prune")
        if _branch_exists(ws, branch):
            _git(ws, "branch", "-D", branch)
        if path.exists():
            try:
                _safe_remove_path(path)
            except OSError:
                pass
        raise WorktreeError(f"git worktree add 失败：{_tail(added.stderr)}")
    if not path.is_dir():
        raise WorktreeError(f"git worktree add 返回成功但目录不存在：{path}")
    return WorktreeInfo(
        workspace=ws,
        path=normalize(path),
        branch=branch,
        base_commit=_text(head.stdout).strip(),
    )


def register_worktree(root: Any, path: Path) -> None:
    """把 worktree 路径登记到**根句柄**（会话关闭时统一回收）。"""
    worktrees = getattr(root, "worktrees", None)
    if worktrees is None:
        return
    target = normalize(path)
    if target not in worktrees:
        worktrees.append(target)


# --------------------------------------------------------------------------- #
# 改动清单 / 合并
# --------------------------------------------------------------------------- #


def assert_worktree_gitdir(worktree: Path) -> None:
    """worktree 的 ``.git`` 文件必须仍指向主仓库为它登记的 ``.git/worktrees/<id>``。

    worktree 里那个 ``.git`` 是一个**文件**（``gitdir: <主仓库>/.git/worktrees/<id>``）。
    子智能体把它改写成主仓库的 ``.git``，harness 之后在 worktree 里跑的 ``git add -N``
    就会把意图添加写进**主仓库的索引**——主工作区从此显示为脏、后续工程档委派全部
    被拒，而罪魁祸首是一次沙箱本应禁止的写。判定器已拒绝写 ``.git``；这里是第二道闸。
    """
    if len(worktree.parts) < 4:
        raise WorktreeError(f"worktree 路径 {worktree} 不在容器里，无法核对 .git 指向。")
    main_git = normalize(worktree.parent.parent.parent / ".git")
    expected = normalize(main_git / "worktrees" / worktree.name)
    pointer = worktree / ".git"
    try:
        text = pointer.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise WorktreeError(f"读不到 worktree 的 .git 文件（{pointer}）：{exc}") from exc
    if not text.startswith("gitdir:"):
        raise WorktreeError(
            f"worktree 的 .git 不是指针文件（{text!r}），拒绝在它上面执行 git 操作。"
        )
    target = text[len("gitdir:"):].strip()
    try:
        actual = normalize(worktree / target) if not Path(target).is_absolute() else normalize(Path(target))
    except OSError as exc:
        raise WorktreeError(f"worktree 的 .git 指向无法解析（{target!r}）：{exc}") from exc
    if actual != expected:
        raise WorktreeError(
            f"worktree 的 .git 指向被改写：{target!r}（预期 {str(expected)!r}）——"
            + "拒绝在主仓库上执行 git 操作。请用 merge_worktree(action=\"discard\") "
            + "放弃这个 worktree 后重新委派。"
        )


def _intent_to_add_new_files(worktree: Path) -> None:
    """``git add -N`` 全部未跟踪且未排除的新文件（W9 / W16：新文件默认不进 diff）。"""
    assert_worktree_gitdir(worktree)
    result = _git(worktree, "ls-files", "--others", "--exclude-standard", "-z")
    if result.returncode != 0:
        raise WorktreeError(f"git ls-files 失败：{_tail(result.stderr)}")
    files: list[str] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        relative = raw.decode("utf-8", errors="surrogateescape")
        if _is_excluded(relative):
            continue
        files.append(relative)
    if not files:
        return
    # 路径经 stdin 传给 git（NUL 分隔），不受命令行长度上限约束。
    payload = b"".join(name.encode("utf-8", errors="surrogateescape") + b"\0" for name in files)
    added = _git(
        worktree, "add", "-N", "--pathspec-from-file=-", "--pathspec-file-nul",
        input_bytes=payload,
    )
    if added.returncode != 0:
        raise WorktreeError(f"git add -N 失败：{_tail(added.stderr)}")


def ignored_new_files(worktree: Path) -> tuple[str, ...]:
    """子智能体新建、但被 ``.gitignore`` 规则忽略的文件（不进清单、不会被合并）。

    如实报告它们：合并成功后 worktree 会被清理，这些文件随之消失——父智能体
    （和用户）必须知道有产物被落下了，而不是以为"清单就是全部"。
    """
    result = _git(worktree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if result.returncode != 0:
        return ()
    found: list[str] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        relative = raw.decode("utf-8", errors="surrogateescape")
        if _is_excluded(relative):
            continue
        found.append(relative)
    return tuple(sorted(found))


def _diff_entries(worktree: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回 ``(entries, files)``：``['M a.txt', ...]`` 与路径列表（排除缓存）。

    用 ``-z``（NUL 分隔的 ``状态\0路径\0`` 序列）读结果：路径按原始字节给，不受
    ``core.quotePath`` 转义、也不怕路径里的制表符 / 换行——按行再按制表符切会把
    ``设计说明.md`` 这类名字读成转义串，补丁就匹配不到任何文件。
    """
    result = _git(worktree, "diff", "--no-renames", "--name-status", "-z", "HEAD", "--")
    if result.returncode != 0:
        return (), ()
    entries: list[str] = []
    files: list[str] = []
    seen: set[str] = set()
    tokens = [
        raw.decode("utf-8", errors="surrogateescape") for raw in result.stdout.split(b"\0")
    ]
    pairs = [(tokens[index], tokens[index + 1]) for index in range(0, len(tokens) - 1, 2)]
    for status_raw, relative in pairs:
        status = status_raw.strip()
        if not relative or _is_excluded(relative):
            continue
        entry = f"{status} {relative}"
        if entry in seen:
            continue
        seen.add(entry)
        entries.append(entry)
        if relative not in files:
            files.append(relative)
    return tuple(entries), tuple(files)


def collect_worktree_changes(worktree: Path) -> tuple[str, ...]:
    """工程档改动清单条目（``M a.txt`` / ``A c.txt`` / ``D b.txt``），排除缓存。

    先 ``git add -N`` 让新文件进 diff；读不到（路径不存在 / 非 worktree）返回空元组。
    """
    wt = normalize(Path(worktree))
    if not wt.is_dir():
        return ()
    try:
        _intent_to_add_new_files(wt)
    except WorktreeError:
        return ()
    entries, _files = _diff_entries(wt)
    return entries


def worktree_diff_stat(worktree: Path) -> str:
    """``git diff --stat HEAD`` 的最后一行摘要（没有改动时为空串）。"""
    result = _git(worktree, "diff", "--no-renames", "--stat", "HEAD", "--")
    if result.returncode != 0:
        return ""
    lines = [line.strip() for line in _text(result.stdout).splitlines() if line.strip()]
    return lines[-1] if lines else ""


def worktree_head_info(worktree: Path) -> tuple[str, str]:
    """返回 worktree 当前 ``(分支名, 短 HEAD)``（失败时为空串）。"""
    branch = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git(worktree, "rev-parse", "--short", "HEAD")
    return (
        _text(branch.stdout).strip() if branch.returncode == 0 else "",
        _text(head.stdout).strip() if head.returncode == 0 else "",
    )


def _worktree_head(worktree: Path) -> str:
    result = _git(worktree, "rev-parse", "HEAD")
    return _text(result.stdout).strip() if result.returncode == 0 else ""


def _binary_patch(worktree: Path, files: tuple[str, ...]) -> bytes:
    """对清单里的文件生成 ``git diff --binary`` 补丁（按块生成后拼接）。

    ``git diff`` 不支持 ``--pathspec-from-file``，而几千个路径参数会撞上命令行长度
    上限；把清单分成几块分别 diff 再拼接——每块覆盖互不重叠的文件，拼接后的补丁
    对 ``git apply`` 仍是一次原子应用（一条失败整批不落地）。
    """
    chunks: list[bytes] = []
    for start in range(0, len(files), _DIFF_PATH_CHUNK):
        chunk_files = files[start : start + _DIFF_PATH_CHUNK]
        result = _git(
            worktree, "diff", "--binary", "--no-renames", "HEAD", "--", *chunk_files,
            timeout=_GIT_HEAVY_TIMEOUT,
        )
        if result.returncode != 0:
            raise WorktreeError(f"生成补丁失败：{_tail(result.stderr)}")
        chunks.append(result.stdout)
    return b"".join(chunks)


def merge_worktree(workspace: Path, agent_id: str) -> MergeResult:
    """父智能体显式合并：``git add -N`` → ``git diff --binary HEAD`` → 主工作区 ``git apply``。

    * 失败（冲突 / apply 拒绝 / 子智能体提交了）时**不改主工作区、不静默覆盖**，
      保留 worktree 供检查；
    * 成功后清理 worktree 与分支（``remove --force`` → ``prune`` → ``branch -D``）。
    """
    ws = normalize(Path(workspace))
    path = worktree_for(ws, agent_id)
    branch = branch_for(agent_id)
    if path.is_symlink() or not path.is_dir():
        return MergeResult(
            ok=False,
            files=(),
            entries=(),
            branch=branch,
            path=path,
            reason=f"找不到子智能体的 worktree：{path}（可能已经合并、放弃或清理）。",
        )
    if not _is_git_repo(ws):
        return MergeResult(
            ok=False,
            files=(),
            entries=(),
            branch=branch,
            path=path,
            reason="主工作区不是 Git 仓库，无法应用 worktree 补丁。",
        )
    # 先核对 worktree 的 .git 指向：被改写时后面所有 git 命令都会落到主仓库上，
    # 而且分支检查会给出"分支被手工改过"这种误导性的原因。
    try:
        assert_worktree_gitdir(path)
    except WorktreeError as exc:
        return MergeResult(ok=False, files=(), entries=(), branch=branch, path=path, reason=str(exc))
    actual_branch, _short_head = worktree_head_info(path)
    if actual_branch and actual_branch != branch:
        return MergeResult(
            ok=False,
            files=(),
            entries=(),
            branch=branch,
            path=path,
            reason=(
                f"worktree 当前分支是 {actual_branch!r}，不是预期的 {branch!r}——"
                "可能被手工改过；拒绝合并。"
            ),
        )
    # 子智能体不得提交：若 worktree HEAD 不是主工作区 HEAD 的祖先（且不相等），
    # 说明子智能体在 worktree 里 commit 了（W8）——那会写主仓库 .git，也绕过了 diff 合并。
    wt_head = _worktree_head(path)
    main_head_result = _git(ws, "rev-parse", "HEAD")
    if wt_head and main_head_result.returncode == 0:
        main_head = _text(main_head_result.stdout).strip()
        if wt_head != main_head:
            ancestor = _git(ws, "merge-base", "--is-ancestor", wt_head, main_head)
            if ancestor.returncode != 0:
                return MergeResult(
                    ok=False,
                    files=(),
                    entries=(),
                    branch=branch,
                    path=path,
                    reason=(
                        "子智能体在 worktree 里提交了（HEAD 不是主工作区 HEAD 的祖先）："
                        "工程档要求子智能体只改文件、不提交；合并只能走 add -N + diff + apply。"
                    ),
                )

    try:
        _intent_to_add_new_files(path)
        entries, files = _diff_entries(path)
        ignored = ignored_new_files(path)
        if not files:
            cleanup = _cleanup_one(ws, path, branch)
            return MergeResult(
                ok=True,
                files=(),
                entries=(),
                branch=branch,
                path=path,
                reason="子智能体没有改动" if not cleanup.errors else "; ".join(cleanup.errors),
                cleaned=not cleanup.errors,
            )
        # 只对清单里的文件生成补丁：缓存目录（.pytest_cache / __pycache__ 等）即使
        # 被跟踪改动也不该被合并带进主工作区。
        try:
            patch_bytes = _binary_patch(path, files)
        except WorktreeError as exc:
            return MergeResult(
                ok=False,
                files=(),
                entries=(),
                branch=branch,
                path=path,
                reason=str(exc),
            )
        if not patch_bytes.strip():
            cleanup = _cleanup_one(ws, path, branch)
            return MergeResult(
                ok=True,
                files=(),
                entries=(),
                branch=branch,
                path=path,
                reason="子智能体没有改动" if not cleanup.errors else "; ".join(cleanup.errors),
                cleaned=not cleanup.errors,
            )
        with tempfile.TemporaryDirectory(prefix="meteor-merge-") as temp_dir:
            patch_file = Path(temp_dir) / "child.patch"
            patch_file.write_bytes(patch_bytes)
            applied = _git(ws, "apply", "--binary", str(patch_file), timeout=_GIT_HEAVY_TIMEOUT)
        if applied.returncode != 0:
            return MergeResult(
                ok=False,
                files=files,
                entries=entries,
                branch=branch,
                path=path,
                reason=(
                    "合并冲突：git apply 失败，主工作区未改动、worktree 保留——"
                    + _tail(applied.stderr)
                ),
                conflict=True,
            )
        cleanup = _cleanup_one(ws, path, branch)
        notes: list[str] = []
        if cleanup.errors:
            notes.append("清理有警告：" + "; ".join(cleanup.errors))
        if ignored:
            notes.append(
                "以下新文件被 .gitignore 规则忽略，未合并、已随 worktree 清理："
                + "、".join(ignored)
            )
        return MergeResult(
            ok=True,
            files=files,
            entries=entries,
            branch=branch,
            path=path,
            reason="；".join(notes),
            cleaned=not cleanup.errors,
        )
    except WorktreeError as exc:
        return MergeResult(
            ok=False,
            files=(),
            entries=(),
            branch=branch,
            path=path,
            reason=str(exc),
        )


# --------------------------------------------------------------------------- #
# 清理与孤儿回收
# --------------------------------------------------------------------------- #


def _cleanup_one(ws: Path, path: Path, branch: str) -> CleanupResult:
    """回收单个 worktree：unlock → remove --force / prune → branch -D。

    不跟随符号链接：叶子若是链接只摘掉链接本身，不碰链接指向的内容。
    """
    removed: list[str] = []
    errors: list[str] = []
    raw = Path(path)
    is_link = raw.is_symlink()
    p = raw if is_link else normalize(raw)
    if is_link:
        try:
            raw.unlink(missing_ok=True)
            removed.append(str(raw))
        except OSError as exc:
            errors.append(f"清理符号链接 {raw} 失败：{exc}")
    else:
        # 解锁（未锁定时 git 会报错，忽略即可——顺序要求是先 unlock 再 prune）。
        _git(ws, "worktree", "unlock", str(p))
        if p.exists():
            removed_ok = _git(ws, "worktree", "remove", "--force", str(p))
            if removed_ok.returncode == 0:
                removed.append(str(p))
    pruned = _git(ws, "worktree", "prune")
    if pruned.returncode != 0:
        errors.append(f"git worktree prune 失败：{_tail(pruned.stderr)}")
    if branch and _branch_exists(ws, branch):
        deleted = _git(ws, "branch", "-D", branch)
        if deleted.returncode == 0:
            removed.append(f"branch:{branch}")
        else:
            errors.append(f"删除分支 {branch} 失败：{_tail(deleted.stderr)}")
    if not is_link and p.exists():
        try:
            _safe_remove_path(p)
            removed.append(str(p))
        except OSError as exc:
            errors.append(f"清理残留目录 {p} 失败：{exc}")
    return CleanupResult(removed=tuple(removed), errors=tuple(errors))


def discard_worktree(workspace: Path, agent_id: str) -> CleanupResult:
    """父智能体放弃该子智能体的 worktree（不合并，直接 unlock → prune → branch -D）。"""
    ws = normalize(Path(workspace))
    path = worktree_for(ws, agent_id)
    branch = branch_for(agent_id)
    _check_container(ws)
    return _cleanup_one(ws, path, branch)


def _worktree_list_targets(ws: Path, container: Path) -> list[tuple[Path, str]]:
    """从 ``git worktree list --porcelain`` 找出容器内的 worktree 及分支。"""
    result = _git(ws, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        return []
    targets: list[tuple[Path, str]] = []
    current_path: Path | None = None
    current_branch = ""
    for line in _text(result.stdout).splitlines():
        if line.startswith("worktree "):
            if current_path is not None and is_within(current_path, container):
                targets.append((current_path, current_branch))
            current_path = normalize(Path(line[len("worktree "):].strip()))
            current_branch = ""
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            if ref.startswith("refs/heads/"):
                current_branch = ref[len("refs/heads/"):]
    if current_path is not None and is_within(current_path, container):
        targets.append((current_path, current_branch))
    return targets


def cleanup_worktrees(
    root: Any | None = None,
    *,
    workspace: Path | None = None,
    reason: str = "session_close",
) -> list[str]:
    """会话关闭 / 孤儿回收：清理登记的 worktree、容器内全部残留与分支。

    调用方传 ``root``（取根工作区）或直接给 ``workspace``。返回错误列表，不抛异常。
    容器被符号链接占用时不跟随、只报告错误；只清理容器内路径（防御纵深）。
    """
    errors: list[str] = []
    if workspace is None:
        boundary = getattr(getattr(root, "spec", None), "boundary", None)
        workspace_path = getattr(boundary, "workspace", None)
        if workspace_path is None:
            return errors
        ws = normalize(Path(workspace_path))
    else:
        ws = normalize(Path(workspace))
    raw_container = ws / WORKTREES_DIR
    if (ws / ".meteor").is_symlink() or raw_container.is_symlink():
        errors.append(f"worktree 容器 {raw_container} 是符号链接，拒绝清理")
        return errors
    container = normalize(raw_container)
    registered = list(getattr(root, "worktrees", ()) or ()) if root is not None else []
    is_git = _is_git_repo(ws)

    targets: dict[Path, str] = {}
    for raw in registered:
        candidate = normalize(Path(raw))
        # 登记的嵌套 worktree 可能在父 worktree 内，仍应在根工作区内；
        # 目录名若像 agent id 则推导默认分支。
        if candidate == ws or not is_within(candidate, ws):
            errors.append(f"拒绝清理不在工作区内的 worktree 路径：{candidate}")
            continue
        branch = branch_for(candidate.name) if candidate.name and not candidate.name.startswith(".") else ""
        targets.setdefault(candidate, branch)
    if is_git:
        for path, branch in _worktree_list_targets(ws, container):
            targets.setdefault(path, branch or (branch_for(path.name) if path.name else ""))
    if container.is_dir() and not container.is_symlink():
        try:
            entries = sorted(container.iterdir())
        except OSError as exc:
            errors.append(f"读取 worktree 容器 {container} 失败：{exc}")
            entries = []
        for entry in entries:
            candidate = normalize(entry) if not entry.is_symlink() else entry.absolute()
            # 符号链接条目只摘链接本身，不跟随；仍然交给 _cleanup_one 处理。
            if entry.is_symlink():
                targets.setdefault(entry, "")
                continue
            if is_within(candidate, container):
                branch = targets.get(candidate)
                if branch is None and entry.name and entry.name not in (".", ".."):
                    try:
                        branch = branch_for(entry.name)
                    except WorktreeError:
                        branch = ""
                targets.setdefault(candidate, branch or "")

    for path, branch in targets.items():
        # 位置安全校验：容器内的孤儿或根工作区内的登记项；拒绝容器外与容器本身。
        # 符号链接只按它自己的父目录判定（不跟随叶子链接到工作区外再误判/误删）。
        inside = (
            is_within(path.parent, ws) if path.is_symlink() else is_within(path, ws)
        )
        if path == container or not inside:
            errors.append(f"拒绝清理不在工作区内的 worktree：{path}")
            continue
        if not is_git:
            if path.exists() or path.is_symlink():
                try:
                    _safe_remove_path(path)
                except OSError as exc:
                    errors.append(f"清理 worktree 残留 {path} 失败：{exc}")
            continue
        report = _cleanup_one(ws, path, branch)
        errors.extend(report.errors)

    if is_git:
        pruned = _git(ws, "worktree", "prune")
        if pruned.returncode != 0:
            errors.append(f"git worktree prune 失败：{_tail(pruned.stderr)}")

    if container.is_dir() and not container.is_symlink():
        try:
            leftovers = sorted(container.iterdir())
        except OSError:
            leftovers = []
        for entry in leftovers:
            try:
                _safe_remove_path(entry)
            except OSError as exc:
                errors.append(f"清理 worktree 容器残留 {entry} 失败：{exc}")
    for directory in (container, ws / ".meteor"):
        try:
            if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
    if root is not None:
        try:
            root.worktrees.clear()
        except Exception:  # noqa: BLE001 - 清理失败不阻断收尾
            pass
    return errors


def recover_orphan_worktrees(workspace: Path) -> CleanupResult:
    """专门回收孤儿 worktree（父崩溃 / 会话中断留下）：unlock → prune → branch -D。"""
    ws = normalize(Path(workspace))
    raw_container = ws / WORKTREES_DIR
    if (ws / ".meteor").is_symlink() or raw_container.is_symlink():
        return CleanupResult(
            removed=(),
            errors=(f"worktree 容器 {raw_container} 是符号链接，拒绝清理",),
        )
    container = normalize(raw_container)
    if not container.is_dir() and not _is_git_repo(ws):
        return CleanupResult()
    removed: list[str] = []
    errors: list[str] = []
    if _is_git_repo(ws):
        targets = _worktree_list_targets(ws, container)
        if container.is_dir():
            for entry in sorted(container.iterdir()):
                candidate = normalize(entry) if not entry.is_symlink() else entry
                if not any(normalize(p) == candidate for p, _ in targets):
                    branch = ""
                    if not entry.is_symlink() and entry.name and not entry.name.startswith("."):
                        try:
                            branch = branch_for(entry.name)
                        except WorktreeError:
                            branch = ""
                    targets.append((candidate, branch))
        for path, branch in targets:
            if not is_within(path, container):
                continue
            if branch and not branch.startswith(WORKTREE_BRANCH_PREFIX):
                branch = ""
            report = _cleanup_one(ws, path, branch)
            removed.extend(report.removed)
            errors.extend(report.errors)
        _git(ws, "worktree", "prune")
    if container.is_dir() and not container.is_symlink():
        for entry in sorted(container.iterdir()):
            try:
                _safe_remove_path(entry)
            except OSError as exc:
                errors.append(f"清理 worktree 残留 {entry} 失败：{exc}")
    for directory in (container, ws / ".meteor"):
        try:
            if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
    return CleanupResult(removed=tuple(removed), errors=tuple(errors))
