"""M7 深入审查（结项后的第二轮）的回归用例——**只装这一轮新发现的**。

每一条都对应一次真实修复；它们守住的是"写原语不能被判定之后的路径替换骗出边界"这类
跨模块的性质，单看任何一个模块的测试都看不出来。

* **写原语的 TOCTOU**：判定器检查的是 ``normalize()`` 解析后的真实路径，写原语却要
  经过目录链——判定时是真实目录、写入时换成符号链接，``mkdir`` / ``mkstemp`` 会跟着
  链接写到 ``write_root`` 与宪法层之外。第 2 级沙箱拦不住（写原语跑在 harness 进程里）。
  修复：逐级 ``O_NOFOLLOW`` 打开目录链，在 ``dir_fd`` 上创建 / 替换。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import threading
from dataclasses import replace
from collections.abc import Awaitable, Coroutine
from pathlib import Path
from typing import Any, TypeVar, cast

import pytest

from meteor.cancel import CancelToken
from meteor.tools import ToolContext, make_edit_file_tool, make_write_file_tool
from meteor.types import Boundary


# ---- 本文件自带的最小夹具（不从别的测试模块导入） ----

_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=_GIT_ENV, capture_output=True, text=True
    )


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / "a.txt").write_text("a v1\n", encoding="utf-8")
    (path / "src.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (path / ".gitignore").write_text(".meteor/\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    return path


class RecordingApprover:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[Any] = []

    async def ask(self, request: Any) -> Any:
        from meteor.permission.approval import ApprovalResponse

        self.requests.append(request)
        targets = request.targets if self.approve else ()
        return ApprovalResponse(self.approve, targets, "recording")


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


def _root(provider: Any, workspace: Path, *, approver: Any | None = None) -> AgentHandle:
    root = build_agent(
        provider,
        agent_id="root",
        workspace=workspace,
        max_steps=12,
        max_depth=3,
        tools=create_builtin_registry(
            extra_tools=(make_delegate_tool(), make_merge_worktree_tool())
        ),
    )
    root.spec = replace(
        root.spec, boundary=Boundary(workspace=workspace, mode="workspace-write")
    )
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    if approver is not None:
        root.approver = approver
    return root


_COUNT_LINES: dict[str, Any] = {
    "name": "count_lines",
    "description": "统计一个文件的行数",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string", "minLength": 1}},
        "required": ["path"],
        "additionalProperties": False,
    },
    "command": "wc -l {{path}}",
}


def _l2_root(workspace: Path) -> AgentHandle:
    return build_agent(
        ScriptedProvider({}), agent_id="root", workspace=workspace, tools=default_tool_registry()
    )


def _l2_register(agent: AgentHandle, **overrides: Any) -> Any:
    payload = {**_COUNT_LINES, **overrides}
    return register_self_built(
        agent,
        name=str(payload["name"]),
        description=str(payload["description"]),
        parameters=dict(payload["parameters"]),
        command=str(payload["command"]),
    )


def _l2_ctx(agent: AgentHandle) -> ToolContext:
    return ToolContext(
        agent_id=agent.id,
        workspace=agent.spec.boundary.workspace,
        cancel=CancelToken(),
        boundary=agent.spec.boundary,
        engine=agent.engine,
        approver=getattr(agent, "approver", None),
        record=agent.record,
        snapshot_store=getattr(agent, "snapshot_store", None),
        agent=agent,
    )


async def _l2_call(agent: AgentHandle, name: str, args: dict[str, Any]) -> Any:
    from meteor.types import ToolCallBlock

    return await execute_tool_call(
        ToolCallBlock(id="c1", name=name, arguments_raw=json.dumps(args)),
        agent.tools,
        _l2_ctx(agent),
    )


def _ctx(workspace: Path, resolved: tuple[Path, ...]) -> ToolContext:
    """判定已接线的上下文：``resolved_paths`` 就是判定检查过的真实路径。"""
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=CancelToken(),
        boundary=Boundary(workspace=workspace),
        resolved_paths=tuple(str(path) for path in resolved),
    )


def _symlink_dir(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - 平台差异
        pytest.skip(f"符号链接不可用：{exc}")


class TestWritePrimitivesRefuseSwappedDirectories:
    """判定之后目录链被换成符号链接 → 写原语必须拒绝，而不是跟着链接写出去。"""

    def test_write_file_refuses_when_judged_dir_is_now_a_symlink(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        judged_dir = workspace / ".meteor" / "agents" / "kid" / "sub"
        judged_dir.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        target = judged_dir / "new.txt"

        # 判定已通过（resolved_paths 就是它检查过的路径）；之后 sub 被换成指向外部的链接。
        judged_dir.rmdir()
        _symlink_dir(judged_dir, outside)

        result = _run(make_write_file_tool().execute(
            {"path": "sub/new.txt", "content": "payload"},
            _ctx(workspace, (target,)),
        ))
        assert result.is_error is True
        assert "拒绝写入" in result.content and "符号链接" in result.content
        assert not (outside / "new.txt").exists(), "写入不能落到链接指向的目录"
        assert result.metadata is not None and result.metadata["path_swapped"] is True

    def test_write_file_refuses_when_an_ancestor_is_now_a_symlink(self, tmp_path: Path) -> None:
        """不只是最后一级：更上层的目录被换掉同样要停。"""
        workspace = tmp_path / "ws"
        agents = workspace / ".meteor" / "agents"
        agents.mkdir(parents=True)
        outside = tmp_path / "outside"
        (outside / "kid").mkdir(parents=True)
        target = agents / "kid" / "deeper" / "file.txt"

        shutil.rmtree(agents)
        _symlink_dir(agents, outside)

        result = _run(make_write_file_tool().execute(
            {"path": ".meteor/agents/kid/deeper/file.txt", "content": "x"},
            _ctx(workspace, (target,)),
        ))
        assert result.is_error is True and "拒绝写入" in result.content
        assert not (outside / "kid").exists() or not any((outside / "kid").iterdir()), (
            "mkdir 也不能跟着链接在边界外建目录"
        )

    def test_edit_file_refuses_when_judged_dir_is_now_a_symlink(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        judged_dir = workspace / "work"
        judged_dir.mkdir(parents=True)
        (judged_dir / "doc.txt").write_text("old body\n", encoding="utf-8")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "doc.txt").write_text("old body\n", encoding="utf-8")
        target = judged_dir / "doc.txt"

        shutil.rmtree(judged_dir)
        _symlink_dir(judged_dir, outside)

        result = _run(make_edit_file_tool().execute(
            {"path": "work/doc.txt", "old_string": "old", "new_string": "NEW"},
            _ctx(workspace, (target,)),
        ))
        assert result.is_error is True and "拒绝编辑" in result.content
        assert (outside / "doc.txt").read_text(encoding="utf-8") == "old body\n"

    def test_normal_write_through_judged_path_still_creates_parents(self, tmp_path: Path) -> None:
        """不跟随链接不能误伤正常写入：多级不存在的目录照常逐级创建。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        target = workspace / "a" / "b" / "c.txt"
        result = _run(make_write_file_tool().execute(
            {"path": "a/b/c.txt", "content": "hello"}, _ctx(workspace, (target,))
        ))
        assert result.is_error is False
        assert target.read_text(encoding="utf-8") == "hello"
        assert sorted(p.name for p in (workspace / "a").iterdir()) == ["b"], "临时文件不能残留"

    def test_judged_leaf_symlink_is_resolved_before_write_so_write_is_safe(
        self, tmp_path: Path
    ) -> None:
        """判定时目录链里有链接，``normalize()`` 已把它解析成真实路径——写的是真实路径。"""
        workspace = tmp_path / "ws"
        real_dir = workspace / "real"
        real_dir.mkdir(parents=True)
        link = workspace / "alias"
        _symlink_dir(link, real_dir)
        real_target = real_dir / "f.txt"

        result = _run(make_write_file_tool().execute(
            {"path": "alias/f.txt", "content": "via real path"}, _ctx(workspace, (real_target,))
        ))
        assert result.is_error is False
        assert real_target.read_text(encoding="utf-8") == "via real path"


T = TypeVar("T")


def _run(coro: Awaitable[T]) -> T:
    import asyncio

    return asyncio.run(cast("Coroutine[Any, Any, T]", coro))


# --------------------------------------------------------------------------- #
# 写隔离（工程档 git worktree / 默认档私有目录）
# --------------------------------------------------------------------------- #

from meteor.agent.delegate import make_delegate_tool  # noqa: E402
from meteor.agent.handle import AgentHandle  # noqa: E402
from meteor.agent.loop import run_agent  # noqa: E402
from meteor.agent.private_dirs import prepare_private_dir, scan_private_dir  # noqa: E402
from meteor.agent.worktree_tool import make_merge_worktree_tool  # noqa: E402
from meteor.agent.worktrees import (  # noqa: E402
    WorktreeError,
    WorktreeUnavailable,
    create_worktree,
    merge_worktree,
)
from meteor.permission import PermissionEngine  # noqa: E402
from meteor.permission.boundary import BoundaryWidenError  # noqa: E402
from meteor.testing.script import parse_replies  # noqa: E402
from meteor.testing.scripted import ScriptedProvider  # noqa: E402
from meteor.testing.tree_harness import build_agent  # noqa: E402
from meteor.tools.snapshot import SnapshotStore  # noqa: E402
from meteor.tools import create_builtin_registry  # noqa: E402
from meteor.types import ToolResultEvent  # noqa: E402


def _child_replies(*calls: dict[str, Any], text: str = "done") -> list[Any]:
    return parse_replies([{"tool_calls": list(calls)}, {"text": text}])


def _write(call_id: str, path: str, content: str) -> dict[str, Any]:
    return {"id": call_id, "name": "write_file", "arguments": {"path": path, "content": content}}


def _edit_src(call_id: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": "edit_file",
        "arguments": {"path": "src.py", "old_string": "return a + b", "new_string": "return a * b"},
    }


async def _delegate_and_merge(tmp_path: Path, child_calls: list[dict[str, Any]]) -> AgentHandle:
    repo = _make_repo(tmp_path / "repo")
    provider = ScriptedProvider(  # type: ignore[arg-type]
        {
            "root": parse_replies(
                [
                    _delegate_call("改代码", boundary={"write_isolation": "git-worktree"}),
                    {
                        "tool_calls": [
                            {"id": "p-merge", "name": "merge_worktree", "arguments": {"child_id": "coder"}}
                        ]
                    },
                    {"text": "已合并。"},
                ]
            ),
            "coder": _child_replies(*child_calls),
        }
    )
    root = _root(provider, repo, approver=RecordingApprover())
    root.snapshot_store = SnapshotStore(tmp_path / "snaps")
    root.add_user_message("改代码")
    await run_agent(root, turn_id="t-root")
    return root


class TestWorktreeMergeIsUndoable:
    async def test_merge_records_snapshots_and_undo_restores_main_workspace(self, tmp_path: Path) -> None:
        root = await _delegate_and_merge(tmp_path, [_edit_src("c-edit")])
        repo = root.spec.boundary.workspace
        assert "return a * b" in (repo / "src.py").read_text(encoding="utf-8")

        effects = [e for e in root.log.events_for("root") if isinstance(e, SideEffectEvent)]
        assert [e.kind for e in effects] == ["file_write"]
        assert effects[0].reversible is True and effects[0].snapshot_ref, "合并必须可撤销"
        outcome = root.undo()
        assert outcome is not None and outcome.restored, outcome
        assert "return a + b" in (repo / "src.py").read_text(encoding="utf-8"), "撤销合并要还原主工作区"


class TestIdsAndNames:
    async def test_ids_differing_only_by_case_do_not_share_a_directory(self, tmp_path: Path) -> None:
        """``Writer`` 与 ``writer`` 在 APFS 上是同一个目录——后来者不能清掉前者的产物。"""
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(  # type: ignore[arg-type]
            {
                "root": parse_replies(
                    [
                        _delegate_call("写报告", name="Writer"),
                        _delegate_call("写笔记", name="writer"),
                        {"text": "两份都写好了。"},
                    ]
                ),
                "Writer": _child_replies(_write("w", ".meteor/agents/Writer/report.md", "# report")),
                # 第二个子智能体拿到的是折叠判重后的新 id，剧本按新 id 分配
                "writer-2": _child_replies(_write("w", ".meteor/agents/writer-2/notes.md", "# notes")),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("两个子智能体各写一份")
        await run_agent(root, turn_id="t-root")
        blocks = [e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)]
        ids = [
            b.metadata["child_id"] for b in blocks
            if b.metadata is not None and "child_id" in b.metadata
        ]
        assert ids == ["Writer", "writer-2"], ids
        changes = [
            b.metadata["changes"] for b in blocks
            if b.metadata is not None and "changes" in b.metadata
        ]
        assert changes == [
            (".meteor/agents/Writer/report.md",),
            (".meteor/agents/writer-2/notes.md",),
        ], changes

    def test_private_dir_refuses_to_wipe_a_case_folded_sibling(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        prepare_private_dir(workspace, "Writer")
        (workspace / ".meteor/agents/Writer/report.md").write_text("keep", encoding="utf-8")
        with pytest.raises(Exception, match="仅大小写"):
            prepare_private_dir(workspace, "writer")
        assert (workspace / ".meteor/agents/Writer/report.md").read_text(encoding="utf-8") == "keep"

    def test_child_names_are_restricted_at_the_source(self, tmp_path: Path) -> None:
        from meteor.agent.delegate import _build_child_spec  # pyright: ignore[reportPrivateUsage]
        from meteor.agent.inheritance import InheritanceError

        root = _root(ScriptedProvider({}), tmp_path)
        for bad in ("a*b", "a\tb", "小助手", "a b", "-x"):
            with pytest.raises(InheritanceError, match="不合法"):
                _build_child_spec(root, {"name": bad})


class TestMergeFidelity:
    async def test_non_ascii_file_names_are_merged_and_reported_verbatim(self, tmp_path: Path) -> None:
        root = await _delegate_and_merge(tmp_path, [_write("c-doc", "设计说明.md", "说明")])
        repo = root.spec.boundary.workspace
        assert (repo / "设计说明.md").is_file(), "非 ASCII 文件名必须真的落地"
        delegate = next(
            e.result for e in root.log.events_for("root")
            if isinstance(e, ToolResultEvent) and e.result.metadata and "changes" in e.result.metadata
        )
        assert delegate.metadata is not None
        assert "A 设计说明.md" in delegate.metadata["changes"]

    async def test_ignored_new_files_are_reported_not_silently_dropped(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        (repo / ".gitignore").write_text(".meteor/\n*.log\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "ignore logs")
        provider = ScriptedProvider(  # type: ignore[arg-type]
            {
                "root": parse_replies([_delegate_call("干活", boundary={"write_isolation": "git-worktree"}), {"text": "ok"}]),
                "coder": _child_replies(_write("c-log", "run.log", "x"), _edit_src("c-edit")),
            }
        )
        root = _root(provider, repo)
        root.add_user_message("干活")
        await run_agent(root, turn_id="t-root")
        delegate = next(
            e.result for e in root.log.events_for("root")
            if isinstance(e, ToolResultEvent) and e.result.metadata and "changes" in e.result.metadata
        )
        assert delegate.metadata is not None
        assert delegate.metadata["changes"] == ("M src.py",), "被忽略的文件不进清单"
        assert "run.log" in delegate.content and ".gitignore" in delegate.content, delegate.content

    def test_dirty_check_ignores_user_show_untracked_files_setting(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        _git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / "untracked.txt").write_text("x", encoding="utf-8")
        with pytest.raises(WorktreeError, match="未提交改动"):
            create_worktree(repo, "coder")

    def test_missing_git_binary_degrades_instead_of_refusing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        def _no_git(*_args: Any, **_kwargs: Any) -> None:
            raise FileNotFoundError("git")

        monkeypatch.setattr(subprocess, "run", _no_git)
        with pytest.raises(WorktreeUnavailable, match="找不到 git"):
            create_worktree(tmp_path / "ws", "coder")

    def test_merge_refuses_when_worktree_git_pointer_was_rewritten(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "repo")
        create_worktree(repo, "coder")
        wt = repo / ".meteor/worktrees/coder"
        (wt / ".git").write_text(f"gitdir: {repo / '.git'}\n", encoding="utf-8")
        (wt / "new.txt").write_text("x", encoding="utf-8")
        result = merge_worktree(repo, "coder")
        assert result.ok is False and ".git" in result.reason
        assert not (repo / "new.txt").exists()
        _git(repo, "worktree", "remove", "--force", str(wt))


class TestGitMetadataIsProtected:
    async def test_child_cannot_rewrite_worktree_git_pointer(self, tmp_path: Path) -> None:
        """写 ``.git`` 被判定器拒绝；主仓库索引不被污染，后续工程档委派照常。"""
        repo = _make_repo(tmp_path / "repo")
        provider = ScriptedProvider(  # type: ignore[arg-type]
            {
                "root": parse_replies(
                    [
                        _delegate_call("干活", boundary={"write_isolation": "git-worktree"}),
                        _delegate_call("再派一个", name="second", boundary={"write_isolation": "git-worktree"}),
                        {"text": "ok"},
                    ]
                ),
                "coder": _child_replies(
                    {"id": "c-git", "name": "write_file", "arguments": {"path": ".git", "content": f"gitdir: {repo / '.git'}\n"}},
                    _write("c-new", "brand_new.txt", "x"),
                ),
                "second": _child_replies(_write("s", "note.md", "n")),
            }
        )
        root = _root(provider, repo, approver=RecordingApprover())
        root.add_user_message("干活")
        await run_agent(root, turn_id="t-root")
        coder_blocks = [e.result for e in root.log.events_for("coder") if isinstance(e, ToolResultEvent)]
        git_write = next(b for b in coder_blocks if ".git" in b.content)
        assert git_write.is_error is True and "Git 元数据" in git_write.content
        spawned = [
            e.child_id for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)
        ]
        assert spawned == ["coder", "second"], "主仓库索引被污染时第二个工程档委派会被误拒"
        assert _git(repo, "status", "--porcelain").stdout.strip() == "", _git(repo, "status", "--porcelain").stdout


class TestPrivateDirHardening:
    def test_fifo_is_not_listed_in_changes(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        private = prepare_private_dir(workspace, "kid")
        (private / "out.md").write_text("x", encoding="utf-8")
        os.mkfifo(private / "stream")
        assert scan_private_dir(workspace, "kid") == (".meteor/agents/kid/out.md",)

    def test_pre_existing_container_is_tightened(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        (workspace / ".meteor/agents").mkdir(parents=True)
        (workspace / ".meteor").chmod(0o755)
        (workspace / ".meteor/agents").chmod(0o755)
        prepare_private_dir(workspace, "kid")
        assert (workspace / ".meteor").stat().st_mode & 0o777 == 0o700
        assert (workspace / ".meteor/agents").stat().st_mode & 0o777 == 0o700


# --------------------------------------------------------------------------- #
# 自造工具 L2：参数值只是数据；作用域与淘汰按拥有者算
# --------------------------------------------------------------------------- #

from meteor.tools.pipeline import execute_tool_call  # noqa: E402
from meteor.app.tool_wiring import default_tool_registry  # noqa: E402

from meteor.agent.self_built import (  # noqa: E402
    IDLE_TURNS_BEFORE_EVICTION,
    MAX_SELF_BUILT_TOOLS,
    SelfBuiltError,
    begin_self_built_turn,
    register_self_built,
    render_command,
    store_of,
)
from meteor.agent.tree import spawn_child  # noqa: E402
from meteor.permission import RuleSet  # noqa: E402
from meteor.types import Boundary as Boundary2  # noqa: E402


def _schema(*names: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "string"} for name in names},
        "required": list(names),
        "additionalProperties": False,
    }


def _register_raw(agent: AgentHandle, name: str, command: str, *params: str) -> None:
    register_self_built(
        agent,
        name=name,
        description=f"test tool {name}",
        parameters=_schema(*params),
        command=command,
    )


class TestArgumentValuesStayData:
    """值不再拼进命令文本：heredoc、嵌套引号、算术展开这些"引用了也会再求值"的位置，
    要么被注册期拒绝，要么拿到的是变量引用而不是值本身。"""

    @pytest.mark.parametrize(
        "template",
        [
            "cat <<EOF\n{{x}}\nEOF",
            'echo "${name:-"{{x}}"}"',
            "echo pre-{{x}}-post",
            'printf "%s\\n" "{{x}}"',
            "echo {{x}}",
            "echo {{x}} {{x}}",
        ],
    )
    def test_payloads_are_inert_wherever_the_placeholder_sits(self, tmp_path: Path, template: str) -> None:
        agent = _l2_root(tmp_path)
        _register_raw(agent, "twin", template, "x")
        marker = tmp_path / "INJECTED"
        payload = f"$(touch {marker}) `touch {marker}`; touch {marker}"
        result = _run(_l2_call(agent, "twin", {"x": payload}))
        assert not marker.exists(), f"值被执行了：{template!r} → {result.content}"
        assert result.is_error is False, result.content
        assert "$(touch" in result.content or "touch" in result.content, "值应当原样出现在输出里"

    def test_heredoc_body_gets_the_expanded_value_without_literal_quotes(self, tmp_path: Path) -> None:
        agent = _l2_root(tmp_path)
        _register_raw(agent, "heredoc", "cat <<EOF\nhello {{who}}\nEOF", "who")
        result = _run(_l2_call(agent, "heredoc", {"who": "wor ld ' \" $(true)"}))
        assert result.content.strip() == "hello wor ld ' \" $(true)"

    @pytest.mark.parametrize(
        "template, reason",
        [
            ("echo $(( {{n}} + 1 ))", "算术展开"),
            ("(( n = {{n}} ))", "算术展开"),
            ("echo '{{x}}'", "单引号"),
            ("echo \\{{x}}", "不会展开"),
            ("echo ${{x}}", "不会展开"),
            ("cat <<'EOF'\n{{x}}\nEOF", "不会展开"),
            ("let y={{n}}", "再当成代码"),
            ("eval \"echo {{x}}\"", "再当成代码"),
            ("declare -i y={{n}}", "再当成代码"),
        ],
    )
    def test_reevaluating_contexts_are_refused_at_registration(
        self, tmp_path: Path, template: str, reason: str
    ) -> None:
        agent = _l2_root(tmp_path)
        with pytest.raises(SelfBuiltError, match=reason):
            _register_raw(agent, "bad", template, "x", "n")

    def test_quoted_words_in_double_quotes_do_not_trip_the_keyword_check(self, tmp_path: Path) -> None:
        """关键字检查只看命令位置：``echo "please let me"`` 不能被误拒。"""
        agent = _l2_root(tmp_path)
        _register_raw(agent, "ok", 'echo "please let me eval this {{x}}"', "x")
        result = _run(_l2_call(agent, "ok", {"x": "now"}))
        assert result.is_error is False and "let me eval this now" in result.content

    def test_reserved_grant_fields_are_refused_in_schemas(self, tmp_path: Path) -> None:
        agent = _l2_root(tmp_path)
        with pytest.raises(SelfBuiltError, match="保留字段"):
            _register_raw(agent, "grabby", "echo {{x}}", "x", "grant_paths")

    def test_values_with_newlines_and_quotes_round_trip(self) -> None:
        rendered, error = render_command("cp {{src}} {{dst}}", {"src": "a b'\nc", "dst": "$(x)"})
        assert error is None
        assert rendered.startswith("M_src=") and '"${M_dst}"' in rendered
        assert "$(x)" not in rendered.split("M_dst=")[1].split(";")[0].replace("'$(x)'", "")


class TestScopeAndEviction:
    def test_explicit_allowlist_without_bash_hides_self_built_tools(self, tmp_path: Path) -> None:
        """父明确把子收窄成只读工具时，自造工具（按 bash 执行）不能借机回到子手里。"""
        from meteor.agent.inheritance import spawn_inherited_child

        root = _l2_root(tmp_path)
        root.engine = PermissionEngine(boundary=Boundary2(workspace=tmp_path), rules=RuleSet())
        _l2_register(root)
        child = spawn_inherited_child(root, "reader", child_spec=replace(root.spec, allowed_tools=("read_file",)))
        assert "count_lines" not in child.tools.narrow(child.spec.allowed_tools).names()
        # 即便有人直接调到它，执行也会拒绝
        twin = child.tools.get("count_lines")
        assert twin is not None
        ctx = ToolContext(
            agent_id=child.id,
            workspace=tmp_path,
            cancel=CancelToken(),
            boundary=child.spec.boundary,
            agent=child,
        )
        result = _run(twin.execute({"path": "x"}, ctx))
        assert result.is_error is True and "没有 bash" in result.content
        assert "count_lines" not in (tmp_path / "x").name

    def test_child_turns_do_not_evict_an_owner_tool_in_active_use(self, tmp_path: Path) -> None:
        root = _l2_root(tmp_path)
        child = spawn_child(root, "a")
        _l2_register(root)
        begin_self_built_turn(root)  # 拥有者第 1 轮
        (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
        assert _run(_l2_call(root, "count_lines", {"path": "a.txt"})).is_error is False
        for _ in range(IDLE_TURNS_BEFORE_EVICTION * 3):
            begin_self_built_turn(child)
        begin_self_built_turn(root)
        assert "count_lines" in root.tools, "子智能体的轮次不能把父正在用的工具淘汰掉"

    def test_finished_owner_releases_the_cap(self, tmp_path: Path) -> None:
        from meteor.agent.tree import finish_child

        root = _l2_root(tmp_path)
        child = spawn_child(root, "spam")
        for index in range(MAX_SELF_BUILT_TOOLS):
            _register_raw(child, f"t{index}", "true")
        finish_child(root, child)
        with pytest.raises(SelfBuiltError, match="上限"):
            _register_raw(root, "overflow", "true")
        begin_self_built_turn(root)
        _register_raw(root, "overflow", "true")
        removed = [
            e for e in root.log.all_events() if isinstance(e, ToolRemovedEvent)
        ]
        assert len(removed) == MAX_SELF_BUILT_TOOLS
        assert all(e.reason == "owner_finished" for e in removed)

    def test_rules_for_bash_also_bind_the_self_built_twin(self, tmp_path: Path) -> None:
        """规则按 ``bash`` 匹配自造工具：针对 bash 的 deny 不会因为换了个工具名而失效。"""
        from meteor.permission import Rule
        from meteor.tools.base import Tool, ToolAccess
        from meteor.tools.pipeline import build_access_request

        secret = tmp_path / "secret"
        rules = RuleSet(rules=(Rule(tool="bash", action="exec", prefix=secret, verdict="deny"),))
        engine = PermissionEngine(boundary=Boundary2(workspace=tmp_path / "ws"), rules=rules)

        async def _noop(_args: dict[str, Any], _ctx: ToolContext) -> Any:
            return None

        twin = Tool(
            name="twin", description="t", parameters={"type": "object", "properties": {}},
            execute=_noop, access=ToolAccess(action="exec", opaque=True), runtime_registered=True,
        )
        request = build_access_request(twin, {"grant_paths": [str(secret / "x")]})
        assert request.tool_name == "bash", "自造工具的判定请求按 bash 名义发出"
        assert engine.decide(request).verdict == "deny"
        # 对照：同样的请求如果按工具自己的名字匹配，规则就够不着
        assert engine.decide(replace(request, tool_name="twin")).verdict != "deny"

    def test_failed_event_recording_leaves_no_tool_behind(self, tmp_path: Path) -> None:
        agent = _l2_root(tmp_path)

        def _boom(_event: Any) -> None:
            raise RuntimeError("log closed")

        with pytest.raises(RuntimeError):
            register_self_built(
                agent, name="ghost", description="d", parameters=_schema("x"),
                command="echo {{x}}", record=_boom,
            )
        assert "ghost" not in agent.tools and "ghost" not in store_of(agent).entries


# --------------------------------------------------------------------------- #
# 树与继承：结构层不变量
# --------------------------------------------------------------------------- #

from meteor.agent.tree import discard_subtree  # noqa: E402
from meteor.permission.boundary import narrow_boundary  # noqa: E402
from meteor.types import AgentFinishedEvent, TurnFinishedEvent  # noqa: E402
from meteor.types import (  # noqa: E402
    AgentSpawnedEvent,
    Message,
    SideEffectEvent,
    ToolRemovedEvent,
    AgentSpec,
    ToolRegisteredEvent,
    TurnStartedEvent,
    UserMessageEvent,
    event_from_dict,
)


class TestStructuralInvariants:
    def test_child_write_root_cannot_escape_a_programmatic_parent_write_root(self, tmp_path: Path) -> None:
        """父的 write_root 不在 ``.meteor/agents`` 下时，子"自己的私有目录"不算收窄。"""
        build = tmp_path / "build"
        build.mkdir()
        parent = Boundary(workspace=tmp_path, mode="workspace-write", write_root=build)
        child = Boundary(workspace=tmp_path, write_root=tmp_path / ".meteor/agents/c")
        with pytest.raises(BoundaryWidenError, match="写目录"):
            narrow_boundary(parent, child)
        # 落在父写目录之内才是合法收窄
        assert narrow_boundary(parent, Boundary(workspace=tmp_path, write_root=build / "sub")).write_root == build / "sub"

    def test_spawn_child_refuses_a_wider_child_even_without_inheritance(self, tmp_path: Path) -> None:
        """导出的 ``spawn_child`` 自己就收窄：只读父不能派一个 danger-full-access 的子。"""
        root = _l2_root(tmp_path)
        root.spec = replace(root.spec, boundary=Boundary(workspace=tmp_path, mode="read-only"))
        wider = replace(root.spec, boundary=Boundary(workspace=tmp_path, mode="danger-full-access"))
        with pytest.raises(BoundaryWidenError):
            spawn_child(root, "escaped", spec=wider)
        assert root.children == []

    def test_worktree_parent_gets_an_accurate_nesting_message(self, tmp_path: Path) -> None:
        worktree = tmp_path / ".meteor/worktrees/coder"
        parent = Boundary(workspace=worktree, write_root=worktree, write_isolation="git-worktree")
        grandchild = Boundary(workspace=worktree, write_root=tmp_path / ".meteor/agents/grand")
        with pytest.raises(BoundaryWidenError, match="工程档") as exc_info:
            narrow_boundary(parent, grandchild)
        assert "只读后代可以" in str(exc_info.value)

    async def test_cancelled_running_child_records_finished_after_its_own_tail(self, tmp_path: Path) -> None:
        """父取消正在跑的子：``agent_finished`` 必须排在子的工具结果 / 取消 / turn 结束之后。"""
        root = _l2_root(tmp_path)
        child = spawn_child(root, "worker")
        provider = ScriptedProvider(  # type: ignore[arg-type]
            {"worker": parse_replies([{"tool_calls": [{"id": "s", "name": "bash", "arguments": {"command": "sleep 5"}}]}])}
        )
        child.model = cast(Any, provider)
        running = asyncio.ensure_future(run_agent(child, turn_id="d1"))
        for _ in range(4):
            await asyncio.sleep(0)
        discard_subtree(root, child, reason="cancelled")
        with contextlib.suppress(BaseException):
            await running
        events = root.log.all_events()
        finished_index = next(
            i for i, e in enumerate(events)
            if isinstance(e, AgentFinishedEvent) and e.agent_id == "worker"
        )
        assert not [e for e in events[finished_index + 1 :] if e.agent_id == "worker"], (
            "agent_finished 之后不能再出现该子智能体的事件"
        )
        assert any(
            isinstance(e, TurnFinishedEvent) and e.agent_id == "worker" for e in events[:finished_index]
        ), "agent_finished 必须在子的 turn 收尾之后"

    async def test_pending_inbox_message_cannot_grant_steps_beyond_max_steps(self, tmp_path: Path) -> None:
        """迟到的转向消息让循环再跑一步——这一步同样受 ``max_steps`` 约束。"""
        root = _l2_root(tmp_path)
        root.spec = replace(root.spec, budget=replace(root.spec.budget, max_steps=1))
        steered: list[int] = []

        class _SteerAfterFirstReply:
            """第一条回复返回之后才把转向消息塞进 inbox（复现"回复之后才到达"）。"""

            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def stream(self, request: Any, cancel: Any) -> Any:
                async for chunk in self._inner.stream(request, cancel):
                    yield chunk
                if not steered:
                    steered.append(1)
                    root.steer("继续")

        root.model = cast(Any, _SteerAfterFirstReply(
            ScriptedProvider({"root": parse_replies([{"text": "first"}, {"text": "second"}])})
        ))
        result = await run_agent(root, turn_id="t1")
        assert steered, "用例前提：第一条回复之后确实塞进了一条转向消息"
        assert result.steps == 1, "max_steps=1 时不能再跑第二步"


# --------------------------------------------------------------------------- #
# 审批与前端：锁不泄漏、没有僵尸请求、事件带 tool_call_id、空集不算批准
# --------------------------------------------------------------------------- #

from meteor.app.tui.approver import QueueApprover  # noqa: E402
from meteor.permission.approval import ApprovalRequest, ApprovalResponse  # noqa: E402
from meteor.tools.pipeline import _acquire_lock_or_cancel, _ask_approver  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from meteor.types import ApprovalRequestedEvent, ApprovalResolvedEvent  # noqa: E402


def _request(targets: tuple[str, ...] = ("/tmp/x",)) -> ApprovalRequest:
    return ApprovalRequest(tool_name="write_file", action="write", targets=targets, reason="test")


class TestApprovalConcurrency:
    async def test_lock_handover_then_external_cancel_does_not_leak_the_lock(self) -> None:
        """锁刚交接、等锁者却被强制取消：锁必须被释放，否则整棵树之后的 ask 都会挂起。"""
        lock = asyncio.Lock()
        await lock.acquire()
        token = CancelToken()
        waiter = asyncio.ensure_future(_acquire_lock_or_cancel(lock, token))
        for _ in range(3):
            await asyncio.sleep(0)
        lock.release()
        waiter.cancel()  # 交接与取消落在同一个同步段里
        with contextlib.suppress(BaseException):
            await waiter
        assert not lock.locked(), "被取消的等锁者把锁带走了"
        await asyncio.wait_for(lock.acquire(), 0.5)
        lock.release()

    async def test_external_cancel_does_not_leave_a_zombie_request_in_the_queue(self) -> None:
        approver = QueueApprover()
        ctx = ToolContext(agent_id="a", workspace=Path("."), cancel=CancelToken())
        asking = asyncio.ensure_future(_ask_approver(approver, _request(), ctx))
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(approver.pending) == 1, "用例前提：请求已入队"
        asking.cancel()
        with contextlib.suppress(BaseException):
            await asking
        assert approver.pending == (), "强制取消后队列里不能留下僵尸请求"

    async def test_cancelling_the_prompt_does_not_block_on_the_reader_thread(self) -> None:
        """``-p`` 模式在审批提示上按 Ctrl-C：取消立刻返回，读输入的线程是守护线程。"""
        from meteor.app.approver import TerminalApprover

        token = CancelToken()
        approver = TerminalApprover(console=None, cancel=token)
        asking = asyncio.ensure_future(approver.ask(_request()))
        for _ in range(3):
            await asyncio.sleep(0)
        token.cancel("ctrl-c")
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(asking, 1.0)
        readers = [t for t in threading.enumerate() if t.name == "meteor-approval-prompt"]
        assert all(t.daemon for t in readers), "读输入的线程必须是守护线程，不能拖住进程退出"


class TestApprovalBookkeeping:
    async def test_approval_events_carry_the_tool_call_id(self, tmp_path: Path) -> None:
        """审批事件要能和工具调用对上：``tool_call_id`` 不能是空的。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        agent = _l2_root(workspace)
        agent.engine = PermissionEngine(boundary=Boundary(workspace=workspace))
        agent.approver = RecordingApprover()
        outside = tmp_path / "outside"
        result = await _l2_call(agent, "write_file", {"path": str(outside / "x.txt"), "content": "hi"})
        assert result.is_error is False, result.content
        requested = [e for e in agent.log.all_events() if isinstance(e, ApprovalRequestedEvent)]
        resolved = [e for e in agent.log.all_events() if isinstance(e, ApprovalResolvedEvent)]
        assert [e.tool_call_id for e in requested] == ["c1"]
        assert [e.tool_call_id for e in resolved] == ["c1"]

    async def test_approved_with_no_targets_is_treated_as_a_refusal(self, tmp_path: Path) -> None:
        """审批器说"批准"却一个具体值都没批：空集不是批准，操作不能执行。"""

        class _EmptyApprover:
            async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
                return ApprovalResponse(approved=True, targets=(), approver="empty")

        workspace = tmp_path / "ws"
        workspace.mkdir()
        agent = _l2_root(workspace)
        agent.engine = PermissionEngine(boundary=Boundary(workspace=workspace))
        agent.approver = _EmptyApprover()
        outside = tmp_path / "outside"
        result = await _l2_call(agent, "write_file", {"path": str(outside / "x.txt"), "content": "hi"})
        assert result.is_error is True and "空集" in result.content
        assert not (outside / "x.txt").exists()


# --------------------------------------------------------------------------- #
# 恢复 / 日志：伪造检测、子规格记进日志、分叉带走快照、seq 不留空洞
# --------------------------------------------------------------------------- #

from meteor.context.recovery import validate_log  # noqa: E402
from meteor.context.log import FileSessionLog  # noqa: E402
from meteor.agent.fork import fork_agent  # noqa: E402
from meteor.agent.recovery import restore_agent  # noqa: E402
from meteor.context.fork import ForkPoint  # noqa: E402
from meteor.app.session_wiring import wire_recovered_children  # noqa: E402


def _spawn(child: str, parent: str = "root", max_depth: int = 2) -> AgentSpawnedEvent:
    return AgentSpawnedEvent(agent_id=parent, child_id=child, depth=1, max_depth=max_depth)


class TestLogForgries:
    def test_duplicate_spawn_of_the_same_child_is_reported(self) -> None:
        events = [_spawn("a"), _spawn("a"), _spawn("b", parent="a")]
        problems = validate_log(_stamp_seq(events))
        assert any("重复派生" in item and "'a'" in item for item in problems), problems

    def test_agent_finished_must_follow_a_spawn_and_happen_once(self) -> None:
        finished = AgentFinishedEvent(agent_id="ghost", parent_id="root", reason="completed")
        assert any("从未被派生" in item for item in validate_log(_stamp_seq([finished])))
        twice = [
            _spawn("a"),
            AgentFinishedEvent(agent_id="a", parent_id="root", reason="completed"),
            AgentFinishedEvent(agent_id="a", parent_id="root", reason="cancelled"),
        ]
        assert any("重复结束" in item for item in validate_log(_stamp_seq(twice)))

    def test_finished_reason_is_a_closed_choice(self) -> None:
        row = {"type": "agent_finished", "seq": 1, "agent_id": "a", "parent_id": "root", "reason": "nonsense"}
        with pytest.raises(Exception, match="reason"):
            event_from_dict(row)

    def test_empty_ids_do_not_decode(self) -> None:
        row = {"type": "agent_spawned", "seq": 1, "agent_id": "", "child_id": ""}
        with pytest.raises(Exception, match="不能为空"):
            event_from_dict(row)


def _stamp_seq(events: list[Any]) -> list[Any]:
    from dataclasses import replace as _replace

    return [_replace(event, seq=index) for index, event in enumerate(events, start=1)]


class TestSeqAndRecovery:
    def test_failed_append_does_not_leave_a_seq_gap(self, tmp_path: Path) -> None:
        log = FileSessionLog(tmp_path / "events.jsonl")
        log.append(UserMessageEvent(agent_id="root", message=Message.user("a")))
        with pytest.raises(TypeError):
            log.append(
                ToolRegisteredEvent(
                    agent_id="root", tool_name="t", description="d",
                    parameters={"x": {1, 2}}, command="true",  # type: ignore[dict-item]
                )
            )
        log.append(UserMessageEvent(agent_id="root", message=Message.user("b")))
        assert [event.seq for event in log.all_events()] == [1, 2], "失败的追加不能占用序号"
        assert validate_log(log.all_events()) == []
        log.close()

    async def _session_with_delegation(self, tmp_path: Path, child_args: dict[str, Any]) -> tuple[Any, Any]:
        from meteor.session import new_session

        workspace = tmp_path / "ws"
        workspace.mkdir()
        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state")
        log = FileSessionLog(info.events_path)
        provider = ScriptedProvider(  # type: ignore[arg-type]
            {
                "root": parse_replies([_delegate_call("只读一下", name="reader", **child_args), {"text": "ok"}]),
                "reader": _child_replies(),
            }
        )
        root = build_agent(
            provider, agent_id="root", workspace=workspace, logs=log, tools=default_tool_registry()
        )
        root.spec = replace(root.spec, boundary=Boundary(workspace=workspace, mode="workspace-write"))
        root.engine = PermissionEngine(boundary=root.spec.boundary)
        root.add_user_message("去读")
        await run_agent(root, turn_id="t1")
        log.close()
        return info, root

    async def test_restored_child_keeps_its_own_tools_and_budget(self, tmp_path: Path) -> None:
        """派生记录带着子的白名单与预算：恢复出的子不能悄悄拿回父的全部工具与更宽的预算。"""
        info, root = await self._session_with_delegation(
            tmp_path, {"allowed_tools": ["read_file"], "budget": {"max_steps": 2, "max_tokens": 500}}
        )
        spawn = next(e for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent))
        assert spawn.allowed_tools == ("read_file",) and spawn.budget_max_steps == 2
        assert spawn.budget_max_tokens == 500

        restored = restore_agent(
            info, model=ScriptedProvider({}), tools=default_tool_registry(), agent_id="reader"
        )
        assert restored.agent.spec.allowed_tools == ("read_file",)
        assert restored.agent.spec.budget.max_steps == 2
        assert restored.agent.spec.budget.max_tokens == 500

    def test_recorded_max_depth_is_clamped_to_the_root_limit_on_recovery(self, tmp_path: Path) -> None:
        from meteor.session import new_session

        workspace = tmp_path / "ws"
        workspace.mkdir()
        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state")
        log = FileSessionLog(info.events_path)
        for event in (
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            AgentSpawnedEvent(agent_id="root", child_id="c", depth=1, max_depth=99),
            TurnStartedEvent(agent_id="c", parent_id="root", turn_id="c1"),
            TurnFinishedEvent(agent_id="c", parent_id="root", turn_id="c1", finish_reason="stop"),
            TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"),
        ):
            log.append(event)
        log.close()
        restored = restore_agent(
            info, agent_id="root", model=ScriptedProvider({}), tools=default_tool_registry(),
            spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=workspace), max_depth=3),
        )
        child = next(h for h in [restored.agent, *restored.agent.children] if h.id == "c")
        assert child.spec.max_depth <= 2, "伪造的 max_depth 不能原样进入恢复出的子规格"

    async def test_fork_takes_the_pre_fork_snapshots_along(self, tmp_path: Path) -> None:
        from meteor.session import new_session

        workspace = tmp_path / "ws"
        workspace.mkdir()
        info = new_session(model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state")
        log = FileSessionLog(info.events_path)
        agent = build_agent(
            ScriptedProvider({}), agent_id="root", workspace=workspace, logs=log,
            tools=default_tool_registry(),
        )
        agent.snapshot_store = SnapshotStore(info.snapshot_dir)
        agent.engine = PermissionEngine(boundary=Boundary(workspace=workspace))
        agent.add_user_message("write")
        await _l2_call(agent, "write_file", {"path": "a.txt", "content": "one"})
        last_seq = agent.log.all_events()[-1].seq
        log.close()
        forked = fork_agent(
            info, ForkPoint.at_seq(last_seq), model=ScriptedProvider({}), tools=default_tool_registry()
        )
        try:
            outcome = forked.agent.undo()
            assert outcome is not None and outcome.restored, "分叉会话必须能撤销分叉点之前的写入"
            assert not (workspace / "a.txt").exists()
        finally:
            forked.close()

    def test_recovered_children_get_an_engine_after_the_root_is_wired(self, tmp_path: Path) -> None:
        root = _l2_root(tmp_path)
        root.engine = None
        child = spawn_child(root, "stale")
        root.engine = PermissionEngine(boundary=Boundary(workspace=tmp_path))
        assert wire_recovered_children(root) == 1
        assert child.engine is not None
        assert wire_recovered_children(root) == 0, "只补 None，不重复派生"


# --------------------------------------------------------------------------- #
# 拦截第 3 级：级别规范化 + 提供者必须证明自己真的隔离
# --------------------------------------------------------------------------- #

from meteor.sandbox.status import coerce_level, resolve_sandbox  # noqa: E402
from meteor.sandbox.detect import SandboxProbe  # noqa: E402


def _seatbelt_available() -> SandboxProbe:
    return SandboxProbe(
        platform="darwin", available=True, executable=Path("/usr/bin/sandbox-exec"), reason="ok"
    )


class _Provider:
    def __init__(self, level: Any = 3, *, check: bool | None = None, passthrough: bool = False) -> None:
        self._level = level
        self._check = check
        self._passthrough = passthrough

    @property
    def name(self) -> str:
        return "probe-provider"

    @property
    def level(self) -> Any:
        return self._level

    def available(self) -> bool:
        return True

    def wrap(self, argv: Any, *, policy: Any) -> tuple[str, ...]:
        return tuple(argv)

    def describe(self) -> str:
        return "probe provider"

    def self_check(self) -> bool:
        if self._check is None:
            return True
        return self._check


class TestLevel3ProvidersMustProveThemselves:
    def test_provider_that_fails_its_self_check_is_not_used(self) -> None:
        status = resolve_sandbox(
            probe=_seatbelt_available(), isolation=None,
            isolation_provider=cast(Any, _Provider(check=False)),
        )
        assert status.level == 2, "自检不通过的提供者不能让会话以为有隔离环境"
        assert "尚未实装" in status.isolation_note or status.level < 3

    def test_self_reported_level_is_normalized(self) -> None:
        assert coerce_level("3") == 1 and coerce_level(3.0) == 1 and coerce_level(True) == 1
        assert coerce_level(3) == 3 and coerce_level(2) == 2
        status = resolve_sandbox(
            probe=_seatbelt_available(), isolation=None,
            isolation_provider=cast(Any, _Provider(level="3", check=True)),
        )
        assert status.level == 2, "字符串级别不能既让横幅说第 3 级又让判定按第 1 级放行"

    def test_provider_without_a_self_check_must_survive_a_real_write_probe(self) -> None:
        class _NoSelfCheck:
            name = "passthrough"

            @property
            def level(self) -> int:
                return 3

            def available(self) -> bool:
                return True

            def wrap(self, argv: Any, *, policy: Any) -> tuple[str, ...]:
                return tuple(argv)  # 什么都不包

            def describe(self) -> str:
                return "passthrough"

        provider = _NoSelfCheck()
        status = resolve_sandbox(
            probe=_seatbelt_available(), isolation=None, isolation_provider=cast(Any, provider)
        )
        assert status.level == 2, "什么都不包的提供者写得出探测文件，不能被当成隔离环境"
