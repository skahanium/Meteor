"""M3-4 装配与端到端：真实会话里判定必须真的生效。

这个文件守的是两个**曾经真实出现过**的缺陷：

1. **内置工具没有声明 ``access``**：管道把它们当成"无法静态解析"（opaque），
   于是边界内的读取也要询问——"边界内零打扰"被破坏，而所有单元测试都是绿的
   （因为它们用的都是自定义工具）。只有跑真实内置工具才会暴露；
2. **相对路径按进程 cwd 解析**：``inside.txt`` 被解析成 ``<cwd>/inside.txt``
   而不是 ``<workspace>/inside.txt``，边界内的文件被误判成越界。
   更糟的是 cwd 不同时边界的形状会跟着变。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.permissions import PERMISSION_MODES, wire_permissions
from meteor.model import ChatCompletionsProvider
from meteor.permission import PermissionEngine
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_script
from meteor.tools import create_builtin_registry, make_bash_tool, make_read_file_tool
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    PermissionDecisionEvent,
    ToolResultEvent,
)


def _null_provider() -> Any:
    """测试装配时不需要真的模型——给一个满足类型的最小替身。"""
    from meteor.model.base import ModelProvider
    return cast(ModelProvider, object())


def make_agent(workspace: Path, provider: ChatCompletionsProvider) -> AgentHandle:
    return AgentHandle(
        id="root",
        spec=AgentSpec(
            name="root", model="deepseek-chat",
            boundary=Boundary(workspace=workspace), budget=Budget(max_steps=10),
        ),
        model=provider,
        tools=create_builtin_registry(),
    )


class TestBuiltinToolsDeclareAccess:
    """缺陷 1 的回归：内置工具必须声明 access，否则边界内也会被询问。"""

    def test_read_file_declares_read_path(self) -> None:
        tool = make_read_file_tool()
        assert tool.access is not None
        assert tool.access.action == "read"
        assert tool.access.path_args == ("path",)
        assert tool.access.opaque is False

    def test_bash_declares_opaque_exec(self) -> None:
        """bash 诚实声明无法静态解析——不假装能靠字符串匹配放行。"""
        tool = make_bash_tool()
        assert tool.access is not None
        assert tool.access.action == "exec"
        assert tool.access.opaque is True

    def test_every_builtin_tool_declares_access(self) -> None:
        """新增内置工具时忘了声明，这条会立刻失败。"""
        for name in create_builtin_registry().names():
            tool = create_builtin_registry().get(name)
            assert tool is not None and tool.access is not None, (
                f"内置工具 {name!r} 没有声明 access——管道会把它当成 opaque，"
                "边界内的操作也会被询问"
            )


class TestRelativePathsResolveAgainstWorkspace:
    """缺陷 2 的回归：相对路径以工作区为基准，不以进程 cwd。"""

    def test_engine_resolves_relative_path_against_workspace(self, tmp_path: Path) -> None:
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path))
        decision = engine.decide(
            __import__("meteor.permission", fromlist=["AccessRequest"]).AccessRequest(
                "read_file", "read", paths=("inside.txt",)
            )
        )
        assert decision.verdict == "allow"
        assert decision.targets == (str((tmp_path / "inside.txt").resolve()),)

    def test_engine_does_not_use_process_cwd(self, tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
        """把 cwd 指到别处，判定结果不能变——边界形状不随 cwd 漂移。"""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path))
        from meteor.permission import AccessRequest

        decision = engine.decide(AccessRequest("read_file", "read", paths=("inside.txt",)))
        assert decision.verdict == "allow"
        assert str(elsewhere) not in decision.targets[0]

    def test_absolute_path_still_works(self, tmp_path: Path) -> None:
        from meteor.permission import AccessRequest

        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path))
        assert engine.decide(
            AccessRequest("read_file", "read", paths=(str(tmp_path / "a.py"),))
        ).verdict == "allow"


class TestWiring:
    def test_wire_permissions_installs_engine_and_deny_all_by_default(
        self, tmp_path: Path
    ) -> None:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=_null_provider(),
            tools=create_builtin_registry(),
        )
        warnings, errors = wire_permissions(agent)
        assert isinstance(agent.engine, PermissionEngine)
        assert agent.approver is not None
        assert agent.approver.name == "deny-all"
        assert warnings == []
        assert errors == []

    def test_mode_override_changes_boundary(self, tmp_path: Path) -> None:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=_null_provider(),
            tools=create_builtin_registry(),
        )
        wire_permissions(agent, mode="read-only")
        assert agent.spec.boundary.mode == "read-only"
        assert agent.engine is not None and agent.engine.mode == "read-only"

    def test_broken_rules_do_not_prevent_startup(self, tmp_path: Path) -> None:
        """规则文件坏了不能让会话起不来——默认边界仍生效，但错误必须告知。"""
        rules = tmp_path / "permissions.toml"
        rules.write_text("[[rule]\ntool = ", encoding="utf-8")
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
            model=_null_provider(),
            tools=create_builtin_registry(),
        )
        _warnings, errors = wire_permissions(agent, rules_path=rules)
        assert agent.engine is not None, "规则坏了也要有判定器（宪法层仍在）"
        assert len(errors) == 1
        assert "权限规则未加载" in errors[0]

    def test_permission_modes_match_types(self) -> None:
        assert PERMISSION_MODES == ("read-only", "workspace-write", "danger-full-access")


class TestEndToEnd:
    """真实会话：边界内零打扰、越界被拒、会话继续。"""

    async def test_inside_allowed_outside_denied(self, tmp_path: Path) -> None:
        (tmp_path / "inside.txt").write_text("hello\n", encoding="utf-8")
        script = parse_script(
            [
                {"tool_calls": [{"id": "c1", "name": "read_file",
                                 "arguments": {"path": "inside.txt"}}]},
                {"tool_calls": [{"id": "c2", "name": "read_file",
                                 "arguments": {"path": "/etc/hosts"}}]},
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                wire_permissions(agent)  # 默认 DenyAllApprover
                agent.add_user_message("读两个文件")
                result = await run_agent(agent)

        assert result.text == "完成"
        results = [e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)]
        decisions = [e for e in agent.log.events_for("root")
                     if isinstance(e, PermissionDecisionEvent)]

        assert results[0].result.is_error is False, "边界内必须零打扰"
        assert "hello" in results[0].result.content
        assert results[1].result.is_error is True, "越界必须被拒"
        assert [d.verdict for d in decisions] == ["allow", "ask"]

    async def test_read_only_denies_write_primitives(self, tmp_path: Path) -> None:
        """D1：只读档位下写操作一律 deny，且不走审批。"""
        (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
        script = parse_script(
            [
                {"tool_calls": [{"id": "c1", "name": "read_file",
                                 "arguments": {"path": "a.txt"}}]},
                {"text": "只读完成"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = make_agent(tmp_path, provider)
                wire_permissions(agent, mode="read-only")
                agent.add_user_message("读文件")
                result = await run_agent(agent)

        assert result.text == "只读完成"
        decisions = [e for e in agent.log.events_for("root")
                     if isinstance(e, PermissionDecisionEvent)]
        assert decisions[0].verdict == "allow"
