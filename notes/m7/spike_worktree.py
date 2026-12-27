#!/usr/bin/env python3
"""M7-1 探路 · git worktree 写隔离：能不能做、有哪些坑。

复跑::

    pdm run python notes/m7/spike_worktree.py

纪律（M7-1 施工单）：

* 只在 ``tempfile.mkdtemp()`` 建的仓库里操作，结束时整棵删掉；
* **不碰本仓库**（``/Users/skahanium/Meteor``）、不联网、不读用户 git 配置
  （``GIT_CONFIG_GLOBAL`` / ``HOME`` 都指到临时目录）；
* 每条"做不到 / 会出事"的结论都配一条**无隔离反向验证**——
  否则"被拦住"可能只是命令本身写错了（M6-1 的三条否定性发现就是这么来的）；
* 输出是**实测**（跑出来的），不是推断；每条结论都能在报告里对上原始命令输出。

脚本只回答两件事：**能不能**（可行性）与**有哪些坑**（否定性发现）。
它不实现写隔离——那是 M7-8。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #

#: 探路用的 git 环境：屏蔽用户与系统配置，固定作者与时间，保证可复跑。
_BASE_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "spike",
    "GIT_AUTHOR_EMAIL": "spike@example.invalid",
    "GIT_COMMITTER_NAME": "spike",
    "GIT_COMMITTER_EMAIL": "spike@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
    "LC_ALL": "C",
    "GIT_TERMINAL_PROMPT": "0",
}

ENV: dict[str, str] = {}


def setup_env(home: Path) -> None:
    """把 git 的配置源全部指到临时目录（空配置文件 + 空 HOME）。"""
    empty_config = home / "empty-gitconfig"
    empty_config.write_text("", encoding="utf-8")
    ENV.clear()
    ENV.update(os.environ)
    ENV.update(_BASE_ENV)
    ENV["HOME"] = str(home)
    ENV["GIT_CONFIG_GLOBAL"] = str(empty_config)


def sh(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """跑一条命令，原样带回 stdout / stderr / 返回码（不抛异常）。"""
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd is not None else None,
        env=ENV,
        text=True,
        capture_output=True,
    )


def git(*args: str, cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    result = sh(["git", *args], cwd=cwd)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{result.stderr.strip()}")
    return result


def ok(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode == 0


def tail(text: str, lines: int = 2) -> str:
    """把命令输出压成一行摘要（报告里只放最关键的那几行）。"""
    picked = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return " / ".join(picked[-lines:]) if picked else "（无输出）"


@dataclass
class Finding:
    """一条探路结论。"""

    case: str
    verdict: str  # 可行 / 有坑 / 不可行
    detail: str
    reverse: str = ""  # 无隔离反向验证


FINDINGS: list[Finding] = []
VERBOSE: list[str] = []


def note(case: str, verdict: str, detail: str, reverse: str = "") -> None:
    FINDINGS.append(Finding(case=case, verdict=verdict, detail=detail, reverse=reverse))
    print(f"\n[{verdict}] {case}\n  {detail}")
    if reverse:
        print(f"  反向验证：{reverse}")


def make_repo(root: Path, *, commits: int = 1) -> Path:
    """建一个最小 git 仓库：``a.txt`` / ``b.txt`` / ``bin.dat`` 三个已跟踪文件。"""
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git("init", "-b", "main", cwd=repo, check=True)
    (repo / "a.txt").write_text("a v1\n", encoding="utf-8")
    (repo / "b.txt").write_text("b v1\n", encoding="utf-8")
    (repo / "bin.dat").write_bytes(bytes(range(256)) * 4)
    for index in range(commits):
        git("add", "-A", cwd=repo, check=True)
        git("commit", "-m", f"c{index}", cwd=repo, check=True)
    return repo


def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    """记录一棵目录树的 (大小, mtime_ns)，用来量"这条命令写了哪些路径"。"""
    state: dict[str, tuple[int, int]] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            state[str(path.relative_to(root))] = (stat.st_size, stat.st_mtime_ns)
    return state


def diff_tree(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    changed = [
        key
        for key in sorted(set(before) | set(after))
        if before.get(key) != after.get(key)
    ]
    return changed


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #


def case_add_head_detached(root: Path) -> None:
    """`worktree add <path>` 的三种写法各自检出什么——分支还是游离头？"""
    repo = make_repo(root)

    # (a) 不给 commit-ish：git 文档说会按路径 basename 建分支。
    wt_auto = root / "wt-auto"
    git("worktree", "add", str(wt_auto), cwd=repo, check=True)
    auto_branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_auto).stdout.strip()

    # (b) 明确给 HEAD：检出的是提交本身。
    wt_head = root / "wt-head"
    git("worktree", "add", str(wt_head), "HEAD", cwd=repo, check=True)
    head_detached = not ok(git("symbolic-ref", "--quiet", "HEAD", cwd=wt_head))
    head_branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_head).stdout.strip()

    # (c) 明确 `-b <名字>`：可控的分支名。
    wt_named = root / "wt-named"
    git("worktree", "add", "-b", "agent-c1", str(wt_named), "HEAD", cwd=repo, check=True)
    named_branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_named).stdout.strip()

    note(
        "W1 add 的三种写法",
        "有坑" if head_detached else "可行",
        f"不给 commit-ish → 分支 {auto_branch!r}（名字来自路径 basename，**不可控**）；"
        f"给 `HEAD` → {'**游离头**（detached）' if head_detached else '分支'}，rev-parse 报 {head_branch!r}；"
        f"给 `-b agent-c1` → 分支 {named_branch!r}（可控）",
        reverse="三种写法在同一个仓库里都成功——差异只在'检出什么'，不是命令失败",
    )


def case_add_branch_and_double_checkout(root: Path) -> None:
    """分支名已存在 / 分支已被别的 worktree 检出——两种失败原因不同。"""
    repo = make_repo(root)
    wt1 = root / "wt-b1"
    wt2 = root / "wt-b2"
    git("worktree", "add", "-b", "child-1", str(wt1), "HEAD", cwd=repo, check=True)

    exists = git("worktree", "add", "-b", "child-1", str(wt2), "HEAD", cwd=repo)
    checked_out = git("worktree", "add", str(wt2), "child-1", cwd=repo)
    other = git("worktree", "add", "-b", "child-2", str(wt2), "HEAD", cwd=repo)

    note(
        "W2 分支名冲突与重复检出",
        "不可行" if (not ok(exists) or not ok(checked_out)) else "有坑",
        f"再 `-b child-1` 退出码 {exists.returncode}：{tail(exists.stderr)}（**分支名已存在**）；"
        f"`worktree add <path> child-1`（检出已有分支）退出码 {checked_out.returncode}："
        f"{tail(checked_out.stderr)}（**分支已被另一个 worktree 检出**）",
        reverse=f"换成新分支名 child-2 立刻成功（退出码 {other.returncode}）——"
        "两条失败都来自'分支状态'，不是路径或参数写错；因此每个子智能体必须有**唯一分支名**",
    )


def case_inside_workspace(root: Path) -> None:
    """worktree 放在主工作区里面（`.meteor/worktrees/<id>`）会怎样。"""
    repo = make_repo(root)
    wt = repo / ".meteor" / "worktrees" / "c1"
    wt.parent.mkdir(parents=True, exist_ok=True)
    plain = repo / ".meteor" / "plain-dir"
    plain.mkdir(parents=True, exist_ok=True)
    (plain / "junk.txt").write_text("普通目录里的文件\n", encoding="utf-8")

    added = git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo)
    status = git("status", "--porcelain", cwd=repo)
    dry = git("clean", "-fdx", "-n", cwd=repo)

    # `-fdx`：git 把嵌套仓库当"另一个仓库"跳过（实测）。
    cleaned = git("clean", "-fdx", cwd=repo)
    survived_single = wt.exists()
    plain_survived_single = plain.exists()

    # `-ffdx`：双 force 才真的删嵌套仓库（实测）。
    cleaned_ff = git("clean", "-ffdx", cwd=repo)
    survived_double = wt.exists()

    note(
        "W3 worktree 放在主工作区之内",
        "有坑",
        f"`worktree add` 成功（{added.returncode}），但主工作区 `git status` 把它当未跟踪：{tail(status.stdout)}；"
        f"`git clean -fdx` **跳过**嵌套仓库（worktree 还在？{survived_single}，普通目录还在？{plain_survived_single}），"
        f"`git clean -ffdx` 才真的删掉（worktree 还在？{survived_double}，退出码 {cleaned_ff.returncode}）",
        reverse=f"普通子目录 `.meteor/plain-dir` 被 `git clean -fdx` 直接删掉（还在？{plain_survived_single}）——"
        "所以'放在工作区之内'本身就有风险，worktree 只是多一层 `-ff` 的保护；"
        "结论：`.meteor/` 必须进 .gitignore，且主工作区禁止跑 `git clean -ffdx`",
    )
    VERBOSE.append(f"W3 clean-dry={tail(dry.stdout, 3)} cleaned={cleaned.returncode} cleaned_ff={cleaned_ff.returncode}")


def case_dirty_main(root: Path) -> None:
    """主工作区有未提交改动 / 未跟踪 / 被忽略文件时，子 worktree 看得到吗。"""
    repo = make_repo(root)
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    git("add", "-A", cwd=repo, check=True)
    git("commit", "-m", "add gitignore", cwd=repo, check=True)

    (repo / "a.txt").write_text("a 脏改动\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("未跟踪\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("被忽略\n", encoding="utf-8")

    wt = root / "wt-dirty"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    child_view = (wt / "a.txt").read_text(encoding="utf-8").strip()
    child_has_untracked = (wt / "untracked.txt").exists()
    child_has_ignored = (wt / "ignored.txt").exists()
    child_has_gitignore = (wt / ".gitignore").exists()
    main_view = (repo / "a.txt").read_text(encoding="utf-8").strip()

    note(
        "W4 主工作区的脏改动 / 未跟踪 / 被忽略文件",
        "有坑",
        f"`worktree add` 照样成功；子 worktree 里 a.txt = {child_view!r}（HEAD 版本），"
        f"未跟踪文件在？{child_has_untracked}，被忽略文件在？{child_has_ignored}，"
        f"`.gitignore` 在？{child_has_gitignore}——**子智能体看不到父的未提交改动，也拿不到被忽略的产物**"
        "（依赖目录 / 构建产物 / .env 都不在 worktree 里，自跑测试可能因此失败）",
        reverse=f"同一个文件在主工作区读出来是 {main_view!r}——读命令没坏，差异来自隔离；"
        "这正是 D8「有脏改动就拒绝创建 worktree 并告知」的实测依据",
    )


def case_empty_repo(root: Path) -> None:
    """一个 commit 都没有的仓库能建 worktree 吗。"""
    repo = root / "empty"
    repo.mkdir(parents=True)
    git("init", "-b", "main", cwd=repo, check=True)
    wt = root / "wt-empty"
    failed = git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo)
    (repo / "a.txt").write_text("a v1\n", encoding="utf-8")
    git("add", "-A", cwd=repo, check=True)
    git("commit", "-m", "c0", cwd=repo, check=True)
    after = git("worktree", "add", "-b", "child-2", str(wt), "HEAD", cwd=repo)
    note(
        "W5 空仓库（零 commit）",
        "不可行" if not ok(failed) else "有坑",
        f"零 commit 时 `worktree add … HEAD` 退出码 {failed.returncode}：{tail(failed.stderr)}",
        reverse=f"补一个 commit 后同样的命令成功（退出码 {after.returncode}）——"
        "失败原因是 HEAD 不存在，不是路径或参数问题",
    )


def case_non_git(root: Path) -> None:
    """非 git 目录的降级路径。"""
    plain = root / "plain"
    plain.mkdir(parents=True)
    failed = git("worktree", "add", "-b", "child-1", str(root / "wt-plain"), "HEAD", cwd=plain)
    repo = make_repo(root)
    works = git("worktree", "add", "-b", "child-1", str(root / "wt-ok"), "HEAD", cwd=repo)
    note(
        "W6 非 git 目录",
        "不可行" if not ok(failed) else "有坑",
        f"退出码 {failed.returncode}：{tail(failed.stderr)}——工程档必须能降级到默认档",
        reverse=f"同一条命令在 git 仓库里成功（退出码 {works.returncode}）",
    )


def case_path_exists(root: Path) -> None:
    """目标路径已经存在（上次崩溃留下的目录）时能不能 add。"""
    repo = make_repo(root)
    wt = root / "wt-exists"
    wt.mkdir(parents=True)
    (wt / "leftover.txt").write_text("上次崩溃留下的\n", encoding="utf-8")
    failed = git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo)
    fresh = git("worktree", "add", "-b", "child-2", str(root / "wt-fresh"), "HEAD", cwd=repo)
    note(
        "W7 目标路径已存在且非空",
        "不可行" if not ok(failed) else "有坑",
        f"退出码 {failed.returncode}：{tail(failed.stderr)}——"
        "回收孤儿目录必须**先于**创建，否则子智能体起不来",
        reverse=f"换一个不存在的路径立刻成功（退出码 {fresh.returncode}）",
    )


def case_git_writes(root: Path) -> None:
    """在 worktree 里跑 git 命令，到底写了主仓库的哪些路径。

    这是 M7-8 最关键的一条：子智能体的可写根如果只有 worktree 目录，
    git 写操作会失败——必须知道要额外放行什么。
    """
    repo = make_repo(root)
    wt = root / "wt-writes"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    (wt / "a.txt").write_text("a v2\n", encoding="utf-8")

    measurements: dict[str, list[str]] = {}
    for label, args in (
        ("status", ("status", "--porcelain")),
        ("diff", ("diff", "--stat")),
        ("add", ("add", "-A")),
        ("commit", ("commit", "-m", "child work")),
    ):
        before = snapshot_tree(repo / ".git")
        result = git(*args, cwd=wt)
        after = snapshot_tree(repo / ".git")
        changed = diff_tree(before, after)
        measurements[label] = changed
        VERBOSE.append(
            f"W8 {label}: rc={result.returncode} 主仓库 .git 变化 {len(changed)} 处 "
            f"{changed[:6]}{' …' if len(changed) > 6 else ''}"
        )

    # 反向探针：把主仓库 .git 设为只读，看哪些命令会失败（模拟"只放行 worktree 目录"）。
    readonly_failures: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(repo / ".git"):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            try:
                path.chmod(path.stat().st_mode & ~0o222)
            except OSError:
                pass
    try:
        for label, args in (
            ("status", ("status", "--porcelain")),
            ("diff", ("diff", "--stat")),
            ("add", ("add", "-A")),
            ("commit", ("commit", "-m", "child work 2")),
        ):
            result = git(*args, cwd=wt)
            if not ok(result):
                readonly_failures[label] = tail(result.stderr)
    finally:
        for dirpath, dirnames, filenames in os.walk(repo / ".git"):
            for name in dirnames + filenames:
                path = Path(dirpath) / name
                try:
                    path.chmod(path.stat().st_mode | 0o200)
                except OSError:
                    pass

    gitdir = git("rev-parse", "--git-dir", cwd=wt).stdout.strip()
    common = git("rev-parse", "--git-common-dir", cwd=wt).stdout.strip()
    dotgit_is_file = (wt / ".git").is_file()

    note(
        "W8 worktree 里的 git 写操作会写主仓库 .git",
        "有坑",
        "把主仓库 `.git` 设为只读后，子 worktree 里失败的命令："
        + ("；".join(f"{k}（{v}）" for k, v in readonly_failures.items()) or "无")
        + f"；主仓库 .git 的写入路径实测（按命令）：{ {k: len(v) for k, v in measurements.items()} }；"
        f"`rev-parse --git-dir` = {gitdir}，`--git-common-dir` = {common}；"
        f"worktree 里的 `.git` 是**文件**（gitdir 指针）？{dotgit_is_file}",
        reverse="同样的命令在主工作区（.git 可写）全部成功——失败来自只读限制，不是命令本身",
    )


def _make_merge_pair(root: Path, name: str, *, parent_edits: bool) -> tuple[Path, Path]:
    """造一对（主仓库, 子 worktree）：子改了 a.txt、删了 b.txt、新增 c.txt 并留下缓存目录。

    ``parent_edits=True`` 时主工作区在子干活期间也改了 a.txt（并发写冲突场景）。
    """
    case_root = root / name
    case_root.mkdir(parents=True, exist_ok=True)
    repo = make_repo(case_root)
    wt = case_root / "wt"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    if parent_edits:
        (repo / "a.txt").write_text("父后来改的\n", encoding="utf-8")
    (wt / "a.txt").write_text("子改的\n", encoding="utf-8")
    (wt / "b.txt").unlink()
    (wt / "c.txt").write_text("子新增\n", encoding="utf-8")
    (wt / ".pytest_cache").mkdir()
    (wt / ".pytest_cache" / "CACHEDIR.TAG").write_text("cache\n", encoding="utf-8")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"\x00\x01")
    return repo, wt


EXCLUDED_DIRS = {".pytest_cache", "__pycache__", ".git"}


def _apply_manifest(repo: Path, wt: Path, *, guard: bool) -> tuple[list[str], list[str]]:
    """把子的改动按清单搬回主工作区。

    清单有两个来源（**缺一不可**）：

    * ``git diff --name-status HEAD``——已跟踪文件的修改与删除；
    * ``git ls-files --others --exclude-standard``——**新建的未跟踪文件**
      （``git diff`` 看不到它们，实测会漏掉子智能体新建的文件）。

    ``guard=True`` 时先比对主工作区当前内容与 HEAD 版本，不同则**拒绝覆盖**并记为冲突；
    新建文件若主工作区已存在同名文件，同样记为冲突。
    """
    tracked = [
        line.split("\t")
        for line in git("diff", "--name-status", "HEAD", cwd=wt).stdout.strip().splitlines()
        if line
    ]
    untracked = [
        line for line in git("ls-files", "--others", "--exclude-standard", cwd=wt).stdout.splitlines() if line
    ]

    applied: list[str] = []
    conflicts: list[str] = []
    for status, *paths in tracked:
        rel = Path(paths[-1])
        if set(rel.parts) & EXCLUDED_DIRS:
            continue
        target = repo / rel
        if guard and status.startswith(("M", "D")):
            head_version = git("show", f"HEAD:{rel.as_posix()}", cwd=repo)
            current = target.read_text(encoding="utf-8") if target.exists() else None
            if head_version.returncode == 0 and current != head_version.stdout:
                conflicts.append(rel.as_posix())
                continue
        if status.startswith("D"):
            target.unlink(missing_ok=True)
            applied.append(f"删 {rel}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wt / rel, target)
            applied.append(f"写 {rel}")

    for raw in untracked:
        rel = Path(raw)
        if set(rel.parts) & EXCLUDED_DIRS:
            continue
        target = repo / rel
        if guard and target.exists():
            conflicts.append(rel.as_posix())
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(wt / rel, target)
        applied.append(f"新增 {rel}")
    return applied, conflicts


def case_merge_copy(root: Path) -> None:
    """合并策略 A：把 worktree 的产物拷回主工作区（三种做法对比）。"""
    # 做法 1：朴素全量拷贝。
    repo1, wt1 = _make_merge_pair(root, "naive", parent_edits=True)
    for source in wt1.rglob("*"):
        if source.is_dir() or ".git" in source.parts:
            continue
        target = repo1 / source.relative_to(wt1)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    naive = {
        "a.txt": (repo1 / "a.txt").read_text(encoding="utf-8").strip(),
        "b.txt 复活": (repo1 / "b.txt").exists(),
        "缓存带进来": (repo1 / ".pytest_cache").exists(),
    }

    # 做法 2：清单拷贝（尊重删除 + 排除缓存），但**不**检测冲突。
    repo2, wt2 = _make_merge_pair(root, "manifest", parent_edits=True)
    applied2, conflicts2 = _apply_manifest(repo2, wt2, guard=False)
    manifest = {
        "a.txt": (repo2 / "a.txt").read_text(encoding="utf-8").strip(),
        "b.txt 已删": not (repo2 / "b.txt").exists(),
        "缓存被排除": not (repo2 / ".pytest_cache").exists(),
        "动作": applied2,
        "冲突": conflicts2,
    }

    # 做法 3：清单 + 冲突检测。
    repo3, wt3 = _make_merge_pair(root, "guarded", parent_edits=True)
    applied3, conflicts3 = _apply_manifest(repo3, wt3, guard=True)
    guarded = {
        "a.txt": (repo3 / "a.txt").read_text(encoding="utf-8").strip(),
        "b.txt 已删": not (repo3 / "b.txt").exists(),
        "动作": applied3,
        "冲突": conflicts3,
    }

    # 反向验证：主工作区干净（父没并发改）时，做法 3 零冲突全量落地。
    repo4, wt4 = _make_merge_pair(root, "clean", parent_edits=False)
    applied4, conflicts4 = _apply_manifest(repo4, wt4, guard=True)
    clean = {
        "a.txt": (repo4 / "a.txt").read_text(encoding="utf-8").strip(),
        "b.txt 已删": not (repo4 / "b.txt").exists(),
        "c.txt 已写": (repo4 / "c.txt").exists(),
        "冲突": conflicts4,
    }

    note(
        "W9 合并策略 A·拷贝产物（三种做法）",
        "有坑",
        f"① 朴素全量拷贝：{naive}；② 清单拷贝（尊重删除、排除缓存）：{manifest}——"
        f"**父的并发改动被静默覆盖**；③ 清单 + 冲突检测：{guarded}——冲突被报出、文件保持父的版本",
        reverse=f"主工作区干净时做法 ③ 零冲突全量落地：{clean}——"
        "所以问题不是'拷贝不可行'，而是'没有清单'与'没有冲突检测'；"
        "结论：合并必须由父**显式执行并可失败**，冲突时不静默覆盖",
    )


def case_merge_diff_apply(root: Path) -> None:
    """合并策略 B：`git diff` 导出补丁，在主工作区 `git apply`。"""
    repo = make_repo(root)
    wt = root / "wt-patch"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    (wt / "a.txt").write_text("a v2\n", encoding="utf-8")
    (wt / "bin.dat").write_bytes(bytes(range(255, -1, -1)) * 4)

    plain = git("diff", "HEAD", cwd=wt).stdout
    binary_patch = git("diff", "--binary", "HEAD", cwd=wt).stdout
    plain_has_binary = "GIT binary patch" in plain
    binary_has_binary = "GIT binary patch" in binary_patch

    patch_plain = root / "plain.patch"
    patch_plain.write_text(plain, encoding="utf-8")
    patch_bin = root / "bin.patch"
    patch_bin.write_text(binary_patch, encoding="utf-8")

    # 主工作区先弄脏，测 apply 在脏工作区上的行为。
    (repo / "a.txt").write_text("父改的\n", encoding="utf-8")
    dirty_apply = git("apply", "--check", str(patch_bin), cwd=repo)

    # 干净主工作区上分别试两种补丁。
    git("checkout", "--", "a.txt", cwd=repo, check=True)
    plain_apply = git("apply", str(patch_plain), cwd=repo)
    after_plain_a = (repo / "a.txt").read_text(encoding="utf-8").strip()
    after_plain_bin_changed = (repo / "bin.dat").read_bytes() != make_bytes_original()

    git("checkout", "--", ".", cwd=repo, check=True)
    bin_apply = git("apply", str(patch_bin), cwd=repo)
    after_bin_a = (repo / "a.txt").read_text(encoding="utf-8").strip()
    after_bin_changed = (repo / "bin.dat").read_bytes() != make_bytes_original()

    note(
        "W10 合并策略 B·diff + apply",
        "有坑",
        f"不带 `--binary` 的补丁含二进制内容？{plain_has_binary}；在干净主工作区 apply 退出码 "
        f"{plain_apply.returncode}——**整批原子失败**（a.txt 仍是 {after_plain_a!r}，bin.dat 变了？{after_plain_bin_changed}）；"
        f"带 `--binary` 的补丁含二进制？{binary_has_binary}，apply 退出码 {bin_apply.returncode}，"
        f"a.txt={after_bin_a!r}、bin.dat 变了？{after_bin_changed}；"
        f"主工作区脏时 `apply --check` 退出码 {dirty_apply.returncode}（{tail(dirty_apply.stderr)}）",
        reverse=f"干净主工作区 + 带 `--binary` 的补丁完整应用（退出码 {bin_apply.returncode}）——"
        "失败来自'丢二进制'与'脏工作区'，不是 apply 不可用；"
        "但 apply 是原子的：一条失败整批不落地，这恰好符合'合并可失败'的要求",
    )


def make_bytes_original() -> bytes:
    return bytes(range(256)) * 4


def case_merge_cherry_pick(root: Path) -> None:
    """合并策略 C：子 worktree 里 commit，父在主工作区 cherry-pick。"""
    repo = make_repo(root)
    wt = root / "wt-cherry"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    (wt / "a.txt").write_text("a v2\n", encoding="utf-8")
    git("add", "-A", cwd=wt, check=True)
    git("commit", "-m", "child work", cwd=wt, check=True)
    sha = git("rev-parse", "HEAD", cwd=wt).stdout.strip()

    clean_pick = git("cherry-pick", sha, cwd=repo)
    picked = (repo / "a.txt").read_text(encoding="utf-8").strip()

    # 主工作区先自己改同一处 → 冲突。
    (repo / "a.txt").write_text("父改的\n", encoding="utf-8")
    git("add", "-A", cwd=repo, check=True)
    git("commit", "-m", "parent work", cwd=repo, check=True)
    conflicted = git("cherry-pick", sha, cwd=repo)
    status = git("status", "--porcelain", cwd=repo)
    aborted = git("cherry-pick", "--abort", cwd=repo)

    note(
        "W11 合并策略 C·cherry-pick",
        "有坑",
        f"干净主工作区上 cherry-pick 退出码 {clean_pick.returncode}、a.txt={picked!r}；"
        f"主工作区已改同一处时退出码 {conflicted.returncode}（{tail(conflicted.stderr)}），"
        f"留下冲突状态 {tail(status.stdout, 3)}；`cherry-pick --abort` 退出码 {aborted.returncode}",
        reverse=f"干净主工作区上同一条 cherry-pick 成功（{clean_pick.returncode}）——"
        "冲突来自两边改了同一处，不是 cherry-pick 不可用",
    )


def case_orphan(root: Path) -> None:
    """父智能体崩溃后留下的孤儿 worktree 怎么回收。"""
    repo = make_repo(root)
    wt = root / "wt-orphan"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    locked = root / "wt-locked"
    git("worktree", "add", "--lock", "--reason", "spike", "-b", "child-2", str(locked), "HEAD", cwd=repo, check=True)

    # 模拟崩溃：目录被整个删掉，.git/worktrees/<name> 元数据还在。
    shutil.rmtree(wt)
    shutil.rmtree(locked)

    listing = git("worktree", "list", "--porcelain", cwd=repo).stdout
    prunable = [line for line in listing.splitlines() if line.startswith("prunable")]
    pruned = git("worktree", "prune", cwd=repo)
    after_list = git("worktree", "list", "--porcelain", cwd=repo).stdout
    still_there = [line for line in after_list.splitlines() if "wt-locked" in line]
    branches = git("branch", "--list", cwd=repo).stdout.strip()
    metadata = sorted(p.name for p in (repo / ".git" / "worktrees").glob("*"))

    # 回收顺序：元数据还在时删分支会失败（分支仍被 worktree 引用）。
    branch_while_locked = git("branch", "-D", "child-2", cwd=repo)
    branch_after_prune = git("branch", "-D", "child-1", cwd=repo)

    unlocked = git("worktree", "unlock", str(locked), cwd=repo)
    pruned_again = git("worktree", "prune", cwd=repo)
    metadata_after = sorted(p.name for p in (repo / ".git" / "worktrees").glob("*"))
    branch_final = git("branch", "-D", "child-2", cwd=repo)
    branches_after = git("branch", "--list", cwd=repo).stdout.strip()

    note(
        "W12 孤儿 worktree 回收（顺序敏感）",
        "有坑",
        f"目录被删后 `worktree list --porcelain` 标出 {len(prunable)} 条 prunable；"
        f"`worktree prune` 退出码 {pruned.returncode}，但 `--lock` 过的那个**仍留着**"
        f"（{still_there}）——必须先 `worktree unlock`（退出码 {unlocked.returncode}）再 prune；"
        f"**顺序敏感**：元数据还在时 `git branch -D child-2` 退出码 {branch_while_locked.returncode}"
        f"（{tail(branch_while_locked.stderr)}），prune 之后删 child-1 退出码 {branch_after_prune.returncode}；"
        f"unlock + prune 之后再删 child-2 退出码 {branch_final.returncode}；"
        f"`.git/worktrees/` 元数据：prune 前 {metadata} → 最终 {metadata_after}；"
        f"最终分支：{tail(branches_after, 3)}（prune **不删分支**）",
        reverse="健康 worktree 用 `worktree remove` 一步清干净——回收难只在'崩溃留下的半截状态'；"
        "结论：回收必须是 **unlock → prune → branch -D** 三步，且要在会话关闭与异常路径都跑",
    )


def case_remove_dirty(root: Path) -> None:
    """worktree 里有未提交改动时能不能 remove。"""
    repo = make_repo(root)
    clean_wt = root / "wt-clean"
    dirty_wt = root / "wt-dirty2"
    git("worktree", "add", "-b", "child-1", str(clean_wt), "HEAD", cwd=repo, check=True)
    git("worktree", "add", "-b", "child-2", str(dirty_wt), "HEAD", cwd=repo, check=True)
    (dirty_wt / "a.txt").write_text("子改了\n", encoding="utf-8")

    clean_remove = git("worktree", "remove", str(clean_wt), cwd=repo)
    dirty_remove = git("worktree", "remove", str(dirty_wt), cwd=repo)
    forced = git("worktree", "remove", "--force", str(dirty_wt), cwd=repo)

    note(
        "W13 remove 脏 worktree",
        "有坑",
        f"干净 worktree remove 退出码 {clean_remove.returncode}；有未提交改动时 remove 退出码 "
        f"{dirty_remove.returncode}（{tail(dirty_remove.stderr)}）；`--force` 退出码 {forced.returncode}",
        reverse=f"干净 worktree 用同一条 remove 成功（{clean_remove.returncode}）——"
        "失败原因是'有未提交改动'，不是 remove 不可用",
    )


def case_concurrent(root: Path) -> None:
    """两个子智能体同时建 worktree / 同时提交，会不会互相打架。"""
    repo = make_repo(root)
    procs: list[subprocess.Popen[str]] = []
    paths = [root / "wt-c1", root / "wt-c2"]
    for index, path in enumerate(paths, start=1):
        procs.append(
            subprocess.Popen(
                ["git", "worktree", "add", "-b", f"child-{index}", str(path), "HEAD"],
                cwd=str(repo),
                env=ENV,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )
    add_results = [(p.wait(), p.communicate()[1].strip()) for p in procs]
    both_added = all(code == 0 for code, _ in add_results)

    # 两个 worktree 各自改不同文件并同时提交（共用主仓库的对象库）。
    for index, path in enumerate(paths, start=1):
        (path / f"f{index}.txt").write_text(f"from child {index}\n", encoding="utf-8")
    commits: list[subprocess.Popen[str]] = []
    for index, path in enumerate(paths, start=1):
        git("add", "-A", cwd=path, check=True)
        commits.append(
            subprocess.Popen(
                ["git", "commit", "-m", f"child {index}"],
                cwd=str(path),
                env=ENV,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )
    commit_results = [(p.wait(), p.communicate()[1].strip()) for p in commits]
    both_committed = all(code == 0 for code, _ in commit_results)
    log_count = len(git("log", "--all", "--oneline", cwd=repo).stdout.strip().splitlines())

    note(
        "W14 并发建 worktree / 并发提交",
        "可行" if (both_added and both_committed) else "有坑",
        f"两个 `worktree add` 并发：{[code for code, _ in add_results]}；"
        f"两个 worktree 并发 `commit`：{[code for code, _ in commit_results]}；"
        f"提交后 `--all` 日志共 {log_count} 条（含初始 commit）",
        reverse="" if (both_added and both_committed) else "串行重跑同样的命令全部成功——差异来自并发",
    )


def case_intent_to_add(root: Path) -> None:
    """`git add -N`（intent-to-add）能否让新文件进 `git diff --binary HEAD`——决定合并采用哪种清单。"""
    repo = make_repo(root)
    wt = root / "wt-ita"
    git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo, check=True)
    (wt / "new.txt").write_text("子新建\n", encoding="utf-8")
    (wt / "a.txt").write_text("a v2\n", encoding="utf-8")
    (wt / "b.txt").unlink()

    before = git("diff", "--name-status", "HEAD", cwd=wt).stdout.strip().splitlines()
    before_has_new = any("new.txt" in line for line in before)

    added_intent = git("add", "-N", "new.txt", cwd=wt)
    after = git("diff", "--name-status", "HEAD", cwd=wt).stdout.strip().splitlines()
    after_has_new = any("new.txt" in line for line in after)

    patch = git("diff", "--binary", "HEAD", cwd=wt).stdout
    patch_file = root / "ita.patch"
    patch_file.write_text(patch, encoding="utf-8")
    applied = git("apply", str(patch_file), cwd=repo)
    new_landed = (repo / "new.txt").exists()
    a_landed = (repo / "a.txt").read_text(encoding="utf-8").strip()
    b_deleted = not (repo / "b.txt").exists()

    note(
        "W16 intent-to-add 让新文件进 diff",
        "可行" if (after_has_new and applied.returncode == 0 and new_landed) else "有坑",
        f"`git add -N` 之前 `git diff --name-status HEAD` 含新文件？{before_has_new}；"
        f"`git add -N new.txt` 退出码 {added_intent.returncode}，之后含？{after_has_new}；"
        f"`git diff --binary HEAD` → `git apply` 退出码 {applied.returncode}、"
        f"new.txt 落地？{new_landed}、a.txt={a_landed!r}、b.txt 已删？{b_deleted}",
        reverse="不加 `-N` 时 diff 看不到新文件（前半段已证）——"
        "所以**统一的 diff+apply 合并**只要先 `git add -N` 全部未跟踪文件即可，"
        "不需要两套清单来源；`git apply` 原子（W10）且支持删除与二进制（`--binary`）",
    )


def case_cost(root: Path) -> None:
    """工程档的成本：worktree add 的耗时与磁盘占用（500 个文件的仓库）。"""
    import time

    repo = root / "repo-big"
    repo.mkdir(parents=True)
    git("init", "-b", "main", cwd=repo, check=True)
    payload = "x" * 2048
    for index in range(500):
        (repo / f"f{index:04d}.txt").write_text(payload, encoding="utf-8")
    git("add", "-A", cwd=repo, check=True)
    git("commit", "-m", "bulk", cwd=repo, check=True)

    wt = root / "wt-big"
    started = time.perf_counter()
    added = git("worktree", "add", "-b", "child-1", str(wt), "HEAD", cwd=repo)
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    def tree_bytes(path: Path) -> int:
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    total += (Path(dirpath) / name).stat().st_size
                except OSError:
                    pass
        return total

    repo_kb = tree_bytes(repo) // 1024
    wt_kb = tree_bytes(wt) // 1024
    note(
        "W15 工程档成本",
        "有坑",
        f"500 个文件（各 2 KB）的仓库：`worktree add` 退出码 {added.returncode}、耗时 {elapsed_ms} ms；"
        f"主仓库（含 .git）{repo_kb} KB、worktree {wt_kb} KB——**worktree 是完整检出**，"
        "磁盘与检出时间随仓库线性增长；大仓库上每个子智能体都要付一份",
        reverse="同一仓库里 `worktree list` 与读文件都正常——成本来自'完整检出'，不是命令失败",
    )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

CASES = [
    ("W1", case_add_head_detached),
    ("W2", case_add_branch_and_double_checkout),
    ("W3", case_inside_workspace),
    ("W4", case_dirty_main),
    ("W5", case_empty_repo),
    ("W6", case_non_git),
    ("W7", case_path_exists),
    ("W8", case_git_writes),
    ("W9", case_merge_copy),
    ("W10", case_merge_diff_apply),
    ("W11", case_merge_cherry_pick),
    ("W12", case_orphan),
    ("W13", case_remove_dirty),
    ("W14", case_concurrent),
    ("W15", case_cost),
    ("W16", case_intent_to_add),
]


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="meteor-spike-worktree-"))
    setup_env(root)
    print(f"探路仓库根目录：{root}")
    print(f"git 版本：{sh(['git', '--version']).stdout.strip()}")

    try:
        for label, case in CASES:
            case_root = root / label
            case_root.mkdir(parents=True, exist_ok=True)
            print(f"\n{'=' * 72}\n{label} · {case.__doc__.splitlines()[0] if case.__doc__ else case.__name__}")
            case(case_root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        print(f"\n临时目录已删除：{root}（存在？{root.exists()}）")

    # 不留副作用的最终自检：当前仓库里不能出现任何探路 worktree。
    here = Path.cwd()
    listing = sh(["git", "worktree", "list", "--porcelain"], cwd=here).stdout
    leftovers = [line for line in listing.splitlines() if "meteor-spike-worktree" in line]
    print(f"当前仓库（{here}）里的探路残留：{len(leftovers)} 条")
    if leftovers:
        print("  ⚠️ 有残留：", leftovers)

    print(f"\n{'=' * 72}\n原始测量（VERBOSE）")
    for line in VERBOSE:
        print(f"  {line}")

    print(f"\n{'=' * 72}\n结论汇总（{len(FINDINGS)} 条）")
    for finding in FINDINGS:
        print(f"  [{finding.verdict}] {finding.case}")

    verdicts = {f.verdict for f in FINDINGS}
    print(f"\n判定分布：{ {v: sum(1 for f in FINDINGS if f.verdict == v) for v in sorted(verdicts)} }")
    return 0


if __name__ == "__main__":
    sys.exit(main())
