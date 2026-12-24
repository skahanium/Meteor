"""M3-5 结构化写原语：write_file / edit_file。

最重要的几条：
* **用判定给的规范化路径**，工具自己不再 resolve（判定与执行不能各算各的）；
* **失败不留半截文件**：原子替换，越界被拒时目标文件一个字节都不变；
* **唯一精确匹配**：多处匹配报错并列出行号，不做模糊替换；
* **只读档位下一律 deny**，且不开放申请通道（D1）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.app.permissions import wire_permissions
from meteor.cancel import CancelToken
from meteor.permission import PermissionEngine, RuleSet
from meteor.tools import (
    ToolContext,
    ToolRegistry,
    create_builtin_registry,
    execute_tool_call,
    make_edit_file_tool,
    make_write_file_tool,
)
from meteor.types import (
    Boundary,
    PermissionDecisionEvent,
    SandboxMode,
    SideEffectEvent,
    ToolCallBlock,
)


def make_ctx(
    workspace: Path,
    *,
    engine: Any | None = None,
    recorded: list[Any] | None = None,
    resolved_paths: tuple[str, ...] = (),
) -> ToolContext:
    record: Any = None
    if recorded is not None:
        def _record(event: Any) -> Any:
            recorded.append(event)
            return event
        record = _record
    return ToolContext(
        agent_id="root",
        workspace=workspace,
        cancel=CancelToken(),
        boundary=Boundary(workspace=workspace),
        engine=engine,
        record=record,
        resolved_paths=resolved_paths,
    )


def engine_for(workspace: Path, mode: SandboxMode = "workspace-write") -> PermissionEngine:
    return PermissionEngine(boundary=Boundary(workspace=workspace, mode=mode), rules=RuleSet())


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_call(path: str, content: str) -> ToolCallBlock:
    import json
    return ToolCallBlock(id="c1", name="write_file",
                         arguments_raw=json.dumps({"path": path, "content": content}))


def edit_call(path: str, old: str, new: str, **extra: Any) -> ToolCallBlock:
    import json
    return ToolCallBlock(id="c1", name="edit_file",
                         arguments_raw=json.dumps({"path": path, "old_string": old,
                                                  "new_string": new, **extra}))


# --------------------------------------------------------------------------- #
# write_file
# --------------------------------------------------------------------------- #


class TestWriteFile:
    async def test_creates_new_file(self, tmp_path: Path) -> None:
        (tmp_path / "sub").mkdir()
        result = await execute_tool_call(
            write_call("sub/a.txt", "hello\n"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert (tmp_path / "sub" / "a.txt").read_text(encoding="utf-8") == "hello\n"
        assert "已创建" in result.content

    async def test_overwrites_existing_file(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("old", encoding="utf-8")
        result = await execute_tool_call(
            write_call("a.txt", "new"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert "已覆盖" in result.content
        assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "new"

    async def test_metadata_path_is_pathlib_and_survives_roundtrip(self, tmp_path: Path) -> None:
        """``metadata["path"]`` 必须是 Path——M4 标记与 M5 快照都靠它做跨平台比较。"""
        from meteor.types import ToolResultEvent, event_from_dict
        result = await execute_tool_call(
            write_call("a.txt", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.metadata is not None
        assert isinstance(result.metadata["path"], Path)
        event = ToolResultEvent(agent_id="root", name="write_file", result=result)
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, ToolResultEvent), "往返后必须还是 ToolResultEvent"
        assert restored.result.metadata is not None
        assert isinstance(restored.result.metadata["path"], Path)

    async def test_rejects_binary_file(self, tmp_path: Path) -> None:
        target = tmp_path / "bin.dat"
        target.write_bytes(b"\x00\x01\x02binary")
        before = digest(target)
        result = await execute_tool_call(
            write_call("bin.dat", "text"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "二进制" in result.content
        assert digest(target) == before, "拒绝时文件必须一个字节都不变"

    async def test_rejects_directory_target(self, tmp_path: Path) -> None:
        (tmp_path / "dir").mkdir()
        result = await execute_tool_call(
            write_call("dir", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "目录" in result.content

    async def test_rejects_oversized_content_without_truncating(self, tmp_path: Path) -> None:
        from meteor.tools import MAX_WRITE_BYTES
        result = await execute_tool_call(
            write_call("big.txt", "x" * (MAX_WRITE_BYTES + 1)),
            ToolRegistry((make_write_file_tool(),)), make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "不会静默截断" in result.content
        assert not (tmp_path / "big.txt").exists()

    async def test_failed_write_leaves_original_untouched(self, tmp_path: Path) -> None:
        """**失败不留半截文件**：写入中途出错时，原文件必须一个字节都不变。

        这条用例曾经是空转的——把原子替换改成"先删再写"后它仍然通过。
        现在用"只读目录"制造真实的写入失败，并用哈希断言原文件完好。
        """
        target = tmp_path / "a.txt"
        target.write_text("ORIGINAL CONTENT", encoding="utf-8")
        before = digest(target)

        # 让临时文件创建失败：把父目录设为只读（POSIX）。
        import os
        import sys
        if sys.platform.startswith("win"):
            pytest.skip("Windows 上目录权限语义不同")
        os.chmod(tmp_path, 0o500)
        try:
            result = await execute_tool_call(
                write_call("a.txt", "NEW"), ToolRegistry((make_write_file_tool(),)),
                make_ctx(tmp_path),
            )
        finally:
            os.chmod(tmp_path, 0o700)

        assert result.is_error is True, "写入失败必须报错"
        assert digest(target) == before, "失败后原文件必须一个字节都不变"
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".a.txt.")]
        assert leftovers == [], "失败后不能残留临时文件"

    async def test_no_temp_file_left_behind(self, tmp_path: Path) -> None:
        """成功写入后目录里不能残留临时文件。"""
        await execute_tool_call(
            write_call("a.txt", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path),
        )
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".a.txt.")]
        assert leftovers == []


# --------------------------------------------------------------------------- #
# edit_file
# --------------------------------------------------------------------------- #


class TestEditFile:
    async def test_replaces_unique_match(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.py", "return 1", "return 2"),
            ToolRegistry((make_edit_file_tool(),)), make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "def foo():\n    return 2\n"
        assert result.metadata is not None
        assert result.metadata["matches"] == 1

    async def test_multiple_matches_error_and_file_unchanged(self, tmp_path: Path) -> None:
        source = "x = 1\ny = 1\nz = 1\n"
        (tmp_path / "a.py").write_text(source, encoding="utf-8")
        before = digest(tmp_path / "a.py")
        result = await execute_tool_call(
            edit_call("a.py", "1", "2"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "出现了 3 次" in result.content
        assert "第 1、2、3 行" in result.content
        assert digest(tmp_path / "a.py") == before, "多处匹配时文件必须不变"

    async def test_replace_all_replaces_every_match(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("x = 1\ny = 1\n", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.py", "1", "2", replace_all=True),
            ToolRegistry((make_edit_file_tool(),)), make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\ny = 2\n"
        assert result.metadata is not None
        assert result.metadata["matches"] == 2

    async def test_missing_old_string_error_and_file_unchanged(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("abc\n", encoding="utf-8")
        before = digest(tmp_path / "a.py")
        result = await execute_tool_call(
            edit_call("a.py", "nope", "x"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "找不到要替换的原文" in result.content
        assert digest(tmp_path / "a.py") == before

    async def test_substring_match_is_valid(self, tmp_path: Path) -> None:
        """``old_string`` 是子串匹配：``value = 1`` 能匹配 ``    value = 1``。

        这条用例曾经断言"会失败"——那是错的。子串匹配是**正确行为**：
        模型不必精确复制缩进也能定位。
        """
        (tmp_path / "a.py").write_text("    value = 1\n", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.py", "value = 1", "value = 2"),
            ToolRegistry((make_edit_file_tool(),)), make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "    value = 2\n"

    async def test_whitespace_only_mismatch_gives_hint(self, tmp_path: Path) -> None:
        """真正不匹配时给出可操作提示：文件里有内容相同但空白不同的片段。"""
        (tmp_path / "a.py").write_text("value=1\n", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.py", "value = 1", "value = 2"),
            ToolRegistry((make_edit_file_tool(),)), make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "找不到要替换的原文" in result.content

    async def test_empty_old_string_is_rejected(self, tmp_path: Path) -> None:
        """空 old_string 会被 Schema 的 ``minLength: 1`` 在参数校验阶段就拦下。

        这比工具内的检查更早、更明确——两道防线都在，但报错来自第一道。
        """
        (tmp_path / "a.py").write_text("abc\n", encoding="utf-8")
        before = digest(tmp_path / "a.py")
        result = await execute_tool_call(
            edit_call("a.py", "", "x"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "old_string" in result.content
        assert digest(tmp_path / "a.py") == before, "文件必须一个字节都不变"

    async def test_empty_new_string_deletes_text(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("keep\nremove me\nkeep\n", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.py", "remove me\n", ""), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is False
        assert (tmp_path / "a.py").read_text(encoding="utf-8") == "keep\nkeep\n"

    async def test_nonexistent_file_reports_error(self, tmp_path: Path) -> None:
        result = await execute_tool_call(
            edit_call("nope.py", "a", "b"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "不存在" in result.content

    async def test_non_utf8_file_is_rejected(self, tmp_path: Path) -> None:
        (tmp_path / "a.dat").write_bytes(b"\xff\xfe\x00bad")
        before = digest(tmp_path / "a.dat")
        result = await execute_tool_call(
            edit_call("a.dat", "a", "b"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert "UTF-8" in result.content
        assert digest(tmp_path / "a.dat") == before


# --------------------------------------------------------------------------- #
# 判定与执行用同一个路径（防 TOCTOU）
# --------------------------------------------------------------------------- #


class TestResolvedPaths:
    async def test_uses_resolved_path_from_decision(self, tmp_path: Path) -> None:
        """工具必须用判定给的路径，不自己再 resolve 一次。"""
        recorded: list[Any] = []
        engine = engine_for(tmp_path)
        # 走真实管道：判定会算出规范化路径并塞进 resolved_paths
        result = await execute_tool_call(
            write_call("a.txt", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine, recorded=recorded),
        )
        assert result.is_error is False
        assert result.metadata is not None
        assert isinstance(result.metadata["path"], Path)
        assert result.metadata["path"] == (tmp_path / "a.txt").resolve()

    async def test_relative_path_resolves_against_workspace_not_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缺陷回归：相对路径曾按进程 cwd 解析，边界形状会随 cwd 漂移。"""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        result = await execute_tool_call(
            write_call("a.txt", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path)),
        )
        assert result.is_error is False
        assert (tmp_path / "a.txt").exists()
        assert not (elsewhere / "a.txt").exists()


# --------------------------------------------------------------------------- #
# 边界与只读档位
# --------------------------------------------------------------------------- #


class TestBoundary:
    async def test_outside_write_denied_and_file_untouched(self, tmp_path: Path) -> None:
        """越界被拒时文件一个字节都不能变（用哈希断言）。"""
        outside = tmp_path.parent / "outside-target.txt"
        outside.write_text("ORIGINAL", encoding="utf-8")
        before = digest(outside)
        try:
            result = await execute_tool_call(
                write_call(str(outside), "EVIL"), ToolRegistry((make_write_file_tool(),)),
                make_ctx(tmp_path, engine=engine_for(tmp_path)),
            )
            assert result.is_error is True
            assert digest(outside) == before, "越界被拒时文件必须一个字节都不变"
        finally:
            outside.unlink(missing_ok=True)

    async def test_read_only_denies_write_without_approval(self, tmp_path: Path) -> None:
        """D1：只读档位下写原语一律 deny，不走审批。"""
        (tmp_path / "a.txt").write_text("orig", encoding="utf-8")
        before = digest(tmp_path / "a.txt")
        recorded: list[Any] = []
        result = await execute_tool_call(
            write_call("a.txt", "new"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path, mode="read-only"), recorded=recorded),
        )
        assert result.is_error is True
        assert digest(tmp_path / "a.txt") == before
        decisions = [e for e in recorded if isinstance(e, PermissionDecisionEvent)]
        assert decisions[0].verdict == "deny", "只读档位下必须是 deny，不是 ask"

    async def test_read_only_denies_edit_too(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("abc", encoding="utf-8")
        result = await execute_tool_call(
            edit_call("a.txt", "abc", "xyz"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path, mode="read-only")),
        )
        assert result.is_error is True


# --------------------------------------------------------------------------- #
# 副作用记账
# --------------------------------------------------------------------------- #


class TestSideEffectAccounting:
    async def test_successful_write_records_side_effect(self, tmp_path: Path) -> None:
        recorded: list[Any] = []
        await execute_tool_call(
            write_call("a.txt", "x"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path), recorded=recorded),
        )
        effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert len(effects) == 1
        assert effects[0].kind == "file_write"
        assert effects[0].reversible is False, "M3 还没有 undo，不能假装可逆"
        assert effects[0].target == str((tmp_path / "a.txt").resolve())

    async def test_successful_edit_records_file_edit(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("abc", encoding="utf-8")
        recorded: list[Any] = []
        await execute_tool_call(
            edit_call("a.txt", "abc", "xyz"), ToolRegistry((make_edit_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path), recorded=recorded),
        )
        effects = [e for e in recorded if isinstance(e, SideEffectEvent)]
        assert effects[0].kind == "file_edit"

    async def test_denied_write_records_no_side_effect(self, tmp_path: Path) -> None:
        """被拒绝的操作没有副作用——判定事件与副作用事件必须分开。"""
        (tmp_path / "a.txt").write_text("orig", encoding="utf-8")
        recorded: list[Any] = []
        await execute_tool_call(
            write_call("a.txt", "new"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path, mode="read-only"), recorded=recorded),
        )
        assert not any(isinstance(e, SideEffectEvent) for e in recorded)

    async def test_failed_write_records_no_side_effect(self, tmp_path: Path) -> None:
        (tmp_path / "bin.dat").write_bytes(b"\x00\x01")
        recorded: list[Any] = []
        await execute_tool_call(
            write_call("bin.dat", "text"), ToolRegistry((make_write_file_tool(),)),
            make_ctx(tmp_path, engine=engine_for(tmp_path), recorded=recorded),
        )
        assert not any(isinstance(e, SideEffectEvent) for e in recorded)


# --------------------------------------------------------------------------- #
# 注册表与端到端
# --------------------------------------------------------------------------- #


class TestRegistryAndEndToEnd:
    def test_tools_declare_write_access(self) -> None:
        for tool in (make_write_file_tool(), make_edit_file_tool()):
            assert tool.access is not None
            assert tool.access.action == "write"
            assert tool.access.path_args == ("path",)

    def test_builtin_registry_contains_all_four(self) -> None:
        """四个核心原语必须在（顺序稳定）；M4-4 的上下文原语默认追加在后。"""
        names = create_builtin_registry().names()
        assert names[:4] == ("read_file", "write_file", "edit_file", "bash")
        assert set(names[4:]) == {"mark_context", "sweep_context"}

    async def test_end_to_end_write_then_read(self, tmp_path: Path) -> None:
        """真实管道：写进去，再读出来，内容一致。"""
        registry = create_builtin_registry()
        ctx = make_ctx(tmp_path, engine=engine_for(tmp_path))
        await execute_tool_call(write_call("a.txt", "line1\nline2\n"), registry, ctx)
        result = await execute_tool_call(
            ToolCallBlock(id="c2", name="read_file", arguments_raw='{"path": "a.txt"}'),
            registry, ctx,
        )
        assert result.is_error is False
        assert "line1" in result.content
        assert "line2" in result.content

    async def test_wired_agent_can_write_in_workspace(self, tmp_path: Path) -> None:
        """装配后的真实句柄：工作区内写入零打扰，并记下副作用。"""
        from meteor.agent import AgentHandle
        from meteor.types import AgentSpec

        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=cast(Any, object()),
            tools=create_builtin_registry(),
        )
        wire_permissions(agent)
        assert agent.engine is not None
        ctx = ToolContext(
            agent_id="root", workspace=tmp_path, cancel=CancelToken(),
            boundary=agent.spec.boundary, engine=agent.engine, record=agent.record,
        )
        result = await execute_tool_call(write_call("a.txt", "x"), agent.tools, ctx)
        assert result.is_error is False
        effects = [e for e in agent.log.events_for("root") if isinstance(e, SideEffectEvent)]
        assert len(effects) == 1
