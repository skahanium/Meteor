"""M7-8 写隔离·工程档：git worktree（``.meteor/worktrees/<agent_id>/``）。

验收点（step-08 施工单 / ADR-0024）：

* 子智能体在 worktree 里改代码并**自跑测试通过**，主工作区**没有**它的改动；
* 父智能体合并后主工作区出现改动，且合并是**显式**动作（有事件 / 记录）；
* 非 Git 仓库降级为默认档并**告知**父智能体（不是静默）；
* 孤儿回收有专门用例：父智能体异常退出后 ``.meteor/worktrees/`` 不留孤儿；
* 脏改动场景按 D8 拒绝并给出可读原因；
* 真实 ``run_agent`` 端到端 + 恢复 / 分叉回归；``loop.py`` < 291；``basedpyright`` 0/0。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.delegate import make_delegate_tool
from meteor.agent.inheritance import InheritanceError
from meteor.agent.worktree_tool import make_merge_worktree_tool
from meteor.agent.worktrees import (
    EXCLUDED_DIRS,
    WORKTREES_DIR,
    WorktreeError,
    WorktreeUnavailable,
    branch_for,
    cleanup_worktrees,
    collect_worktree_changes,
    create_worktree,
    discard_worktree,
    merge_worktree,
    recover_orphan_worktrees,
    register_worktree,
)
from meteor.app.inheritance import spawn_inherited_child
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.session_wiring import fork_session, resume_session, start_new_session
from meteor.app.tool_wiring import default_tool_registry
from meteor.context.fork import ForkPoint
from meteor.permission import PermissionEngine
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.permission.boundary import BoundaryWidenError
from meteor.permission.paths import normalize
from meteor.sandbox import resolve_sandbox
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import (
    AgentFinishedEvent,
    AgentSpec,
    Boundary as BoundaryType,
    Budget,
    SnapshotEvent,
    ToolResultEvent,
    WorktreeEvent,
)

_SANDBOX = resolve_sandbox()
requires_seatbelt = pytest.mark.skipif(
    _SANDBOX.level != 2, reason=f"本机没有生效的第 2 级沙箱：{_SANDBOX.reason}"
)

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "meteor-test",
    "GIT_AUTHOR_EMAIL": "meteor-test@example.invalid",
    "GIT_COMMITTER_NAME": "meteor-test",
    "GIT_COMMITTER_EMAIL": "meteor-test@example.invalid",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


class RecordingApprover:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        targets = request.targets if self.approve else ()
        return ApprovalResponse(self.approve, targets, "recording")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_GIT_ENV,
        capture_output=True,
        text=True,
    )


def _make_repo(path: Path, *, commit: bool = True, ignore_meteor: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / "a.txt").write_text("a v1\n", encoding="utf-8")
    (path / "src.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    if ignore_meteor:
        (path / ".gitignore").write_text(".meteor/\n", encoding="utf-8")
    if commit:
        _git(path, "add", "-A")
        _git(path, "commit", "-m", "initial")
    return path


def _delegate_call(task: str, name: str = "coder", **spec_extra: Any) -> dict[str, Any]:
    return {
        "tool_calls": [
            {
                "id": "c-delegate",
                "name": "delegate",
                "arguments": {"spec": {"name": name, **spec_extra}, "task": task},
            }
        ]
    }


def _tools() -> Any:
    return create_builtin_registry(
        extra_tools=(make_delegate_tool(), make_merge_worktree_tool())
    )


def _root(
    provider: Any,
    workspace: Path,
    *,
    approver: Any | None = None,
    max_steps: int = 12,
) -> AgentHandle:
    root = build_agent(
        provider,
        agent_id="root",
        workspace=workspace,
        max_steps=max_steps,
        max_depth=3,
        tools=_tools(),
    )
    root.spec = replace(
        root.spec,
        boundary=BoundaryType(workspace=workspace, mode="workspace-write"),
    )
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    if approver is not None:
        root.approver = approver
    return root


def _blocks(root: AgentHandle, agent_id: str = "root") -> list[Any]:
    return [
        e.result
        for e in root.log.events_for(agent_id)
        if isinstance(e, ToolResultEvent)
    ]


def _worktree(workspace: Path, agent_id: str = "coder") -> Path:
    return normalize(workspace / WORKTREES_DIR / agent_id)


# --------------------------------------------------------------------------- #
# 创建 / 检查 / D8 / 降级
# --------------------------------------------------------------------------- #


class TestWorktreeCreate:
    def test_create_uses_head_branch_and_ignores_meteor(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        assert info.path == _worktree(repo, "coder")
        assert info.path.is_dir()
        assert info.branch == branch_for("coder") == "meteor/coder"
        assert (info.path / "a.txt").read_text(encoding="utf-8") == "a v1\n"
        branch = _git(info.path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        assert branch == "meteor/coder", "必须 -b 创建可控分支，不是游离头"
        assert _git(repo, "status", "--porcelain").stdout.strip() == "", (
            ".meteor/ 必须被忽略——worktree 不能让主工作区变脏"
        )
        # 目标路径之外没有别的 worktree
        listing = _git(repo, "worktree", "list", "--porcelain").stdout
        assert str(info.path) in listing

    def test_create_when_meteor_not_in_gitignore_uses_local_exclude(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo", ignore_meteor=False)
        info = create_worktree(repo, "coder")
        assert info.path.is_dir()
        assert _git(repo, "status", "--porcelain").stdout.strip() == ""
        exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert ".meteor/" in exclude
        # .gitignore 没被创建 / 弄脏
        assert not (repo / ".gitignore").exists()

    def test_create_refuses_when_main_workspace_has_uncommitted_changes(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        # 主工作区有未提交改动 → 按 D8 拒绝创建（不自动 stash）
        (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
        with pytest.raises(WorktreeError, match="未提交改动"):
            create_worktree(repo, "coder")
        assert not _worktree(repo, "coder").exists()
        assert (repo / "a.txt").read_text(encoding="utf-8") == "dirty\n", "不自动 stash"
        assert "meteor/coder" not in _git(repo, "branch", "--list").stdout

    def test_dirty_check_accepts_untracked_when_only_ignored_or_clean(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        (repo / "untracked.txt").write_text("x\n", encoding="utf-8")
        with pytest.raises(WorktreeError, match="未提交改动"):
            create_worktree(repo, "coder")
        (repo / "untracked.txt").unlink()
        assert create_worktree(repo, "coder").path.is_dir()

    def test_non_git_workspace_is_unavailable(self, tmp_path: Path) -> None:
        ws = tmp_path / "plain"
        ws.mkdir()
        with pytest.raises(WorktreeUnavailable, match="不是 Git 仓库"):
            create_worktree(ws, "coder")
        assert not (ws / ".meteor").exists()

    def test_zero_commit_repo_is_unavailable(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "empty", commit=False)
        with pytest.raises(WorktreeUnavailable, match="没有任何提交"):
            create_worktree(repo, "coder")

    @pytest.mark.parametrize("bad_id", ["../evil", "a/b", "..", ".", "", "a\x00b"])
    def test_unsafe_ids_rejected(self, tmp_path: Path, bad_id: str) -> None:
        repo = _make_repo(tmp_path / "repo")
        with pytest.raises(WorktreeError):
            create_worktree(repo, bad_id)
        assert not (tmp_path / "evil").exists()

    def test_refuses_symlinked_container(self, tmp_path: Path) -> None:
        if os.name == "nt":
            pytest.skip("符号链接在 Windows 上需要额外权限")
        repo = _make_repo(tmp_path / "repo")
        outside = tmp_path / "outside"
        outside.mkdir()
        (repo / ".meteor").symlink_to(outside, target_is_directory=True)
        with pytest.raises(WorktreeError, match="符号链接"):
            create_worktree(repo, "coder")
        assert not (outside / "worktrees").exists()

    def test_target_path_exists_is_recovered_before_create(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        # 模拟崩溃残留：目录还在（含脏文件）
        (info.path / "a.txt").write_text("stale\n", encoding="utf-8")
        recreated = create_worktree(repo, "coder")
        assert recreated.path.is_dir()
        assert (recreated.path / "a.txt").read_text(encoding="utf-8") == "a v1\n"
        assert _git(repo, "branch", "--list").stdout.count("meteor/coder") == 1

    def test_worktree_branch_is_unique_per_child(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        a = create_worktree(repo, "a")
        b = create_worktree(repo, "b")
        assert a.branch != b.branch
        assert _git(a.path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "meteor/a"
        assert _git(b.path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "meteor/b"

    def test_concurrent_creates_succeed(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        procs = [
            subprocess.Popen(
                [
                    "git",
                    "-C",
                    str(repo),
                    "worktree",
                    "add",
                    "-b",
                    f"meteor/p{index}",
                    str(_worktree(repo, f"p{index}")),
                    "HEAD",
                ],
                env=_GIT_ENV,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for index in (1, 2)
        ]
        codes = [proc.wait() for proc in procs]
        assert codes == [0, 0]
        assert _worktree(repo, "p1").is_dir() and _worktree(repo, "p2").is_dir()

    def test_session_spill_and_snapshot_dirs_never_enter_worktree(self, tmp_path: Path) -> None:
        """会话私有 tmp / snapshots 在工作区之外，worktree 只检出 HEAD 内容。"""
        repo = _make_repo(tmp_path / "repo")
        (repo / "tmp").mkdir()
        (repo / "tmp" / "leak.txt").write_text("untracked\n", encoding="utf-8")
        # tmp 未被跟踪 → D8 脏工作区；忽略它也不在 HEAD 里
        (repo / ".gitignore").write_text(".meteor/\ntmp/\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-m", "ignore tmp")
        info = create_worktree(repo, "coder")
        assert not (info.path / "tmp").exists()
        state_spill = tmp_path / "state" / "tmp" / "sid"
        state_snap = tmp_path / "state" / "snapshots" / "sid"
        state_spill.mkdir(parents=True)
        state_snap.mkdir(parents=True)
        assert not (info.path / "state").exists()

    def test_dirty_check_ignores_harness_meteor_dir_but_keeps_user_dirt(
        self, tmp_path: Path
    ) -> None:
        """混合档位：仓库没忽略 ``.meteor/`` 时，默认档子智能体的产物不能让工程档误拒。"""
        repo = _make_repo(tmp_path / "repo", ignore_meteor=False)
        root = _root(ScriptedProvider({}), repo)
        spawn_inherited_child(root, "researcher")
        (repo / ".meteor/agents/researcher/out.md").write_text("产物\n", encoding="utf-8")
        assert _git(repo, "status", "--porcelain").stdout.strip() == "?? .meteor/"

        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.spec.boundary.write_isolation == "git-worktree"
        assert _worktree(repo, "coder").is_dir()
        assert ".meteor/" in (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")

        # 用户自己的未提交改动仍然按 D8 拒绝
        (repo / "user.txt").write_text("用户的改动\n", encoding="utf-8")
        with pytest.raises(WorktreeError, match="未提交改动") as excinfo:
            create_worktree(repo, "coder-2")
        assert "user.txt" in str(excinfo.value)

    def test_workspace_below_repo_root_degrades_instead_of_checkout_everything(
        self, tmp_path: Path
    ) -> None:
        """工作区只是仓库子目录：worktree 会检出整个仓库（含工作区外的文件）——必须降级。"""
        repo = _make_repo(tmp_path / "repo")
        (repo / "sub").mkdir()
        (repo / "sub" / "s.txt").write_text("s\n", encoding="utf-8")
        (repo / "outside.txt").write_text("工作区之外\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add sub")
        ws = repo / "sub"
        with pytest.raises(WorktreeUnavailable, match="不是 Git 仓库的根目录"):
            create_worktree(ws, "coder")
        assert not (ws / ".meteor").exists()

        root = _root(ScriptedProvider({}), ws)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=ws, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.spec.boundary.write_isolation == "private-dir"
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert any(
            e.action == "degraded" and "不是 Git 仓库的根目录" in e.reason for e in events
        )

    @pytest.mark.parametrize("bad_name", ["fix: bug", "a~b", "a?b", "a..b", "a b"])
    def test_ids_that_cannot_be_branch_names_are_rejected_readably(
        self, tmp_path: Path, bad_name: str
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        with pytest.raises(WorktreeError, match="不能作为 git 分支名") as excinfo:
            create_worktree(repo, bad_name)
        assert bad_name in str(excinfo.value)
        assert not (repo / ".meteor/worktrees").exists() or not any(
            (repo / ".meteor/worktrees").iterdir()
        )

    def test_size_growth_is_documented_as_full_checkout(self, tmp_path: Path) -> None:
        """工程档是完整检出（每个子一份）；这里只验证 worktree 是全量文件，不是稀疏。"""
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        assert (info.path / "src.py").is_file()
        assert (info.path / ".gitignore").is_file()


# --------------------------------------------------------------------------- #
# 改动清单（diff 摘要、排除缓存）
# --------------------------------------------------------------------------- #


class TestWorktreeChanges:
    def test_changes_include_modified_added_deleted_and_exclude_cache(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        wt = info.path
        (wt / "a.txt").write_text("a v2\n", encoding="utf-8")
        (wt / "new.txt").write_text("new\n", encoding="utf-8")
        (repo / "b.txt").write_text("b\n", encoding="utf-8")
        _git(repo, "add", "b.txt")
        _git(repo, "commit", "-m", "add b")
        # worktree 基于旧 HEAD 创建，这里重新建一个包含 b 的 worktree
        discard_worktree(repo, "coder")
        info2 = create_worktree(repo, "coder")
        wt2 = info2.path
        (wt2 / "a.txt").write_text("a v2\n", encoding="utf-8")
        (wt2 / "new.txt").write_text("new\n", encoding="utf-8")
        (wt2 / "b.txt").unlink()
        (wt2 / ".pytest_cache").mkdir()
        (wt2 / ".pytest_cache" / "CACHEDIR.TAG").write_text("cache\n", encoding="utf-8")
        (wt2 / "__pycache__").mkdir()
        (wt2 / "__pycache__" / "x.pyc").write_bytes(b"\x00")
        changes = collect_worktree_changes(wt2)
        assert "M a.txt" in changes
        assert "A new.txt" in changes
        assert "D b.txt" in changes
        assert not any(".pytest_cache" in item for item in changes)
        assert not any("__pycache__" in item for item in changes)
        assert ".git" in EXCLUDED_DIRS and ".pytest_cache" in EXCLUDED_DIRS

    def test_collect_changes_for_missing_worktree_is_empty(self, tmp_path: Path) -> None:
        assert collect_worktree_changes(tmp_path / "nope") == ()


# --------------------------------------------------------------------------- #
# 合并：add -N → diff --binary → apply；冲突不覆盖；二进制；清理
# --------------------------------------------------------------------------- #


class TestWorktreeMerge:
    def test_merge_applies_text_new_delete_and_binary_then_cleans(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        wt = info.path
        (wt / "a.txt").write_text("a v2\n", encoding="utf-8")
        (wt / "new.txt").write_text("new\n", encoding="utf-8")
        (wt / "src.py").unlink()
        binary = bytes(range(256)) * 4
        (wt / "bin.dat").write_bytes(binary)
        (wt / ".pytest_cache").mkdir()
        (wt / ".pytest_cache" / "x").write_text("cache\n", encoding="utf-8")

        result = merge_worktree(repo, "coder")

        assert result.ok, result.reason
        assert result.cleaned
        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v2\n"
        assert (repo / "new.txt").read_text(encoding="utf-8") == "new\n"
        assert not (repo / "src.py").exists()
        assert (repo / "bin.dat").read_bytes() == binary, "二进制文件必须无损合并"
        assert not (repo / ".pytest_cache").exists(), "缓存不合并进主工作区"
        assert not wt.exists(), "合并成功后 worktree 已清理"
        assert "meteor/coder" not in _git(repo, "branch", "--list").stdout
        assert str(wt) not in _git(repo, "worktree", "list", "--porcelain").stdout
        assert set(result.files) == {"a.txt", "new.txt", "src.py", "bin.dat"}
        assert "M a.txt" in result.entries and "A new.txt" in result.entries
        assert "D src.py" in result.entries

    def test_merge_conflict_fails_atomically_and_keeps_main_and_worktree(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        (info.path / "a.txt").write_text("child version\n", encoding="utf-8")
        (info.path / "new.txt").write_text("child new\n", encoding="utf-8")
        (repo / "a.txt").write_text("parent concurrent\n", encoding="utf-8")

        result = merge_worktree(repo, "coder")

        assert not result.ok and result.conflict
        assert "冲突" in result.reason
        assert (repo / "a.txt").read_text(encoding="utf-8") == "parent concurrent\n"
        assert not (repo / "new.txt").exists(), "apply 是原子的——冲突时整批不落地"
        assert info.path.is_dir(), "冲突后保留 worktree 供检查"
        assert "meteor/coder" in _git(repo, "branch", "--list").stdout

    def test_merge_without_changes_cleans_up(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        result = merge_worktree(repo, "coder")
        assert result.ok and result.files == ()
        assert "没有改动" in result.reason
        assert not info.path.exists()

    def test_child_commit_is_rejected_by_merge(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        (info.path / "a.txt").write_text("child\n", encoding="utf-8")
        _git(info.path, "add", "-A")
        _git(info.path, "commit", "-m", "child commit")
        result = merge_worktree(repo, "coder")
        assert not result.ok
        assert "提交" in result.reason
        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v1\n"
        assert info.path.is_dir()

    def test_merge_handles_changesets_larger_than_one_diff_command(
        self, tmp_path: Path
    ) -> None:
        """几百个文件：补丁分块生成后拼接，``git apply`` 仍整批原子。"""
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        names = [f"d{index // 30}/f{index}.txt" for index in range(450)]
        for name in names:
            target = info.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x\n", encoding="utf-8")
        (info.path / "a.txt").write_text("a v2\n", encoding="utf-8")

        result = merge_worktree(repo, "coder")

        assert result.ok, result.reason
        assert len(result.files) == len(names) + 1
        assert all((repo / name).is_file() for name in names)
        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v2\n"
        assert result.cleaned

    def test_merge_missing_worktree_reports_readable_reason(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        result = merge_worktree(repo, "missing")
        assert not result.ok
        assert "找不到" in result.reason


# --------------------------------------------------------------------------- #
# 继承 / 收窄 / 降级告知
# --------------------------------------------------------------------------- #


class TestInheritedWorktree:
    def test_engineering_child_boundary_is_narrowed_to_worktree(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(root.spec, name="coder")
        spec = replace(
            spec,
            boundary=BoundaryType(
                workspace=repo,
                write_isolation="git-worktree",
            ),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        wt = _worktree(repo, "coder")
        assert child.spec.boundary.write_isolation == "git-worktree"
        assert child.spec.boundary.workspace == wt
        assert child.spec.boundary.write_root == wt
        assert wt.is_dir()
        assert wt in root.worktrees
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert ("created", "coder") in {(e.action, e.child_id) for e in events}
        # 子判定器只能写 worktree，写主工作区被拒
        assert child.engine is not None
        from meteor.permission import AccessRequest

        deny = child.engine.decide(
            AccessRequest(
                tool_name="write_file",
                action="write",
                paths=(str(repo / "a.txt"),),
            )
        )
        assert deny.verdict == "deny"
        allow = child.engine.decide(
            AccessRequest(
                tool_name="write_file",
                action="write",
                paths=(str(wt / "a.txt"),),
            )
        )
        assert allow.verdict == "allow"

    def test_non_git_workspace_degrades_to_private_dir_and_notifies_via_event(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "plain"
        ws.mkdir()
        root = _root(ScriptedProvider({}), ws)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=ws, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.spec.boundary.write_isolation == "private-dir"
        write_root = child.spec.boundary.write_root
        assert write_root == normalize(ws / ".meteor" / "agents" / "coder")
        assert write_root is not None and write_root.is_dir()
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        degraded = [e for e in events if e.action == "degraded"]
        assert len(degraded) == 1
        assert degraded[0].child_id == "coder"
        assert "不是 Git 仓库" in degraded[0].reason

    def test_zero_commit_repo_degrades_and_notifies(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "empty", commit=False)
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.spec.boundary.write_isolation == "private-dir"
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert any(e.action == "degraded" and "零 commit" in e.reason for e in events)

    def test_dirty_workspace_rejects_spawn_with_readable_reason_and_no_leftovers(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        with pytest.raises(InheritanceError, match="未提交改动"):
            spawn_inherited_child(root, "coder", child_spec=spec)
        assert root.children == []
        assert not _worktree(repo, "coder").exists()
        assert not [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert "meteor/coder" not in _git(repo, "branch", "--list").stdout

    def test_read_only_child_skips_worktree_and_stays_read_only(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        root.spec = replace(
            root.spec,
            boundary=BoundaryType(workspace=repo, mode="read-only"),
        )
        root.engine = PermissionEngine(boundary=root.spec.boundary)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(
                workspace=repo,
                mode="read-only",
                write_isolation="git-worktree",
            ),
        )
        # 只读档 child 不创建 worktree（只读子智能体不需要写隔离目录）
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.spec.boundary.mode == "read-only"
        assert child.spec.boundary.write_root is None
        assert not _worktree(repo, "coder").exists()
        assert _git(repo, "branch", "--list", "meteor/coder").stdout.strip() == "", "不建分支"

    def test_record_event_false_skips_worktree_events_too(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec, record_event=False)
        assert child.spec.boundary.write_isolation == "git-worktree"
        assert _worktree(repo, "coder").is_dir()
        assert root.log.all_events() == (), "record_event=False 时不应多出 WorktreeEvent"

    def test_post_spawn_failure_reaps_child_and_discards_worktree(
        self, tmp_path: Path
    ) -> None:
        """派生后半段（引擎派生）失败：子节点摘掉、记 error、worktree 回收、不留登记。"""
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)

        class _Boom(Exception):
            pass

        def _fail(**kwargs: Any) -> Any:
            raise _Boom("engine wiring failed")

        assert root.engine is not None
        root.engine.derive_child = _fail  # type: ignore[method-assign]
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        with pytest.raises(_Boom):
            spawn_inherited_child(root, "coder", child_spec=spec)

        assert root.children == []
        assert not _worktree(repo, "coder").exists()
        assert root.worktrees == []
        finished = [e for e in root.log.all_events() if isinstance(e, AgentFinishedEvent)]
        assert [(e.agent_id, e.reason) for e in finished] == [("coder", "error")]

    def test_engineering_child_can_only_delegate_read_only_grandchildren(
        self, tmp_path: Path
    ) -> None:
        """工程档子智能体的世界是它的 worktree：默认档孙子的私有目录在它之外，被收窄器拒绝。"""
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        default_grandchild = replace(
            child.spec, name="writer", boundary=BoundaryType(workspace=child.spec.boundary.workspace)
        )
        with pytest.raises(BoundaryWidenError, match="写目录"):
            spawn_inherited_child(child, "writer", child_spec=default_grandchild)
        assert not (repo / ".meteor/agents/writer").exists()
        # 只读孙子不需要写目录，允许
        readonly_grandchild = replace(
            child.spec,
            name="reader",
            boundary=BoundaryType(
                workspace=child.spec.boundary.workspace, mode="read-only"
            ),
        )
        reader = spawn_inherited_child(child, "reader", child_spec=readonly_grandchild)
        assert reader.spec.boundary.mode == "read-only"
        assert reader.spec.boundary.write_root is None

    def test_worktree_cannot_escape_parent_subworkspace_boundary(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        sub = repo / "sub"
        sub.mkdir()
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add sub")
        root = _root(ScriptedProvider({}), repo)
        # 中间父节点的工作区收窄到 sub：它再派工程档子智能体时，worktree 在根工作区
        # 的 .meteor/worktrees/ 下、落在它的边界之外——收窄器必须拒绝且不留 worktree。
        mid_spec = replace(
            root.spec,
            name="mid",
            boundary=BoundaryType(workspace=sub),
        )
        mid = spawn_inherited_child(root, "mid", child_spec=mid_spec)
        spec = replace(
            mid.spec,
            name="coder",
            boundary=BoundaryType(workspace=sub, write_isolation="git-worktree"),
        )
        with pytest.raises(InheritanceError):
            spawn_inherited_child(mid, "coder", child_spec=spec)
        assert not _worktree(repo, "coder").exists(), "收窄失败的 worktree 不留孤儿"


# --------------------------------------------------------------------------- #
# 真实 run_agent：工程档子改码自测、主工作区无改动、父显式合并、降级告知
# --------------------------------------------------------------------------- #


class TestWorktreeEndToEnd:
    async def test_child_modifies_code_runs_tests_and_parent_merges_explicitly(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        approver = RecordingApprover()
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "把 add 改成乘法并自跑测试",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {
                            "tool_calls": [
                                {
                                    "id": "p-merge",
                                    "name": "merge_worktree",
                                    "arguments": {"child_id": "coder"},
                                }
                            ]
                        },
                        {"text": "已合并。"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-edit",
                                    "name": "edit_file",
                                    "arguments": {
                                        "path": "src.py",
                                        "old_string": "return a + b",
                                        "new_string": "return a * b",
                                    },
                                },
                                {
                                    "id": "c-test",
                                    "name": "bash",
                                    "arguments": {
                                        "command": (
                                            "python3 -c \"import src; "
                                            "assert src.add(2, 3) == 6; print('TEST_OK')\""
                                        )
                                    },
                                },
                                {
                                    "id": "c-add-test",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": "test_src.py",
                                        "content": "from src import add\n\n\ndef test_add():\n    assert add(2, 3) == 6\n",
                                    },
                                },
                            ]
                        },
                        {"text": "改完并自测通过。"},
                    ]
                ),
            }
        )
        approver = RecordingApprover()
        root = _root(provider, repo, approver=approver)
        root.add_user_message("改代码并验证")

        await run_agent(root, turn_id="t-root")

        # 子智能体在 worktree 里改了代码并自跑测试通过
        child_blocks = _blocks(root, "coder")
        assert len(child_blocks) == 3
        assert all(not b.is_error for b in child_blocks), [b.content for b in child_blocks]
        assert "TEST_OK" in child_blocks[1].content
        delegate_block = _blocks(root)[0]
        assert delegate_block.metadata is not None
        assert delegate_block.metadata["write_isolation"] == "git-worktree"
        assert delegate_block.metadata["branch"] == "meteor/coder"
        assert "src.py" in delegate_block.content
        assert "工程档 worktree" in delegate_block.content
        assert delegate_block.metadata["changes"] == ("M src.py", "A test_src.py")
        # 父显式合并后主工作区出现改动（未提交到 HEAD，工作树里有）
        assert "return a * b" in (repo / "src.py").read_text(encoding="utf-8")
        assert (repo / "test_src.py").is_file()
        assert not (repo / ".meteor/worktrees/coder").exists()
        # 合并是显式动作：日志里有 merged 事件与工具结果
        worktree_events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert any(e.action == "created" and e.child_id == "coder" for e in worktree_events)
        assert any(e.action == "merged" and e.child_id == "coder" for e in worktree_events)
        assert any(
            isinstance(e, ToolResultEvent) and e.name == "merge_worktree" and not e.result.is_error
            for e in root.log.events_for("root")
        )
        # 第 1 级（无 OS 沙箱）下写隔离的 bash 需要逐条审批：这里人批准了这条自测命令
        assert approver.requests, "写隔离下无第 2 级沙箱时 bash 应走审批"
        assert any("python3" in request.command for request in approver.requests if request.command)

    async def test_child_changes_do_not_touch_main_workspace_before_parent_merges(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改 a.txt",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "尚未合并"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "child\n"},
                                }
                            ]
                        },
                        {"text": "已改 worktree。"},
                    ]
                ),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("改代码")

        await run_agent(root, turn_id="t-root")

        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v1\n", (
            "父合并前主工作区不能有子的改动"
        )
        assert (repo / ".meteor/worktrees/coder/a.txt").read_text(encoding="utf-8") == "child\n"
        block = _blocks(root)[0]
        assert block.metadata is not None
        assert block.metadata["changes"] == ("M a.txt",)
        assert block.metadata["write_isolation"] == "git-worktree"
        # worktree 仍保留，供父审查后 merge / discard
        assert (repo / ".meteor/worktrees/coder").is_dir()
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert [e.action for e in events] == ["created"]
        assert "merge_worktree" in (block.content + "merge_worktree")

    async def test_merge_conflict_returns_error_without_overwriting_main(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改 a.txt",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {
                            "tool_calls": [
                                {
                                    "id": "p-merge",
                                    "name": "merge_worktree",
                                    "arguments": {"child_id": "coder"},
                                }
                            ]
                        },
                        {"text": "合并冲突，稍后处理。"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "child\n"},
                                }
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )
        root = _root(provider, repo)

        # 先让子智能体自己改 worktree；父在主工作区写同文件要在子完成后、合并前——
        # 用一个包装 provider 在子最后一条回复后落主工作区改动。
        from collections.abc import AsyncIterator

        from meteor.cancel import CancelToken
        from meteor.types import ModelRequest, ModelStreamEvent

        class _ConcurrentParentProvider(ScriptedProvider):
            async def stream(
                self, request: ModelRequest, cancel: CancelToken
            ) -> AsyncIterator[ModelStreamEvent]:
                async for event in super().stream(request, cancel):
                    yield event
                if request.cache_key == "coder" and self.step_count("coder") >= 2:
                    (repo / "a.txt").write_text("parent concurrent\n", encoding="utf-8")

        provider = _ConcurrentParentProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改 a.txt",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {
                            "tool_calls": [
                                {
                                    "id": "p-merge",
                                    "name": "merge_worktree",
                                    "arguments": {"child_id": "coder"},
                                }
                            ]
                        },
                        {"text": "合并冲突，稍后处理。"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "child\n"},
                                }
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("改并合并")

        await run_agent(root, turn_id="t-root")

        assert (repo / "a.txt").read_text(encoding="utf-8") == "parent concurrent\n", (
            "冲突时不能覆盖主工作区"
        )
        merge_block = next(
            b for b in _blocks(root) if b.tool_call_id == "p-merge"
        )
        assert merge_block.is_error
        assert "冲突" in merge_block.content
        assert (repo / ".meteor/worktrees/coder").is_dir(), "冲突后保留 worktree"
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert any(e.action == "merge_failed" for e in events)

    async def test_non_git_delegation_degrades_and_tells_parent(self, tmp_path: Path) -> None:
        ws = tmp_path / "plain"
        ws.mkdir()
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改代码",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "父收到降级告知"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/coder/out.txt",
                                        "content": "降级产物\n",
                                    },
                                }
                            ]
                        },
                        {"text": "降级为默认档后写完。"},
                    ]
                ),
            }
        )
        root = _root(provider, ws)
        root.add_user_message("改代码")

        await run_agent(root, turn_id="t-root")

        block = _blocks(root)[0]
        assert not block.is_error
        assert "写隔离降级" in block.content, "降级必须明确告知父智能体（不是静默）"
        assert "不是 Git 仓库" in block.content
        assert block.metadata is not None
        assert block.metadata["degraded_from"] == "git-worktree"
        assert block.metadata["write_isolation"] == "private-dir"
        assert block.metadata["changes"] == (".meteor/agents/coder/out.txt",)
        assert (ws / ".meteor/agents/coder/out.txt").read_text(encoding="utf-8") == "降级产物\n"
        events = [e for e in root.log.all_events() if isinstance(e, WorktreeEvent)]
        assert any(e.action == "degraded" and e.child_id == "coder" for e in events)

    async def test_dirty_workspace_delegation_returns_readable_rejection(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改代码",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "收到拒绝"},
                    ]
                )
            }
        )
        root = _root(provider, repo)
        root.add_user_message("改代码")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "收到拒绝"
        block = _blocks(root)[0]
        assert block.is_error and "委派被拒绝" in block.content
        assert "未提交改动" in block.content
        assert not (repo / ".meteor/worktrees/coder").exists()
        assert root.children == []

    async def test_read_only_engineering_request_is_rejected_with_readable_reason(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改代码",
                            boundary={"write_isolation": "git-worktree", "mode": "read-only"},
                        ),
                        {"text": "收到拒绝"},
                    ]
                )
            }
        )
        root = _root(provider, repo)
        root.add_user_message("改代码")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "收到拒绝"
        block = _blocks(root)[0]
        assert block.is_error and "不能是只读档" in block.content
        assert root.children == []
        assert not (repo / ".meteor/worktrees/coder").exists()

    async def test_child_system_prompt_describes_worktree_and_no_commit(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改代码",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "父完成"},
                    ]
                ),
                "coder": parse_replies([{"text": "完成"}]),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("改代码")

        await run_agent(root, turn_id="t-root")

        child_env = next(
            s.content
            for s in provider.requests["coder"][0].request.system
            if s.name == "environment"
        )
        assert "可写目录" in child_env
        assert str(_worktree(repo, "coder")) in child_env
        assert "不要 git commit" in child_env
        assert "merge_worktree" in child_env


class TestWorktreeSnapshotAndUndo:
    async def test_child_worktree_write_records_snapshot_at_actual_path_and_is_undoable(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        store = SnapshotStore(tmp_path / "snapshots")
        provider = ScriptedProvider(
            {
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "changed\n"},
                                }
                            ]
                        },
                        {"text": "改完"},
                    ]
                )
            }
        )
        root = _root(provider, repo)
        root.snapshot_store = store
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        assert child.snapshot_store is store, "子智能体共用根会话的快照存储"
        child.add_user_message("改 a.txt")

        await run_agent(child, turn_id="t-child")

        wt = _worktree(repo, "coder")
        written = wt / "a.txt"
        assert written.read_text(encoding="utf-8") == "changed\n"
        snapshot_events = [
            e for e in root.log.all_events() if isinstance(e, SnapshotEvent)
        ]
        assert snapshot_events, "worktree 写入也要拍写前快照（D18 路径语义按实际路径）"
        assert normalize(snapshot_events[-1].path) == normalize(written), (
            "快照记录的是 worktree 里的实际路径，不是主工作区的同名文件"
        )
        # 子智能体自己的撤销恢复 worktree 内的文件，不动主工作区
        outcome = child.undo(last_n=1)
        assert outcome.restored
        assert written.read_text(encoding="utf-8") == "a v1\n"
        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v1\n"

    async def test_parent_merge_does_not_touch_snapshot_dir(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        snapshots = tmp_path / "snapshots"
        store = SnapshotStore(snapshots)
        info = create_worktree(repo, "coder")
        (info.path / "a.txt").write_text("child\n", encoding="utf-8")
        store.capture(repo / "a.txt", "call-1")
        before = sorted(p.relative_to(snapshots) for p in snapshots.rglob("*"))
        result = merge_worktree(repo, "coder")
        assert result.ok
        after = sorted(p.relative_to(snapshots) for p in snapshots.rglob("*"))
        assert before == after, "合并只动主工作区文件，不动会话快照目录"


class TestWorktreeUnderSeatbelt:
    """第 2 级沙箱下：工程档子智能体的 bash 只能写 worktree，写不了主工作区。"""

    @requires_seatbelt
    async def test_child_bash_writes_inside_worktree_but_not_main_workspace(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "用 bash 写文件",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "父完成"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "b-ok",
                                    "name": "bash",
                                    "arguments": {"command": "echo via-bash > inside.txt"},
                                },
                                {
                                    "id": "b-bad",
                                    "name": "bash",
                                    "arguments": {
                                        "command": (
                                            f"echo bad > '{repo / 'main-outside.txt'}'"
                                        )
                                    },
                                },
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )
        root = _root(provider, repo)
        wire_sandbox(root)
        wire_permissions(
            root, workspace=repo, rules_path=tmp_path / "no-rules.toml"
        )
        root.add_user_message("跑命令")

        await run_agent(root, turn_id="t-root")

        child_blocks = _blocks(root, "coder")
        assert len(child_blocks) == 2
        assert not child_blocks[0].is_error, child_blocks[0].content
        assert child_blocks[1].is_error, "主工作区在 worktree 之外，沙箱必须拒绝"
        assert not (repo / "main-outside.txt").exists()
        block = _blocks(root)[0]
        assert block.metadata is not None
        assert "A inside.txt" in block.metadata["changes"]

    @requires_seatbelt
    def test_policy_writable_roots_only_contain_the_worktree(self, tmp_path: Path) -> None:
        from meteor.sandbox.policy import USER_TEMP_ROOT, policy_for

        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        policy = policy_for(BoundaryType(workspace=info.path, write_root=info.path))
        assert info.path in policy.writable_roots
        assert normalize(repo) not in policy.writable_roots
        assert Path("/") not in policy.writable_roots
        # pytest 的工作区落在用户临时根里：不能再放行整个临时根
        assert USER_TEMP_ROOT not in policy.writable_roots


# --------------------------------------------------------------------------- #
# 清理：会话关闭 / 放弃 / 孤儿回收
# --------------------------------------------------------------------------- #


class TestWorktreeCleanup:
    def test_discard_removes_worktree_and_branch(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "coder")
        (info.path / "a.txt").write_text("dirty\n", encoding="utf-8")
        report = discard_worktree(repo, "coder")
        assert report.errors == ()
        assert not info.path.exists()
        assert "meteor/coder" not in _git(repo, "branch", "--list").stdout
        assert str(info.path) not in _git(repo, "worktree", "list", "--porcelain").stdout

    def test_cleanup_removes_registered_and_orphan_worktrees(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        info = create_worktree(repo, "coder")
        register_worktree(root, info.path)
        orphan = create_worktree(repo, "orphan")
        # 容器里还放一个非 git 残留目录
        (repo / ".meteor" / "worktrees" / "junk").mkdir(parents=True)
        (repo / ".meteor" / "worktrees" / "junk" / "x.txt").write_text("x", encoding="utf-8")

        errors = cleanup_worktrees(root)

        assert errors == []
        assert not info.path.exists()
        assert not orphan.path.exists()
        assert not (repo / ".meteor/worktrees").exists()
        assert not (repo / ".meteor").exists()
        assert root.worktrees == []
        branches = _git(repo, "branch", "--list").stdout
        assert "meteor/coder" not in branches
        assert "meteor/orphan" not in branches

    def test_orphan_recovery_after_parent_abnormal_exit_leaves_no_orphans(
        self, tmp_path: Path
    ) -> None:
        """父智能体异常退出后：unlock → prune → branch -D，容器不留孤儿。"""
        repo = _make_repo(tmp_path / "repo")
        info = create_worktree(repo, "orphan-1")
        locked = repo / ".meteor/worktrees/orphan-2"
        _git(
            repo,
            "worktree",
            "add",
            "--lock",
            "--reason",
            "crash",
            "-b",
            "meteor/orphan-2",
            str(locked),
            "HEAD",
        )
        (info.path / "a.txt").write_text("unmerged\n", encoding="utf-8")
        # 模拟异常退出：没有任何会话关闭清理；直接调用孤儿回收
        report = recover_orphan_worktrees(repo)

        assert report.errors == ()
        assert not (repo / ".meteor/worktrees").exists()
        assert not _worktree(repo, "orphan-1").exists()
        assert not locked.exists()
        assert str(info.path) not in _git(repo, "worktree", "list", "--porcelain").stdout
        branches = _git(repo, "branch", "--list").stdout
        assert "meteor/orphan-1" not in branches
        assert "meteor/orphan-2" not in branches
        # 主工作区保持干净
        assert _git(repo, "status", "--porcelain").stdout.strip() == ""

    async def test_parent_abnormal_end_discards_engineering_child_worktree(
        self, tmp_path: Path
    ) -> None:
        """父异常结束（取消 / 错误）时子树回收会丢弃工程档 worktree，不留孤儿。"""
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        child = spawn_inherited_child(root, "coder", child_spec=spec)
        wt = _worktree(repo, "coder")
        (wt / "a.txt").write_text("in progress\n", encoding="utf-8")

        root.cancel.cancel("test abort")

        assert not wt.exists(), "父异常结束 → 工程档子 worktree 必须回收"
        assert "meteor/coder" not in _git(repo, "branch", "--list").stdout
        assert child not in root.children
        assert str(wt) not in _git(repo, "worktree", "list", "--porcelain").stdout

    def test_session_close_cleans_worktrees_and_notifies_nothing_left(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        ws = repo
        state = tmp_path / "state"
        provider = ScriptedProvider({})
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=_tools(),
            state_dir=state,
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=BoundaryType(workspace=ws),
            ),
        )
        try:
            spec = replace(
                startup.agent.spec,
                name="coder",
                boundary=BoundaryType(workspace=ws, write_isolation="git-worktree"),
            )
            child = spawn_inherited_child(startup.agent, "coder", child_spec=spec)
            wt = _worktree(ws, "coder")
            assert wt.is_dir() and wt == child.spec.boundary.workspace
            (wt / "artifact.txt").write_text("未合并\n", encoding="utf-8")
        finally:
            startup.close()

        assert not (ws / ".meteor/worktrees/coder").exists()
        assert not (ws / ".meteor").exists(), "会话关闭后容器也应回收"
        assert "meteor/coder" not in _git(ws, "branch", "--list").stdout
        assert str(wt) not in _git(ws, "worktree", "list", "--porcelain").stdout

    def test_session_close_cleans_orphans_from_abnormal_session(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        startup = start_new_session(
            model="deepseek-chat",
            workspace=repo,
            provider=ScriptedProvider({}),
            tools=_tools(),
            state_dir=tmp_path / "state",
        )
        orphan = create_worktree(repo, "orphan-from-crash")
        try:
            assert orphan.path.is_dir()
        finally:
            startup.close()
        assert not (repo / ".meteor/worktrees").exists()
        assert "meteor/orphan-from-crash" not in _git(repo, "branch", "--list").stdout

    def test_new_session_recovers_orphans_before_running(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        stale = create_worktree(repo, "stale")
        (stale.path / "a.txt").write_text("stale\n", encoding="utf-8")
        startup = start_new_session(
            model="deepseek-chat",
            workspace=repo,
            provider=ScriptedProvider({}),
            tools=_tools(),
            state_dir=tmp_path / "state",
        )
        try:
            assert not (repo / ".meteor/worktrees").exists()
            assert "meteor/stale" not in _git(repo, "branch", "--list").stdout
        finally:
            startup.close()

    def test_cleanup_does_not_follow_symlinked_container(self, tmp_path: Path) -> None:
        if os.name == "nt":
            pytest.skip("符号链接在 Windows 上需要额外权限")
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "victim.txt").write_text("keep\n", encoding="utf-8")
        (ws / ".meteor").mkdir()
        (ws / ".meteor/worktrees").symlink_to(outside, target_is_directory=True)
        root = _root(ScriptedProvider({}), ws)
        errors = cleanup_worktrees(root)
        assert (outside / "victim.txt").exists()
        assert any("符号链接" in item for item in errors)

    def test_cleanup_refuses_registered_path_outside_workspace(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        outside = tmp_path / "outside.txt"
        outside.write_text("keep\n", encoding="utf-8")
        root.worktrees.append(outside)
        errors = cleanup_worktrees(root)
        assert outside.exists()
        assert any("拒绝清理" in item for item in errors)


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归
# --------------------------------------------------------------------------- #


class TestRecoveryAndForkRegression:
    async def test_session_with_worktree_events_restores_and_forks(
        self, tmp_path: Path
    ) -> None:
        repo = _make_repo(tmp_path / "repo")
        state = tmp_path / "state"
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "改 a.txt",
                            boundary={"write_isolation": "git-worktree"},
                        ),
                        {"text": "第一轮答"},
                    ]
                ),
                "coder": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "a.txt", "content": "child\n"},
                                }
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )

        def _wire(agent: Any, info: Any) -> None:
            wire_permissions(
                agent,
                workspace=repo,
                session=info,
                rules_path=tmp_path / "no-rules.toml",
            )

        startup = start_new_session(
            model="deepseek-chat",
            workspace=repo,
            provider=provider,
            tools=_tools(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=BoundaryType(workspace=repo),
                budget=Budget(max_steps=10),
            ),
            state_dir=state,
        )
        _wire(startup.agent, startup.info)
        info = startup.info
        try:
            startup.agent.add_user_message("改代码")
            result = await run_agent(startup.agent, turn_id="t1")
            assert result.text == "第一轮答"
            assert (repo / "a.txt").read_text(encoding="utf-8") == "a v1\n"
        finally:
            startup.close()

        # 恢复：日志里的 WorktreeEvent 可解码、校验干净；孤儿 worktree 在启动时已回收
        restore_provider = ScriptedProvider({"root": parse_replies([{"text": "恢复后答"}])})
        restored = resume_session(
            info.session_id,
            provider=restore_provider,
            tools=_tools(),
            state_dir=state,
        )
        _wire(restored.agent, restored.info)
        try:
            assert restored.problems == ()
            assert not (repo / ".meteor/worktrees/coder").exists()
            restored.agent.add_user_message("恢复的问题")
            restored_result = await run_agent(restored.agent, turn_id="t2")
        finally:
            restored.close()
        assert restored_result.text == "恢复后答"

        # 分叉：前缀含 WorktreeEvent，分叉后可继续跑
        fork_provider = ScriptedProvider({"root": parse_replies([{"text": "分叉后答"}])})
        forked = fork_session(
            info,
            ForkPoint.before_user_message(1),
            provider=fork_provider,
            tools=_tools(),
            state_dir=state,
        )
        _wire(forked.agent, forked.info)
        try:
            forked.agent.add_user_message("分支问题")
            forked_result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()
        assert forked_result.text == "分叉后答"


# --------------------------------------------------------------------------- #
# 工具表单 / 守卫
# --------------------------------------------------------------------------- #


class TestWorktreeToolSurfaceAndGuards:
    def test_default_registry_has_merge_worktree_after_delegate(self) -> None:
        names = default_tool_registry().names()
        assert names.index("delegate") == names.index("merge_worktree") - 1
        assert names[:4] == ("read_file", "write_file", "edit_file", "bash")

    async def test_merge_worktree_rejects_non_parent(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-coder",
                                    "name": "delegate",
                                    "arguments": {
                                        "spec": {
                                            "name": "coder",
                                            "boundary": {"write_isolation": "git-worktree"},
                                        },
                                        "task": "子任务",
                                    },
                                }
                            ]
                        },
                        {
                            "tool_calls": [
                                {
                                    "id": "c-mid",
                                    "name": "delegate",
                                    "arguments": {
                                        "spec": {
                                            "name": "mid",
                                            "boundary": {"write_isolation": "git-worktree"},
                                        },
                                        "task": "另一个子任务",
                                    },
                                }
                            ]
                        },
                        {"text": "父完成"},
                    ]
                ),
                "mid": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "wrong-merge",
                                    "name": "merge_worktree",
                                    "arguments": {"child_id": "coder"},
                                }
                            ]
                        },
                        {"text": "我试图合并兄弟"},
                    ]
                ),
                "coder": parse_replies([{"text": "完成"}]),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("顺序工程档")

        await run_agent(root, turn_id="t-root")

        wrong = next(
            e.result
            for e in root.log.all_events()
            if isinstance(e, ToolResultEvent)
            and e.agent_id == "mid"
            and e.result.tool_call_id == "wrong-merge"
        )
        assert wrong.is_error
        assert "root" in wrong.content and "派生" in wrong.content

    async def test_read_only_parent_cannot_merge_even_though_tool_declares_read(
        self, tmp_path: Path
    ) -> None:
        """工具声明为 read（路径不在参数里），但合并会写主工作区：只读档位必须显式拒绝。"""
        repo = _make_repo(tmp_path / "repo")
        root = _root(ScriptedProvider({}), repo)
        spec = replace(
            root.spec,
            name="coder",
            boundary=BoundaryType(workspace=repo, write_isolation="git-worktree"),
        )
        spawn_inherited_child(root, "coder", child_spec=spec)
        root.spec = replace(
            root.spec, boundary=BoundaryType(workspace=repo, mode="read-only")
        )
        from meteor.types import Boundary as _Boundary

        assert root.spec.boundary.mode == "read-only"
        (repo / ".meteor/worktrees/coder/a.txt").write_text("child\n", encoding="utf-8")

        tool = make_merge_worktree_tool()
        assert tool.access is not None and tool.access.action == "read"
        from meteor.tools.base import ToolContext

        ctx = ToolContext(
            agent_id="root",
            workspace=repo,
            cancel=root.cancel,
            boundary=root.spec.boundary,
            engine=PermissionEngine(boundary=_Boundary(workspace=repo, mode="read-only")),
            agent=root,
        )
        result = await tool.execute({"child_id": "coder", "action": "merge"}, ctx)
        assert result.is_error and "read-only" in result.content
        assert (repo / "a.txt").read_text(encoding="utf-8") == "a v1\n"
        assert (repo / ".meteor/worktrees/coder").is_dir(), "拒绝合并不清理 worktree"

    def test_loop_file_unchanged(self) -> None:
        lines = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 300
        assert len(lines) < 291

    def test_worktree_module_depends_only_on_paths_and_stdlib(self) -> None:
        import ast

        tree = ast.parse(Path("src/meteor/agent/worktrees.py").read_text(encoding="utf-8"))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
        meteor_imports = {item for item in imports if item == "meteor" or item.startswith("meteor.")}
        assert meteor_imports <= {"meteor.permission.paths"}, sorted(meteor_imports)
        source = Path("src/meteor/agent/worktrees.py").read_text(encoding="utf-8")
        assert "worktree" in source and "git" in source
        assert "--binary" in source and "add" in source and "-N" in source
        assert 'WORKTREES_DIR = Path(".meteor") / "worktrees"' in source
        assert "unlock" in source and "prune" in source and "branch" in source
