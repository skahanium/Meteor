"""M7-13 自造工具 L2：会话内注册（ADR-0005 / ADR-0026）。

验收点（step-13 施工单）：

* 注册后模型在**后续请求**里能直接调（真实 ``run_agent`` 端到端）；
* 实现是**命令模板**：注册本身不执行任何东西（反向用例），模型也不能借此在 harness
  进程里执行代码；
* 超过上限被拒绝并给出可读原因；淘汰按口径发生且**保顺序稳定**；
* 作用域：A 造的工具**兄弟节点看不到**，后代（哪怕先派生的）看得到；
* L2 工具走**同一条管道**（校验 / 判定 / 记账零特殊分支）；
* 注册 / 摘除各记一条事件，日志仍通过 ``validate_log``；恢复 / 分叉不把自造工具装回去。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import run_agent
from meteor.agent.handle import AgentHandle
from meteor.agent.recovery import TreeAssembly, rebuild_tree
from meteor.agent.self_built import (
    IDLE_TURNS_BEFORE_EVICTION,
    MAX_SELF_BUILT_TOOLS,
    SelfBuiltError,
    begin_self_built_turn,
    is_self_built,
    make_register_tool,
    register_self_built,
    render_command,
    store_of,
    strip_self_built,
)
from meteor.agent.inheritance import spawn_inherited_child
from meteor.agent.tree import spawn_child
from meteor.app.tool_wiring import default_tool_registry
from dataclasses import replace

from meteor.cancel import CancelError, CancelToken
from meteor.hooks.base import HookOutcome, HookPayload, HookRegistry
from meteor.context.log import InMemoryLog
from meteor.context.recovery import validate_log
from meteor.permission import PermissionEngine
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.permission.rules import RuleSet
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from meteor.tools.pipeline import execute_tool_call
from meteor.types import (
    AgentSpawnedEvent,
    HookKind,
    HookPoint,
    AssistantMessageEvent,
    Boundary,
    PermissionDecisionEvent,
    SideEffectEvent,
    ToolCallBlock,
    ToolRegisteredEvent,
    ToolRemovedEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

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


class _ApproveAll:
    """测试用审批器：一律批准请求里的全部目标。

    写隔离下的子智能体在没有第 2 级沙箱时，``exec`` 类调用（含 ``register_tool``）
    一律要人点头——降级不能放宽判定；测试里给它一个必然批准的回答者。
    """

    name = "approve-all"

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(approved=True, targets=request.targets, approver="approve-all")


def _plain_tool(name: str) -> Tool:
    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(content="ok")

    return Tool(
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}},
        execute=execute,
    )


def _root(workspace: Path, *, tools: ToolRegistry | None = None) -> AgentHandle:
    return build_agent(
        ScriptedProvider({}),
        agent_id="root",
        workspace=workspace,
        tools=tools if tools is not None else default_tool_registry(),
    )


def _register(agent: AgentHandle, **overrides: Any) -> Tool:
    payload: dict[str, Any] = {**_COUNT_LINES, **overrides}
    return register_self_built(
        agent,
        name=str(payload["name"]),
        description=str(payload["description"]),
        parameters=dict(payload["parameters"]),
        command=str(payload["command"]),
    )


def _ctx(agent: AgentHandle) -> ToolContext:
    return ToolContext(
        agent_id=agent.id,
        workspace=agent.spec.boundary.workspace,
        cancel=CancelToken(),
        boundary=agent.spec.boundary,
        engine=agent.engine,
        record=agent.record,
        agent=agent,
    )


async def _call(agent: AgentHandle, name: str, args: dict[str, Any]) -> Any:
    """按统一管道执行一次工具调用（与循环里走的是同一个入口）。"""
    return await execute_tool_call(
        ToolCallBlock(id="c1", name=name, arguments_raw=json.dumps(args)),
        agent.tools,
        _ctx(agent),
    )


def _two_agent_log(tmp_path: Path) -> tuple[AgentHandle, InMemoryLog]:
    """根 + 一个子智能体的日志（恢复 / 分叉重建用）。"""
    agent = _root(tmp_path)
    log = InMemoryLog()
    log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
    log.append(
        AgentSpawnedEvent(
            agent_id="root", child_id="kid", child_name="kid", depth=1, max_depth=2, model="m"
        )
    )
    log.append(TurnStartedEvent(agent_id="kid", parent_id="root", turn_id="t2"))
    log.append(TurnFinishedEvent(agent_id="kid", parent_id="root", turn_id="t2", finish_reason="stop"))
    log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
    return agent, log


def _three_agent_log(tmp_path: Path) -> tuple[AgentHandle, InMemoryLog]:
    """根 + 两个子智能体（兄弟作用域用）。"""
    agent = _root(tmp_path)
    log = InMemoryLog()
    log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
    for child_id in ("kid", "sibling"):
        log.append(
            AgentSpawnedEvent(
                agent_id="root",
                child_id=child_id,
                child_name=child_id,
                depth=1,
                max_depth=2,
                model="m",
            )
        )
        log.append(TurnStartedEvent(agent_id=child_id, parent_id="root", turn_id=f"t-{child_id}"))
        log.append(
            TurnFinishedEvent(
                agent_id=child_id, parent_id="root", turn_id=f"t-{child_id}", finish_reason="stop"
            )
        )
    log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
    return agent, log


class TestRegistryApi:
    def test_remove_returns_the_tool_and_keeps_the_order_of_the_rest(self) -> None:
        registry = ToolRegistry((_plain_tool("a"), _plain_tool("b"), _plain_tool("c")))
        removed = registry.remove("b")
        assert removed is not None and removed.name == "b"
        assert registry.names() == ("a", "c"), "移除一项不改动其余项的相对顺序"
        assert registry.remove("不存在") is None

    def test_copy_shares_tools_but_not_the_table(self) -> None:
        registry = ToolRegistry((_plain_tool("a"), _plain_tool("b")))
        clone = registry.copy()
        clone.register(_plain_tool("c"))
        assert registry.names() == ("a", "b"), "副本里的注册不能漏回原表"
        assert clone.names() == ("a", "b", "c")
        assert clone.get("a") is registry.get("a"), "工具对象共享（无状态）"


class TestRegistrationValidation:
    def test_illegal_name_is_refused_with_a_readable_reason(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="不合法"):
            _register(agent, name="Count Lines!")

    def test_name_already_in_the_tool_table_is_refused(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="已被占用"):
            _register(agent, name="bash")

    def test_same_name_twice_on_one_agent_is_refused(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        _register(agent)
        with pytest.raises(SelfBuiltError, match="已被占用"):
            _register(agent)

    def test_same_name_from_another_agent_is_refused_session_wide(self, tmp_path: Path) -> None:
        """自造工具的名字在整个会话里唯一——兄弟节点各造一个同名工具会让事件与账本对不上。"""
        root = _root(tmp_path)
        a = spawn_child(root, "a")
        b = spawn_child(root, "b")
        _register(a)
        with pytest.raises(SelfBuiltError, match="已经注册过"):
            _register(b)

    def test_unsupported_schema_keyword_is_refused_at_registration(self, tmp_path: Path) -> None:
        """不支持的关键字**注册期报错**，不静默放过（模型会拿到一份与实际校验不符的说明书）。"""
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="oneOf"):
            _register(
                agent,
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string", "oneOf": []}},
                },
            )

    def test_undeclared_placeholder_is_refused(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="没有在参数 Schema 里声明"):
            _register(agent, command="wc -l {{path}} {{missing}}")

    def test_non_object_schema_is_refused(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match='"type"'):
            _register(agent, parameters={"type": "string"})

    def test_empty_description_is_refused(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="说明书不能为空"):
            _register(agent, description="   ")

    def test_the_twenty_first_tool_is_refused_with_a_readable_reason(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        for index in range(MAX_SELF_BUILT_TOOLS):
            _register(agent, name=f"tool_{index}")
        with pytest.raises(SelfBuiltError, match=f"上限 {MAX_SELF_BUILT_TOOLS}"):
            _register(agent, name="tool_overflow")

    def test_registration_executes_nothing(self, tmp_path: Path) -> None:
        """反向用例：注册只是把模板存下来——模板里的命令在**调用之前**一行都不跑。"""
        agent = _root(tmp_path)
        marker = tmp_path / "marker.txt"
        tool = _register(agent, name="touch_marker", command="touch marker.txt")
        assert not marker.exists(), "注册期不能执行任何命令"
        assert tool.access is not None and tool.access.action == "exec" and tool.access.opaque

    async def test_meta_tool_rejects_a_python_implementation_field(self, tmp_path: Path) -> None:
        """反向用例：实现只能是命令模板——多塞一个 ``python`` 字段会被参数校验挡下。"""
        agent = _root(tmp_path)
        result = await _call(
            agent,
            "register_tool",
            {**_COUNT_LINES, "python": "import os; os.system('rm -rf /')"},
        )
        assert result.is_error is True
        assert "不允许的额外参数" in result.content
        assert "count_lines" not in agent.tools


class TestCommandTemplate:
    def test_values_are_shell_quoted(self) -> None:
        rendered, error = render_command("echo {{text}}", {"text": "a; touch pwned"})
        assert error is None
        assert "touch pwned" in rendered and rendered.count("'") >= 2, "值必须被 shell 引用"

    async def test_injection_in_an_argument_does_not_run_a_second_command(
        self, tmp_path: Path
    ) -> None:
        agent = _root(tmp_path)
        _register(agent, name="echo_text", parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        }, command="echo {{text}}")
        result = await _call(agent, "echo_text", {"text": "hi; touch pwned.txt"})
        assert result.is_error is False
        assert not (tmp_path / "pwned.txt").exists(), "参数值不能变成额外命令"

    def test_single_braces_stay_literal(self) -> None:
        rendered, error = render_command("awk '{print $1}' {{path}}", {"path": "a.txt"})
        assert error is None
        assert "{print $1}" in rendered

    def test_missing_optional_argument_renders_empty(self) -> None:
        rendered, error = render_command("echo {{text}}", {})
        assert error is None and rendered == "M_text=''; echo \"${M_text}\""

    def test_non_scalar_argument_is_a_readable_error(self) -> None:
        _rendered, error = render_command("echo {{items}}", {"items": ["a", "b"]})
        assert error is not None and "只接受标量" in error


class TestScopeAlongTree:
    def test_root_registration_reaches_every_descendant(self, tmp_path: Path) -> None:
        """根是所有节点的祖先：它造的工具整棵树都能用（含**先派生**的后代，注册时沿子树传播）。"""
        root = _root(tmp_path)
        a = spawn_child(root, "a")
        b = spawn_child(root, "b")
        grandchild = spawn_child(a, "a1")

        _register(root)

        for handle in (root, a, b, grandchild):
            assert "count_lines" in handle.tools

    def test_siblings_do_not_see_each_others_tools(self, tmp_path: Path) -> None:
        """作用域：A 造的工具只有 A 与它的后代能用，兄弟节点看不到。"""
        root = _root(tmp_path)
        a = spawn_child(root, "a")
        b = spawn_child(root, "b")
        grandchild = spawn_child(a, "a1")

        _register(a)

        assert "count_lines" in a.tools
        assert "count_lines" in grandchild.tools, "后代能用"
        assert "count_lines" not in b.tools, "兄弟节点看不到"
        assert "count_lines" not in root.tools, "也不自动共享给父"


class TestEviction:
    def test_idle_tool_is_evicted_at_a_turn_boundary(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        _register(agent)
        before = agent.tools.names()

        # 注册那一轮算"用过"；之后连续 6 轮没调用，在第 7 轮开始的边界摘除。
        for _ in range(IDLE_TURNS_BEFORE_EVICTION + 1):
            begin_self_built_turn(agent)

        assert "count_lines" not in agent.tools, "连续 6 轮没被调用 → 摘除"
        assert agent.tools.names() == before[:-1], "其余项的相对顺序不变"
        removed = [e for e in agent.log.all_events() if isinstance(e, ToolRemovedEvent)]
        assert len(removed) == 1
        assert removed[0].tool_name == "count_lines"
        assert removed[0].idle_turns == IDLE_TURNS_BEFORE_EVICTION
        assert validate_log(agent.log.all_events()) == []

    async def test_a_used_tool_is_not_evicted(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
        agent = _root(tmp_path)
        _register(agent)
        for _ in range(IDLE_TURNS_BEFORE_EVICTION - 1):
            begin_self_built_turn(agent)
        result = await _call(agent, "count_lines", {"path": "a.txt"})
        assert result.is_error is False, result.content
        for _ in range(IDLE_TURNS_BEFORE_EVICTION - 1):
            begin_self_built_turn(agent)
        assert "count_lines" in agent.tools, "被调用过的工具从调用那一轮重新计数"

    def test_a_descendants_turn_boundary_does_not_evict_the_owners_tool(
        self, tmp_path: Path
    ) -> None:
        """轮次按拥有者自己计：子智能体跑多少轮都不能把父的工具淘汰掉。"""
        root = _root(tmp_path)
        child = spawn_child(root, "a")
        _register(root)
        for _ in range(IDLE_TURNS_BEFORE_EVICTION + 2):
            begin_self_built_turn(child)
        assert "count_lines" in root.tools, "子智能体的轮次不能把父的工具从轮次中间抽走"

    def test_owners_turn_boundary_removes_it_from_descendants_too(self, tmp_path: Path) -> None:
        root = _root(tmp_path)
        child = spawn_child(root, "a")
        _register(root)
        for _ in range(IDLE_TURNS_BEFORE_EVICTION + 1):
            begin_self_built_turn(root)
        assert "count_lines" not in root.tools
        assert "count_lines" not in child.tools

    def test_eviction_keeps_the_relative_order_of_the_rest(self, tmp_path: Path) -> None:
        """多工具时摘掉中间那一项，其余项的相对顺序不变（不是"一定在尾部"）。"""
        agent = _root(tmp_path)
        for name in ("t1", "t2", "t3"):
            _register(agent, name=name, command="true")
        before = agent.tools.names()
        for _ in range(IDLE_TURNS_BEFORE_EVICTION - 1):
            begin_self_built_turn(agent)
        store = store_of(agent)
        store.mark_used(store.entries["t2"])  # t2 在这一轮刚被调用过
        for _ in range(2):
            begin_self_built_turn(agent)
        after = agent.tools.names()
        assert "t2" in after and "t1" not in after and "t3" not in after
        assert after == tuple(name for name in before if name in {"t2"} or name not in {"t1", "t3"})


class TestEndToEnd:
    async def test_register_then_call_in_the_next_request(self, tmp_path: Path) -> None:
        """真实 ``run_agent``：第一步注册，第二步请求里就带上了新工具并真的调它。"""
        (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"tool_calls": [{"name": "register_tool", "arguments": _COUNT_LINES}]},
                        {"tool_calls": [{"name": "count_lines", "arguments": {"path": "a.txt"}}]},
                        {"text": "数完了"},
                    ]
                )
            }
        )
        agent = build_agent(
            provider, agent_id="root", workspace=tmp_path, tools=default_tool_registry()
        )
        agent.add_user_message("注册一个工具并用它数行数")

        result = await run_agent(agent)

        assert result.text == "数完了"
        second_request = provider.requests["root"][1].request
        assert any(spec.name == "count_lines" for spec in second_request.tools), (
            "注册后的**下一次请求**就要带上这个工具"
        )
        tool_results = [
            event
            for event in agent.log.events_for("root")
            if isinstance(event, ToolResultEvent)
        ]
        assert any("a.txt" in event.result.content for event in tool_results), "命令真的跑了"
        assert any(
            isinstance(event, ToolRegisteredEvent) for event in agent.log.all_events()
        )
        assert validate_log(agent.log.all_events()) == []

    async def test_registration_invalidates_the_prefix_cache_exactly_once(
        self, tmp_path: Path
    ) -> None:
        """说明书前缀变了就如实记账：注册后的那次请求缓存命中为 0，之后重新命中。"""
        (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {"tool_calls": [{"name": "register_tool", "arguments": _COUNT_LINES}]},
                        {"tool_calls": [{"name": "count_lines", "arguments": {"path": "a.txt"}}]},
                        {"text": "数完了"},
                    ]
                )
            }
        )
        agent = build_agent(
            provider, agent_id="root", workspace=tmp_path, tools=default_tool_registry()
        )
        agent.add_user_message("注册并使用")

        await run_agent(agent)

        usages = [
            event.usage
            for event in agent.log.events_for("root")
            if isinstance(event, AssistantMessageEvent)
        ]
        assert len(usages) == 3
        assert usages[1].cached_tokens == 0, "注册改了工具说明书 → 这一次请求的缓存全丢"
        assert usages[2].cached_tokens > 0, "工具表没再变 → 前缀重新命中"

    async def test_registered_tool_goes_through_the_same_pipeline(self, tmp_path: Path) -> None:
        """判定与记账零特殊分支：有判定器就记判定事件，执行成功就记副作用事件。"""
        (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
        agent = _root(tmp_path)
        agent.engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        _register(agent)

        result = await _call(agent, "count_lines", {"path": "a.txt"})

        assert result.is_error is False, result.content
        decisions = [
            event for event in agent.log.all_events() if isinstance(event, PermissionDecisionEvent)
        ]
        assert [event.action for event in decisions] == ["exec"], "按 bash 那条例外判定"
        side_effects = [
            event for event in agent.log.all_events() if isinstance(event, SideEffectEvent)
        ]
        assert [event.kind for event in side_effects] == ["process_spawn"]

    async def test_bad_arguments_are_rejected_by_the_validator(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        _register(agent)
        result = await _call(agent, "count_lines", {"path": 42})
        assert result.is_error is True and "参数校验失败" in result.content


class TestRestoreAndFork:
    def test_strip_removes_only_self_built_tools(self, tmp_path: Path) -> None:
        agent = _root(tmp_path)
        _register(agent)
        stripped = strip_self_built(agent.tools)
        assert "count_lines" not in stripped
        assert "bash" in stripped and "register_tool" in stripped
        registered = agent.tools.get("count_lines")
        bash = agent.tools.get("bash")
        assert registered is not None and bash is not None
        assert is_self_built(registered) is True
        assert is_self_built(bash) is False

    def test_rebuilt_tree_does_not_carry_self_built_tools(self, tmp_path: Path) -> None:
        """恢复 / 分叉共用 ``rebuild_tree``：重建出来的句柄不带自造工具（会话内注册）。"""
        agent = _root(tmp_path)
        _register(agent)
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))

        handles = rebuild_tree(
            log.all_events(),
            agent_id="root",
            log=log,
            stream=agent.events,
            tools=agent.tools,
            model=ScriptedProvider({}),
            spec=None,
            root_spec=agent.spec,
            workspace=tmp_path,
            assembler=None,
            max_output_chars=None,
            full_output_dir=None,
            prices=None,
            snapshot_store=None,
            assembly=TreeAssembly(),
        )

        rebuilt = handles["root"]
        assert "count_lines" not in rebuilt.tools
        assert "bash" in rebuilt.tools
        assert store_of(rebuilt).entries == {}, "新会话的账本是空的"


class TestMetaToolWiring:
    def test_meta_tool_is_wired_after_the_builtins(self) -> None:
        registry = default_tool_registry()
        assert registry.names()[-1] == "register_tool"
        tool = registry.get("register_tool")
        assert tool is not None and make_register_tool().name == "register_tool"

    def test_store_lives_on_the_root_handle(self, tmp_path: Path) -> None:
        root = _root(tmp_path)
        child = spawn_child(root, "a")
        assert store_of(child) is store_of(root)


class TestReviewFixes:
    """对照检查（独立审查）补的回归用例。"""

    def test_frozen_allowlist_does_not_hide_self_built_tools(self, tmp_path: Path) -> None:
        """B1：子智能体的 allowed_tools 是派生那一刻冻结的名单，自造工具必须绕过它。"""
        root = _root(tmp_path)
        root.engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        child = spawn_inherited_child(root, "a")
        assert child.spec.allowed_tools is not None, "派生子智能体时名单被冻结成元组"

        _register(root)

        narrowed = child.tools.narrow(child.spec.allowed_tools)
        assert "count_lines" in narrowed.names(), "冻结的名单不能把之后注册的自造工具挡在请求外"

    async def test_delegate_child_can_actually_call_a_self_built_tool(self, tmp_path: Path) -> None:
        """B1 端到端：走 ``spawn_inherited_child`` 的子智能体注册后，下一次请求真的带上并能调。"""
        (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "a": parse_replies(
                    [
                        {"tool_calls": [{"name": "register_tool", "arguments": _COUNT_LINES}]},
                        {"tool_calls": [{"name": "count_lines", "arguments": {"path": "a.txt"}}]},
                        {"text": "数完了"},
                    ]
                )
            }
        )
        root = build_agent(
            provider, agent_id="root", workspace=tmp_path, tools=default_tool_registry()
        )
        root.engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        child = spawn_inherited_child(root, "a", model=provider)
        child.approver = _ApproveAll()
        child.add_user_message("注册一个工具并用它")

        result = await run_agent(child)

        assert result.text == "数完了"
        second = provider.requests["a"][1].request
        assert any(spec.name == "count_lines" for spec in second.tools)

    def test_placeholder_inside_single_quotes_is_refused(self, tmp_path: Path) -> None:
        """单引号里的占位符不会展开（值会丢）——注册期拒绝；双引号里是安全的。"""
        agent = _root(tmp_path)
        with pytest.raises(SelfBuiltError, match="单引号"):
            _register(agent, command="grep '{{path}}' file.txt")
        _register(agent, command='grep "{{path}}" file.txt')

    async def test_command_substitution_in_an_unquoted_argument_is_inert(
        self, tmp_path: Path
    ) -> None:
        """B2 反向：占位符在引号外时，``$(...)`` 只是一段文本。"""
        agent = _root(tmp_path)
        _register(
            agent,
            name="echo_text",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            command="echo {{text}}",
        )
        result = await _call(agent, "echo_text", {"text": "$(touch pwned_sub.txt)"})
        assert result.is_error is False, result.content
        assert not (tmp_path / "pwned_sub.txt").exists()
        assert "$(touch pwned_sub.txt)" in result.content

    async def test_registration_records_no_side_effect(self, tmp_path: Path) -> None:
        """B3：注册不碰工作区、不起进程——不能记一条"启动了进程"的假副作用。"""
        agent = _root(tmp_path)
        result = await _call(agent, "register_tool", dict(_COUNT_LINES))
        assert result.is_error is False, result.content
        assert [e for e in agent.log.all_events() if isinstance(e, SideEffectEvent)] == []

    async def test_a_gate_hook_can_refuse_a_self_built_tool(self, tmp_path: Path) -> None:
        """同一条管道：闸门型钩子在判定之后、执行之前仍能拒绝自造工具。"""
        (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
        agent = _root(tmp_path)
        _register(agent)

        class _Deny:
            @property
            def name(self) -> str:
                return "deny-all"

            @property
            def point(self) -> HookPoint:
                return "permission"

            @property
            def kind(self) -> HookKind:
                return "gate"

            async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
                return HookOutcome(deny_reason="测试钩子拒绝")

        registry = HookRegistry()
        registry.register(_Deny())
        ctx = replace(_ctx(agent), hooks=registry)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="count_lines", arguments_raw=json.dumps({"path": "a.txt"})),
            agent.tools,
            ctx,
        )
        assert result.is_error is True and "被钩子拒绝" in result.content

    async def test_output_is_truncated_by_the_same_pipeline(self, tmp_path: Path) -> None:
        """同一条管道：自造工具的输出照样走截断（不是"自己造的就宽松一点"）。"""
        agent = _root(tmp_path)
        _register(
            agent,
            name="spam",
            parameters={"type": "object", "properties": {}},
            command="yes hello | head -c 4000",
        )
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="spam", arguments_raw=json.dumps({})),
            agent.tools,
            _ctx(agent),
            max_output_chars=200,
        )
        assert "截断" in result.content

    async def test_a_cancelled_call_does_not_run(self, tmp_path: Path) -> None:
        """同一条管道：取消令牌在执行前就拦下（不启动子进程）。"""
        agent = _root(tmp_path)
        _register(agent)
        ctx = _ctx(agent)
        ctx.cancel.cancel("测试取消")
        with pytest.raises(CancelError):
            await execute_tool_call(
                ToolCallBlock(id="c1", name="count_lines", arguments_raw=json.dumps({"path": "a.txt"})),
                agent.tools,
                ctx,
            )

    async def test_audit_sees_the_rendered_command(self, tmp_path: Path) -> None:
        """Y4 / Y5：审批提示、钩子与副作用记账要看到**渲染后**的命令，不是工具名或参数原文。"""
        (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
        agent = _root(tmp_path)
        _register(agent)

        result = await _call(agent, "count_lines", {"path": "a.txt"})

        assert result.is_error is False, result.content
        side_effects = [e for e in agent.log.all_events() if isinstance(e, SideEffectEvent)]
        assert [event.target for event in side_effects] == ["M_path=a.txt; wc -l \"${M_path}\""]

    def test_a_descendants_same_named_tool_blocks_registration(self, tmp_path: Path) -> None:
        """Y3：后代表里已有同名工具时拒绝注册（否则摘除会误删别人的工具）。"""
        root = _root(tmp_path)
        child = spawn_child(root, "a")
        child.tools = ToolRegistry((_plain_tool("count_lines"),))
        with pytest.raises(SelfBuiltError, match="同名"):
            _register(root)

    def test_eviction_only_removes_the_registered_object(self, tmp_path: Path) -> None:
        """Y3：摘除按对象身份——后代表里同名的别的工具不能被顺手删掉。"""
        root = _root(tmp_path)
        child = spawn_child(root, "a")
        _register(root)
        other = _plain_tool("count_lines")
        child.tools = ToolRegistry((other,))

        for _ in range(IDLE_TURNS_BEFORE_EVICTION + 1):
            begin_self_built_turn(root)

        assert "count_lines" not in root.tools
        assert child.tools.get("count_lines") is other

    def test_rebuilt_tree_shares_one_registry_so_wiring_propagates(self, tmp_path: Path) -> None:
        """Y1 回归：恢复 / 分叉出来的句柄共用一张表——恢复后的 wiring 要能传播到每个句柄。"""
        agent, log = _two_agent_log(tmp_path)
        handles = rebuild_tree(
            log.all_events(),
            agent_id="root",
            log=log,
            stream=agent.events,
            tools=agent.tools,
            model=ScriptedProvider({}),
            spec=None,
            root_spec=agent.spec,
            workspace=tmp_path,
            assembler=None,
            max_output_chars=None,
            full_output_dir=None,
            prices=None,
            snapshot_store=None,
            assembly=TreeAssembly(),
        )
        root, kid = handles["root"], handles["kid"]
        assert root.tools is kid.tools, "重建的树共用一张注册表"

        root.tools.register(_plain_tool("load_skill"))  # 模拟恢复后的 wiring

        assert "load_skill" in kid.tools, "wiring 注册的工具要传播到其他句柄"

    def test_sibling_scope_holds_on_a_rebuilt_tree(self, tmp_path: Path) -> None:
        """重建的树共用一张表，但自造工具的作用域仍成立：注册时把兄弟拆开。"""
        agent, log = _three_agent_log(tmp_path)
        handles = rebuild_tree(
            log.all_events(),
            agent_id="root",
            log=log,
            stream=agent.events,
            tools=agent.tools,
            model=ScriptedProvider({}),
            spec=None,
            root_spec=agent.spec,
            workspace=tmp_path,
            assembler=None,
            max_output_chars=None,
            full_output_dir=None,
            prices=None,
            snapshot_store=None,
            assembly=TreeAssembly(),
        )
        kid, sibling = handles["kid"], handles["sibling"]

        _register(kid)

        assert "count_lines" in kid.tools
        assert "count_lines" not in sibling.tools
        assert "count_lines" not in handles["root"].tools
