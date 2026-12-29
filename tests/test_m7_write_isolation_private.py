"""M7-7 写隔离·默认档：私有目录（``.meteor/agents/<agent_id>/``）。

验收点（step-07 施工单）：

* 子智能体**写不了**主工作区（反向：父智能体同样的写操作可以）；
* 子智能体**读得到**工作区（边界内零打扰，不需要审批）；
* 回传的 ``changes`` 与私有目录里的实际文件**逐条对得上**（从目录扫描得出，不靠模型自报）；
* 父智能体合并产物后主工作区才有改动（"谁改了什么"单一责任链）；
* 清理策略有断言（会话关闭后目录状态符合约定；异常中断残留可回收）；
* 写前快照仍挂在根会话、子智能体私有目录里的写可被该子智能体撤销（D18）；
* 真实 ``run_agent`` 端到端 + 恢复 / 分叉回归；``loop.py`` `< 291`；``basedpyright`` 0/0。
"""

from __future__ import annotations

import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.delegate import make_delegate_tool
from meteor.agent.private_dirs import (
    EXCLUDED_DIR_NAMES,
    PRIVATE_AGENTS_DIR,
    PrivateDirError,
    cleanup_private_dirs,
    collect_private_changes,
    prepare_private_dir,
    register_private_dir,
    scan_private_dir,
)
from meteor.app.inheritance import spawn_inherited_child
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.session_wiring import fork_session, resume_session, start_new_session
from meteor.context.fork import ForkPoint
from meteor.permission import AccessRequest, PermissionEngine, RuleSet
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.permission.boundary import BoundaryWidenError, narrow_boundary
from meteor.permission.paths import is_within, normalize
from meteor.sandbox import resolve_sandbox
from meteor.sandbox.policy import USER_TEMP_ROOT, policy_for
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import (
    AgentSpec,
    Boundary as BoundaryType,
    Budget,
    SandboxMode,
    SideEffectEvent,
    SnapshotEvent,
    ToolResultEvent,
)

_SANDBOX = resolve_sandbox()
requires_seatbelt = pytest.mark.skipif(
    _SANDBOX.level != 2, reason=f"本机没有生效的第 2 级沙箱：{_SANDBOX.reason}"
)


class RecordingApprover:
    """批准所有请求并记录（测试用）。"""

    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        targets = request.targets if self.approve else ()
        return ApprovalResponse(self.approve, targets, "recording")


def _delegate_call(task: str, name: str = "researcher", **spec_extra: Any) -> dict[str, Any]:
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
    return create_builtin_registry(extra_tools=(make_delegate_tool(),))


def _root(
    provider: Any,
    workspace: Path,
    *,
    mode: SandboxMode = "workspace-write",
    approver: Any | None = None,
    max_steps: int = 10,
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
        boundary=BoundaryType(workspace=workspace, mode=mode),
    )
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    if approver is not None:
        root.approver = approver
    return root


def _private(workspace: Path, agent_id: str) -> Path:
    return normalize(workspace / PRIVATE_AGENTS_DIR / agent_id)


def _tool_blocks(root: AgentHandle) -> list[Any]:
    return [
        e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
    ]


# --------------------------------------------------------------------------- #
# 私有目录生命周期：创建、权限、扫描、清理
# --------------------------------------------------------------------------- #


class TestPrivateDirLifecycle:
    def test_prepare_creates_private_directory_with_0o700_permissions(self, tmp_path: Path) -> None:
        prepared = prepare_private_dir(tmp_path, "worker")
        assert prepared == _private(tmp_path, "worker")
        assert prepared.is_dir()
        if os.name != "nt":
            assert stat.S_IMODE(prepared.stat().st_mode) == 0o700
            assert stat.S_IMODE((tmp_path / ".meteor").stat().st_mode) == 0o700
            assert stat.S_IMODE((tmp_path / ".meteor" / "agents").stat().st_mode) == 0o700

    @pytest.mark.parametrize("bad_id", ["../evil", "a/b", "..", ".", "", "a\x00b"])
    def test_prepare_rejects_unsafe_ids(self, tmp_path: Path, bad_id: str) -> None:
        with pytest.raises(PrivateDirError):
            prepare_private_dir(tmp_path, bad_id)
        assert not (tmp_path.parent / "evil").exists()
        assert not (tmp_path / ".meteor").exists()

    def test_prepare_clears_same_name_residual_directory(self, tmp_path: Path) -> None:
        stale = prepare_private_dir(tmp_path, "worker")
        (stale / "old.txt").write_text("上一轮残留\n", encoding="utf-8")
        prepared = prepare_private_dir(tmp_path, "worker")
        assert prepared == stale
        assert not (prepared / "old.txt").exists()

    def test_prepare_refuses_symlinked_container(self, tmp_path: Path) -> None:
        if os.name == "nt":
            pytest.skip("符号链接在 Windows 上需要额外权限")
        outside = tmp_path / "outside"
        outside.mkdir()
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / ".meteor").symlink_to(outside, target_is_directory=True)
        with pytest.raises(PrivateDirError, match="符号链接"):
            prepare_private_dir(ws, "worker")
        assert not (outside / "agents" / "worker").exists()

    def test_scan_returns_workspace_relative_files_and_ignores_symlinks(
        self, tmp_path: Path
    ) -> None:
        private = prepare_private_dir(tmp_path, "worker")
        (private / "a.txt").write_text("a", encoding="utf-8")
        (private / "sub").mkdir()
        (private / "sub" / "b.txt").write_text("b", encoding="utf-8")
        if os.name != "nt":
            (private / "link.txt").symlink_to(tmp_path / "outside.txt")
            (private / "linkdir").symlink_to(tmp_path, target_is_directory=True)
        assert scan_private_dir(tmp_path, "worker") == (
            ".meteor/agents/worker/a.txt",
            ".meteor/agents/worker/sub/b.txt",
        )
        assert collect_private_changes(tmp_path, ("worker", "worker")) == (
            ".meteor/agents/worker/a.txt",
            ".meteor/agents/worker/sub/b.txt",
        )

    def test_scan_excludes_cache_and_metadata_dirs(self, tmp_path: Path) -> None:
        """子智能体自跑测试的副产物不进改动清单（与工程档 ``EXCLUDED_DIRS`` 同口径）。

        M7-15 的实验先撞到这条：子智能体在私有目录里 ``import`` 自己写的模块会留下
        ``__pycache__``，原先会被算进 ``changes``，父按清单合并时会把缓存带回主工作区。
        """
        private = prepare_private_dir(tmp_path, "worker")
        (private / "calc.py").write_text("x = 1\n", encoding="utf-8")
        for cache in EXCLUDED_DIR_NAMES:
            directory = private / cache
            directory.mkdir()
            (directory / "junk.bin").write_text("junk", encoding="utf-8")
        (private / "sub").mkdir()
        (private / "sub" / "__pycache__").mkdir()
        (private / "sub" / "__pycache__" / "deep.pyc").write_text("deep", encoding="utf-8")
        (private / "sub" / "keep.txt").write_text("keep", encoding="utf-8")

        assert scan_private_dir(tmp_path, "worker") == (
            ".meteor/agents/worker/calc.py",
            ".meteor/agents/worker/sub/keep.txt",
        )
        assert collect_private_changes(tmp_path, ("worker",)) == (
            ".meteor/agents/worker/calc.py",
            ".meteor/agents/worker/sub/keep.txt",
        )

    def test_excluded_names_match_the_worktree_tier(self) -> None:
        """两档写隔离的排除口径必须一致——默认档只是不能排除 ``.meteor``（目录就在里面）。"""
        from meteor.agent.worktrees import EXCLUDED_DIRS

        assert set(EXCLUDED_DIR_NAMES) == set(EXCLUDED_DIRS) - {".meteor"}

    def test_scan_returns_empty_for_missing_private_dir(self, tmp_path: Path) -> None:
        assert scan_private_dir(tmp_path, "missing") == ()

    def test_cleanup_removes_registered_dirs_and_empty_containers(self, tmp_path: Path) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        worker = prepare_private_dir(tmp_path, "worker")
        register_private_dir(root, worker)
        # 容器里另有异常中断留下的孤儿目录
        orphan = prepare_private_dir(tmp_path, "orphan")
        (orphan / "left.txt").write_text("x", encoding="utf-8")

        errors = cleanup_private_dirs(root)

        assert errors == []
        assert not worker.exists()
        assert not orphan.exists()
        assert not (tmp_path / ".meteor").exists()
        assert root.private_dirs == []

    def test_cleanup_refuses_paths_outside_the_private_container(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        root = build_agent(ScriptedProvider({}), workspace=ws)
        outside = tmp_path / "keep.txt"
        outside.write_text("keep", encoding="utf-8")
        root.private_dirs.append(outside)

        errors = cleanup_private_dirs(root)

        assert outside.exists(), "防御纵深：句柄列表被篡改也不能删到容器外"
        assert any("拒绝清理" in item for item in errors)

    def test_cleanup_does_not_follow_symlink_container(self, tmp_path: Path) -> None:
        if os.name == "nt":
            pytest.skip("符号链接在 Windows 上需要额外权限")
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (ws / ".meteor").mkdir()
        (ws / ".meteor" / "agents").symlink_to(outside, target_is_directory=True)
        (outside / "victim.txt").write_text("keep", encoding="utf-8")
        root = build_agent(ScriptedProvider({}), workspace=ws)

        errors = cleanup_private_dirs(root)

        assert (outside / "victim.txt").exists()
        assert any("符号链接" in item for item in errors)

    def test_cleanup_is_idempotent(self, tmp_path: Path) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        prepare_private_dir(tmp_path, "worker")
        assert cleanup_private_dirs(root) == []
        assert cleanup_private_dirs(root) == []


# --------------------------------------------------------------------------- #
# 子边界写收窄与收窄器
# --------------------------------------------------------------------------- #


class TestInheritedWriteRoot:
    def test_default_child_gets_its_own_private_write_root(self, tmp_path: Path) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        child = spawn_inherited_child(root, "child")
        expected = _private(tmp_path, "child")
        assert child.spec.boundary.write_root == expected
        assert is_within(expected, normalize(tmp_path))
        assert child.spec.boundary.mode == "workspace-write"
        assert expected.is_dir()

    def test_siblings_and_grandchildren_get_distinct_private_dirs(self, tmp_path: Path) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        a = spawn_inherited_child(root, "a")
        b = spawn_inherited_child(root, "b")
        a1 = spawn_inherited_child(a, "a1")
        roots = {
            a.spec.boundary.write_root,
            b.spec.boundary.write_root,
            a1.spec.boundary.write_root,
        }
        assert len(roots) == 3
        assert a.spec.boundary.write_root == _private(tmp_path, "a")
        assert a1.spec.boundary.write_root == _private(tmp_path, "a1")
        for path in roots:
            assert path is not None and path.is_dir()

    def test_read_only_parent_child_stays_read_only_without_private_dir(
        self, tmp_path: Path
    ) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        root.spec = replace(
            root.spec, boundary=BoundaryType(workspace=tmp_path, mode="read-only")
        )
        child = spawn_inherited_child(root, "child")
        assert child.spec.boundary.mode == "read-only"
        assert child.spec.boundary.write_root is None
        assert not _private(tmp_path, "child").exists()

    def test_narrow_boundary_rejects_write_root_widening(self, tmp_path: Path) -> None:
        ws = normalize(tmp_path)
        parent_root = _private(ws, "parent")
        parent = BoundaryType(workspace=ws, write_root=parent_root)
        # 丢掉写收窄
        with pytest.raises(BoundaryWidenError, match="写收窄"):
            narrow_boundary(parent, BoundaryType(workspace=ws))
        # 写整个工作区
        with pytest.raises(BoundaryWidenError):
            narrow_boundary(parent, BoundaryType(workspace=ws, write_root=ws))
        # 换到工作区外
        with pytest.raises(BoundaryWidenError):
            narrow_boundary(
                parent, BoundaryType(workspace=ws, write_root=tmp_path.parent / "elsewhere")
            )
        # 容器本身不是某个子智能体的写目录
        with pytest.raises(BoundaryWidenError):
            narrow_boundary(parent, BoundaryType(workspace=ws, write_root=ws / ".meteor" / "agents"))
        # 兄弟私有目录可以（每个子智能体有自己的目录）
        sibling = narrow_boundary(parent, BoundaryType(workspace=ws, write_root=_private(ws, "child")))
        assert sibling.write_root == _private(ws, "child")
        # 只读子不需要写目录
        readonly = narrow_boundary(
            parent, BoundaryType(workspace=ws, mode="read-only")
        )
        assert readonly.write_root is None and readonly.mode == "read-only"

    def test_narrow_boundary_rejects_write_root_outside_parent_workspace(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        parent = BoundaryType(workspace=ws)
        with pytest.raises(BoundaryWidenError, match="写目录"):
            narrow_boundary(
                parent, BoundaryType(workspace=ws, write_root=tmp_path / ".meteor" / "agents" / "x")
            )

    def test_unsafe_agent_name_cannot_escape_the_private_container(self, tmp_path: Path) -> None:
        root = build_agent(ScriptedProvider({}), workspace=tmp_path)
        with pytest.raises(PrivateDirError):
            spawn_inherited_child(root, "../evil")
        assert not (tmp_path.parent / "evil").exists()


# --------------------------------------------------------------------------- #
# 判定器与沙箱策略：只写私有目录、读工作区照旧
# --------------------------------------------------------------------------- #


class TestEngineWriteIsolation:
    def _engine(self, ws: Path, *, enforced: bool = False, rules: RuleSet | None = None) -> PermissionEngine:
        boundary = BoundaryType(workspace=ws, write_root=_private(ws, "worker"))
        return PermissionEngine(
            boundary=boundary,
            rules=rules if rules is not None else RuleSet(),
            readonly_enforced=enforced,
        )

    def test_write_inside_private_dir_is_allowed(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        decision = engine.decide(
            AccessRequest(
                tool_name="write_file",
                action="write",
                paths=(str(_private(tmp_path, "worker") / "out.txt"),),
            )
        )
        assert decision.verdict == "allow"

    @pytest.mark.parametrize("mode", ["workspace-write", "danger-full-access"])
    def test_write_to_main_workspace_is_denied(self, tmp_path: Path, mode: SandboxMode) -> None:
        boundary = BoundaryType(
            workspace=tmp_path, mode=mode, write_root=_private(tmp_path, "worker")
        )
        engine = PermissionEngine(boundary=boundary)
        decision = engine.decide(
            AccessRequest(tool_name="write_file", action="write", paths=(str(tmp_path / "main.txt"),))
        )
        assert decision.verdict == "deny"
        assert "写隔离" in decision.reason
        # 写工作区外同样被写隔离 deny（不是 ask）
        outside = engine.decide(
            AccessRequest(tool_name="write_file", action="write", paths=("/tmp/elsewhere.txt",))
        )
        assert outside.verdict == "deny"

    def test_write_rule_allow_cannot_bypass_write_isolation(self, tmp_path: Path) -> None:
        from meteor.permission.rules import Rule

        rules = RuleSet(
            rules=(
                Rule(
                    tool="write_file",
                    action="write",
                    prefix=normalize(tmp_path),
                    verdict="allow",
                ),
            )
        )
        engine = self._engine(tmp_path, rules=rules)
        decision = engine.decide(
            AccessRequest(tool_name="write_file", action="write", paths=(str(tmp_path / "main.txt"),))
        )
        assert decision.verdict == "deny"

    def test_read_main_workspace_is_allowed_without_approval(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        decision = engine.decide(
            AccessRequest(tool_name="read_file", action="read", paths=(str(tmp_path / "main.txt"),))
        )
        assert decision.verdict == "allow"

    def test_bash_is_ask_when_os_sandbox_not_enforced_and_allow_when_enforced(
        self, tmp_path: Path
    ) -> None:
        request = AccessRequest(tool_name="bash", action="exec", opaque=True)
        degraded = self._engine(tmp_path, enforced=False).decide(request)
        assert degraded.verdict == "ask"
        assert "写隔离" in degraded.reason
        enforced = self._engine(tmp_path, enforced=True).decide(request)
        assert enforced.verdict == "allow"

    def test_derived_child_engine_keeps_its_own_write_root(self, tmp_path: Path) -> None:
        root_engine = PermissionEngine(boundary=BoundaryType(workspace=tmp_path))
        child_boundary = BoundaryType(workspace=tmp_path, write_root=_private(tmp_path, "worker"))
        child_engine = root_engine.derive_child(boundary=child_boundary)
        assert child_engine.boundary.write_root == _private(tmp_path, "worker")
        assert (
            child_engine.decide(
                AccessRequest(tool_name="write_file", action="write", paths=(str(tmp_path / "x.txt"),))
            ).verdict
            == "deny"
        )
        assert (
            child_engine.decide(
                AccessRequest(
                    tool_name="write_file",
                    action="write",
                    paths=(str(_private(tmp_path, "worker") / "ok.txt"),),
                )
            ).verdict
            == "allow"
        )


class TestSandboxPolicyWriteIsolation:
    def test_policy_writable_roots_only_contain_private_dir(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        private = _private(ws, "worker")
        policy = policy_for(
            BoundaryType(workspace=ws, write_root=private),
            granted_paths=(str(tmp_path / "granted.txt"),),
            extra_roots=(tmp_path / "spill",),
        )
        assert private in policy.writable_roots
        assert normalize(ws) not in policy.writable_roots
        assert normalize(tmp_path / "granted.txt") not in policy.writable_roots
        assert normalize(tmp_path / "spill") not in policy.writable_roots
        # 读范围仍然包含工作区与私有目录
        assert normalize(ws) in policy.readable_roots
        assert private in policy.readable_roots

    def test_user_temp_root_never_makes_workspace_writable_under_isolation(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        private = _private(ws, "worker")
        # 工作区在用户临时根之外：保留 USER_TEMP_ROOT
        normal = policy_for(BoundaryType(workspace=Path("/tmp/meteor-ws"), write_root=Path("/tmp/meteor-ws/.meteor/agents/a")))
        assert USER_TEMP_ROOT in normal.writable_roots
        assert normalize(Path("/tmp/meteor-ws")) not in normal.writable_roots
        # 工作区落在用户临时根里（例如 pytest 的 tmp_path）：不能放行整个临时根
        under_temp = policy_for(BoundaryType(workspace=USER_TEMP_ROOT / "m-iso-ws", write_root=USER_TEMP_ROOT / "m-iso-ws" / ".meteor" / "agents" / "a"))
        assert USER_TEMP_ROOT not in under_temp.writable_roots
        assert private in policy_for(BoundaryType(workspace=ws, write_root=private)).writable_roots

    def test_read_only_wins_over_write_root(self, tmp_path: Path) -> None:
        policy = policy_for(
            BoundaryType(workspace=tmp_path, mode="read-only", write_root=_private(tmp_path, "w"))
        )
        assert policy.writable_roots == ()

    def test_danger_full_access_with_write_root_is_still_narrowed(self, tmp_path: Path) -> None:
        private = _private(tmp_path, "worker")
        policy = policy_for(
            BoundaryType(
                workspace=tmp_path, mode="danger-full-access", write_root=private
            )
        )
        assert Path("/") not in policy.writable_roots
        assert private in policy.writable_roots


# --------------------------------------------------------------------------- #
# 真实 run_agent：写隔离、读零打扰、changes 扫描、父合并
# --------------------------------------------------------------------------- #


class TestDelegateWriteIsolationE2E:
    async def test_child_cannot_write_main_workspace_but_parent_can(
        self, tmp_path: Path
    ) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call("试着写 shared.txt"),
                        {
                            "tool_calls": [
                                {
                                    "id": "p-write",
                                    "name": "write_file",
                                    "arguments": {"path": "shared.txt", "content": "父写的\n"},
                                }
                            ]
                        },
                        {"text": "父完成"},
                    ]
                ),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "shared.txt", "content": "子写的\n"},
                                }
                            ]
                        },
                        {"text": "写不了主工作区。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("写文件")

        await run_agent(root, turn_id="t-root")

        blocks = _tool_blocks(root)
        assert blocks[0].tool_call_id == "c-delegate"
        child_block = next(
            e.result
            for e in root.log.all_events()
            if isinstance(e, ToolResultEvent) and e.agent_id == "researcher"
        )
        assert child_block.is_error
        assert "写隔离" in child_block.content or "read-only" in child_block.content
        # 反向验证：父对同一个路径的写操作成功
        assert blocks[1].tool_call_id == "p-write" and not blocks[1].is_error
        assert (tmp_path / "shared.txt").read_text(encoding="utf-8") == "父写的\n"

    async def test_child_reads_workspace_with_zero_approval(self, tmp_path: Path) -> None:
        (tmp_path / "notes.md").write_text("工作区里的内容\n", encoding="utf-8")
        approver = RecordingApprover()
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("读 notes.md"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-read",
                                    "name": "read_file",
                                    "arguments": {"path": "notes.md"},
                                }
                            ]
                        },
                        {"text": "读到了。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path, approver=approver)
        root.add_user_message("委派读文件")

        await run_agent(root, turn_id="t-root")

        child_read = next(
            e.result
            for e in root.log.all_events()
            if isinstance(e, ToolResultEvent) and e.agent_id == "researcher"
        )
        assert not child_read.is_error
        assert "工作区里的内容" in child_read.content
        assert approver.requests == [], "读工作区是边界内，零打扰"

    async def test_returned_changes_match_private_dir_files_item_by_item(
        self, tmp_path: Path
    ) -> None:
        expected = {
            ".meteor/agents/researcher/a.txt",
            ".meteor/agents/researcher/sub/b.txt",
        }
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("写两个文件"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "w1",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/a.txt",
                                        "content": "a\n",
                                    },
                                },
                                {
                                    "id": "w2",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/sub/b.txt",
                                        "content": "b\n",
                                    },
                                },
                            ]
                        },
                        {"text": "我编了个清单：fake.txt"},  # 模型自报不可信
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("写文件")

        await run_agent(root, turn_id="t-root")

        block = _tool_blocks(root)[0]
        assert block.metadata is not None
        changes = block.metadata["changes"]
        assert set(changes) == expected
        # 与目录里的实际文件逐条一致
        actual = {
            path.relative_to(tmp_path).as_posix()
            for path in (tmp_path / ".meteor").rglob("*")
            if path.is_file()
        }
        assert set(changes) == actual
        assert "fake.txt" not in "\n".join(changes), "清单来自目录扫描，不靠模型自报"
        assert all(item.startswith(".meteor/agents/researcher/") for item in changes)

    @requires_seatbelt
    async def test_bash_write_inside_private_dir_appears_in_changes(
        self, tmp_path: Path
    ) -> None:
        """bash 写私有目录不进 ``file_write`` 事件，但目录扫描会把它列进 changes。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("用 bash 写"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "b1",
                                    "name": "bash",
                                    "arguments": {
                                        "command": "echo via-bash > .meteor/agents/researcher/out.txt"
                                    },
                                }
                            ]
                        },
                        {"text": "写好了。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        # 用真实沙箱接线（readonly_enforced=True，bash 边界内放行）
        wire_sandbox(root)
        wire_permissions(root, workspace=tmp_path, rules_path=tmp_path / "no-rules.toml")
        root.add_user_message("跑命令")

        await run_agent(root, turn_id="t-root")

        child_block = next(
            e.result
            for e in root.log.all_events()
            if isinstance(e, ToolResultEvent) and e.agent_id == "researcher"
        )
        assert not child_block.is_error, child_block.content
        block = _tool_blocks(root)[0]
        assert block.metadata is not None
        assert ".meteor/agents/researcher/out.txt" in block.metadata["changes"]
        assert (tmp_path / ".meteor/agents/researcher/out.txt").read_text(
            encoding="utf-8"
        ).strip() == "via-bash"

    @requires_seatbelt
    async def test_child_bash_cannot_write_main_workspace_under_seatbelt(
        self, tmp_path: Path
    ) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("用 bash 写主工作区"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "b1",
                                    "name": "bash",
                                    "arguments": {"command": "echo bad > main.txt"},
                                }
                            ]
                        },
                        {"text": "被沙箱拒绝了。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        wire_sandbox(root)
        wire_permissions(root, workspace=tmp_path, rules_path=tmp_path / "no-rules.toml")
        root.add_user_message("跑命令")

        await run_agent(root, turn_id="t-root")

        child_block = next(
            e.result
            for e in root.log.all_events()
            if isinstance(e, ToolResultEvent) and e.agent_id == "researcher"
        )
        assert child_block.is_error
        assert not (tmp_path / "main.txt").exists()
        assert "写隔离" in child_block.content, "被沙箱拒绝时要说明是写隔离，而不是让模型瞎试"

    async def test_main_workspace_changes_only_after_parent_merges_artifact(
        self, tmp_path: Path
    ) -> None:
        child_content = "子智能体的产物\n"
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call("产出 materials/report.md"),
                        {
                            "tool_calls": [
                                {
                                    "id": "p-read",
                                    "name": "read_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/materials/report.md"
                                    },
                                },
                                {
                                    "id": "p-merge",
                                    "name": "write_file",
                                    "arguments": {"path": "merged.md", "content": child_content},
                                },
                            ]
                        },
                        {"text": "已合并产物。"},
                    ]
                ),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/materials/report.md",
                                        "content": child_content,
                                    },
                                }
                            ]
                        },
                        {"text": "产物已写入。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("委派并合并")

        await run_agent(root, turn_id="t-root")

        # 子智能体的改动只在私有目录；主工作区的改动来自父的显式合并步骤
        assert (tmp_path / "merged.md").read_text(encoding="utf-8") == child_content
        child_artifact = tmp_path / ".meteor/agents/researcher/materials/report.md"
        assert child_artifact.read_text(encoding="utf-8") == child_content
        events = root.log.all_events()
        side_effects = [e for e in events if isinstance(e, SideEffectEvent)]
        assert all(e.agent_id == "researcher" for e in side_effects if "report.md" in e.target)
        assert any(e.agent_id == "root" and "merged.md" in e.target for e in side_effects)
        delegate_result = next(
            e for e in events if isinstance(e, ToolResultEvent) and e.name == "delegate"
        )
        merge_effect = next(
            e
            for e in side_effects
            if e.agent_id == "root" and "merged.md" in e.target
        )
        assert merge_effect.seq > delegate_result.seq, "父合并发生在收到子回传之后"
        parent_read = next(
            e
            for e in events
            if isinstance(e, ToolResultEvent) and e.result.tool_call_id == "p-read"
        )
        assert not parent_read.result.is_error
        assert child_content.strip() in parent_read.result.content

    async def test_child_system_prompt_discloses_writable_private_dir(
        self, tmp_path: Path
    ) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("子任务"), {"text": "父完成"}]),
                "researcher": parse_replies([{"text": "完成"}]),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("父任务")

        await run_agent(root, turn_id="t-root")

        child_request = provider.requests["researcher"][0].request
        child_env = next(s.content for s in child_request.system if s.name == "environment")
        assert "可写目录" in child_env
        assert str(_private(tmp_path, "researcher")) in child_env
        root_request = provider.requests["root"][0].request
        root_env = next(s.content for s in root_request.system if s.name == "environment")
        assert "可写目录" not in root_env, "根智能体没有写收窄，不宣告私有目录"

    async def test_unsafe_child_name_is_rejected_with_readable_error(
        self, tmp_path: Path
    ) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [_delegate_call("任务", name="../evil"), {"text": "父收到拒绝"}]
                )
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("派子智能体")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父收到拒绝"
        block = _tool_blocks(root)[0]
        assert block.is_error and "委派被拒绝" in block.content
        assert not (tmp_path.parent / "evil").exists()
        assert root.children == []

    async def test_residual_same_id_is_cleared_before_spawn_and_excluded_from_changes(
        self, tmp_path: Path
    ) -> None:
        stale_dir = prepare_private_dir(tmp_path, "researcher")
        (stale_dir / "stale.txt").write_text("上一轮残留\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("写 fresh.txt"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "w1",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/fresh.txt",
                                        "content": "new\n",
                                    },
                                }
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("任务")

        await run_agent(root, turn_id="t-root")

        block = _tool_blocks(root)[0]
        assert block.metadata is not None
        assert block.metadata["changes"] == (".meteor/agents/researcher/fresh.txt",)
        assert not (stale_dir / "stale.txt").exists(), "异常中断残留要在派生时清掉"


# --------------------------------------------------------------------------- #
# 清理策略：会话关闭与孤儿回收
# --------------------------------------------------------------------------- #


class TestSessionCleanupPolicy:
    async def test_session_close_cleans_private_dirs_and_containers(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        provider = ScriptedProvider({})
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=_tools(),
            state_dir=tmp_path / "state",
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=BoundaryType(workspace=ws),
            ),
        )
        try:
            child = spawn_inherited_child(startup.agent, "worker")
            private = child.spec.boundary.write_root
            assert private is not None and private.is_dir()
            (private / "artifact.txt").write_text("保留到会话关闭\n", encoding="utf-8")
        finally:
            startup.close()

        assert not (ws / ".meteor/agents/worker").exists()
        assert not (ws / ".meteor/agents").exists()
        assert not (ws / ".meteor").exists()

    def test_session_close_cleans_orphan_private_dirs_from_abnormal_session(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=ScriptedProvider({}),
            tools=_tools(),
            state_dir=tmp_path / "state",
        )
        orphan = prepare_private_dir(ws, "orphan-from-crash")
        (orphan / "left.txt").write_text("残留\n", encoding="utf-8")
        try:
            assert (ws / ".meteor/agents/orphan-from-crash").is_dir()
        finally:
            startup.close()
        assert not (ws / ".meteor").exists(), "异常中断的残留由会话关闭的孤儿回收统一处理"

    def test_session_close_also_runs_when_tree_cleanup_fails(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=ScriptedProvider({}),
            tools=_tools(),
            state_dir=tmp_path / "state",
        )
        prepare_private_dir(ws, "worker")
        startup.agent.cleanup.register(lambda reason: (_ for _ in ()).throw(RuntimeError("boom")))
        try:
            startup.close()
        except Exception:
            pass
        # cleanup_private_dirs 在 finally 里，仍应执行
        assert not (ws / ".meteor/agents/worker").exists()


# --------------------------------------------------------------------------- #
# 写前快照与撤销（D18）
# --------------------------------------------------------------------------- #


class TestSnapshotAndUndo:
    def _store(self, tmp_path: Path) -> SnapshotStore:
        return SnapshotStore(tmp_path / "snapshots")

    async def test_child_private_dir_write_records_snapshot_and_is_undoable(
        self, tmp_path: Path
    ) -> None:
        store = self._store(tmp_path)
        provider = ScriptedProvider(
            {
                "child": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-w1",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/child/out.txt",
                                        "content": "v1\n",
                                    },
                                }
                            ]
                        },
                        {"text": "写完"},
                    ]
                )
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path)
        root.snapshot_store = store
        child = spawn_inherited_child(root, "child")
        assert child.snapshot_store is store
        assert child.spec.boundary.write_root == _private(tmp_path, "child")
        child.add_user_message("写文件")

        await run_agent(child, turn_id="t-child")

        target = _private(tmp_path, "child") / "out.txt"
        assert target.read_text(encoding="utf-8") == "v1\n"
        snapshots = [e for e in child.log.events_for("child") if isinstance(e, SnapshotEvent)]
        assert snapshots and snapshots[0].path == target
        effects = [
            e for e in child.log.events_for("child") if isinstance(e, SideEffectEvent)
        ]
        assert effects and effects[0].reversible and effects[0].snapshot_ref

        # D18：撤销只作用于该智能体自己的副作用
        child.undo(last_n=1)
        assert not target.exists(), "新建的文件撤销后应被删除"

    async def test_root_undo_does_not_touch_child_private_file_and_vice_versa(
        self, tmp_path: Path
    ) -> None:
        store = self._store(tmp_path)
        (tmp_path / "root.txt").write_text("root-v1\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "r-w",
                                    "name": "write_file",
                                    "arguments": {"path": "root.txt", "content": "root-v2\n"},
                                }
                            ]
                        },
                        {"text": "根写完"},
                    ]
                ),
                "child": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-w",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/child/out.txt",
                                        "content": "child-v2\n",
                                    },
                                }
                            ]
                        },
                        {"text": "子写完"},
                    ]
                ),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=tmp_path)
        root.snapshot_store = store
        child = spawn_inherited_child(root, "child")
        root.add_user_message("根写")
        child.add_user_message("子写")
        await run_agent(root, turn_id="t-root")
        await run_agent(child, turn_id="t-child")

        child_file = _private(tmp_path, "child") / "out.txt"
        root.undo(last_n=1)
        assert (tmp_path / "root.txt").read_text(encoding="utf-8") == "root-v1\n"
        assert child_file.read_text(encoding="utf-8") == "child-v2\n", "撤根不动子的私有目录写入"

        child.undo(last_n=1)
        assert not child_file.exists()
        assert (tmp_path / "root.txt").read_text(encoding="utf-8") == "root-v1\n"


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归
# --------------------------------------------------------------------------- #


class TestRecoveryAndForkRegression:
    async def test_session_with_private_isolation_restores_and_forks(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        tools = _tools()

        def _wire(agent: Any, info: Any) -> None:
            wire_sandbox(agent)
            wire_permissions(
                agent,
                workspace=ws,
                session=info,
                rules_path=tmp_path / "no-rules.toml",
            )

        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [_delegate_call("产出 out.txt", name="researcher"), {"text": "父完成"}]
                ),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "w1",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/out.txt",
                                        "content": "一份产物\n",
                                    },
                                }
                            ]
                        },
                        {"text": "完成"},
                    ]
                ),
            }
        )
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=tools,
            state_dir=state,
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=BoundaryType(workspace=ws),
                budget=Budget(max_steps=10),
            ),
        )
        info = startup.info
        try:
            _wire(startup.agent, info)
            startup.agent.add_user_message("委派")
            result = await run_agent(startup.agent, turn_id="t1")
            assert result.text == "父完成"
            block = _tool_blocks(startup.agent)[0]
            assert block.metadata is not None
            assert block.metadata["changes"] == (".meteor/agents/researcher/out.txt",)
            assert not (ws / "out.txt").exists()
            assert (ws / ".meteor/agents/researcher/out.txt").is_file()
        finally:
            startup.close()
        assert not (ws / ".meteor").exists(), "会话关闭清理私有目录"

        # 恢复：在新进程里继续委派，新子的私有目录照常工作
        restore_provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [_delegate_call("恢复后产出", name="researcher-r"), {"text": "恢复后答"}]
                ),
                "researcher-r": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "rw",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher-r/restored.txt",
                                        "content": "恢复\n",
                                    },
                                }
                            ]
                        },
                        {"text": "恢复完成"},
                    ]
                ),
            }
        )
        restored = resume_session(
            info.session_id,
            provider=restore_provider,
            tools=tools,
            state_dir=state,
        )
        try:
            _wire(restored.agent, restored.info)
            restored.agent.add_user_message("恢复任务")
            restored_result = await run_agent(restored.agent, turn_id="t2")
            assert restored_result.text == "恢复后答"
            # 恢复的句柄先看到前缀里那次的 delegate 结果，新一次在它后面
            rblock = _tool_blocks(restored.agent)[-1]
            assert rblock.metadata is not None
            assert rblock.metadata["changes"] == (".meteor/agents/researcher-r/restored.txt",)
            assert not (ws / "restored.txt").exists()
        finally:
            restored.close()
        assert not (ws / ".meteor").exists()

        # 分叉：同样能委派并写私有目录，主工作区不被动
        fork_provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [_delegate_call("分叉后产出", name="researcher-f"), {"text": "分叉后答"}]
                ),
                "researcher-f": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "fw",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher-f/forked.txt",
                                        "content": "分叉\n",
                                    },
                                }
                            ]
                        },
                        {"text": "分叉完成"},
                    ]
                ),
            }
        )
        forked = fork_session(
            info,
            ForkPoint.before_user_message(1),
            provider=fork_provider,
            tools=tools,
            state_dir=state,
        )
        try:
            _wire(forked.agent, forked.info)
            forked.agent.add_user_message("分叉任务")
            forked_result = await run_agent(forked.agent, turn_id="tf")
            assert forked_result.text == "分叉后答"
            fblock = _tool_blocks(forked.agent)[0]
            assert fblock.metadata is not None
            assert fblock.metadata["changes"] == (".meteor/agents/researcher-f/forked.txt",)
            assert not (ws / "forked.txt").exists()
        finally:
            forked.close()
        assert not (ws / ".meteor").exists()
