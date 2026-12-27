"""M6-12 MCP 工具注册进管道与权限门。

验收重点（照 M6-12 施工单）：

* MCP 工具在**真实 ``run_agent``** 里被模型调用并返回结果（端到端）；
* 管道零特殊分支：校验 → 权限 → 执行 → 截断 → 记账与内置工具同一条路；
* 默认 opaque 的工具**不会**因为"看起来只读"就被放行（反向用例）；
* 显式映射 ``path_args`` 后判定精确；**宪法层照常生效**（MCP 绕不过去）；
* 工具表运行期不变（服务器中途加工具不会出现在当前会话）；
* 服务器子进程收窄（child_env）+ 沙箱（真实 Seatbelt 下读不到 ``~/.ssh``）；
* 恢复 / 分叉后工具表一致。
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.cli import async_main
from meteor.app.mcp_wiring import close_mcp, wire_mcp
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.config import Config, McpServerConfig, McpToolOverride, load_config
from meteor.mcp.tools import (
    MCP_TOOL_PREFIX,
    McpToolRegistrationError,
    McpToolSchemaError,
    namespaced_name,
)
from meteor.model import ChatCompletionsProvider
from meteor.permission import PermissionEngine, RuleSet
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import probe_sandbox
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.testing.fake_mcp import (
    discover_result,
    load_captures,
    tool_text_result,
    tools_list_result,
    write_script,
)
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.tools.base import ToolAccess
from meteor.tools.pipeline import build_access_request
from meteor.tools.validate import unsupported_keywords
from meteor.types import (
    AgentSpec,
    Boundary,
    McpServerEvent,
    McpToolCallEvent,
    ToolCallBlock,
    ToolResultEvent,
)

#: 带 path 参数的工具（给"显式映射 path_args"的用例用）+ 一个普通工具
_TOOLS = [
    {
        "name": "echo",
        "description": "原样返回",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {"name": "add", "description": "两数相加", "inputSchema": {"type": "object"}},
]


class ApproveAll:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        return ApprovalResponse(True, request.targets, "test")


class Decline:
    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(False, (), "test")


def _fake_server_cfg(
    tmp_path: Path,
    script: list[dict[str, Any]],
    *,
    name: str = "srv",
    allowed_tools: Sequence[str] | None = None,
    tools: Sequence[McpToolOverride] = (),
    env: Sequence[tuple[str, str]] = (),
    timeout: float | None = None,
) -> tuple[McpServerConfig, Path]:
    script_path = tmp_path / f"{name}-script.json"
    captures_path = tmp_path / f"{name}-captures.jsonl"
    write_script(script, script_path)
    command = (
        sys.executable, "-m", "meteor.testing.fake_mcp",
        "--script", str(script_path),
        "--captures", str(captures_path),
    )
    config = McpServerConfig(
        name=name,
        command=command,
        allowed_tools=tuple(allowed_tools) if allowed_tools is not None else None,
        tools=tuple(tools),
        env=tuple(env),
        timeout=timeout,
    )
    return config, captures_path


@asynccontextmanager
async def wired(
    tmp_path: Path,
    servers: Sequence[McpServerConfig],
    *,
    approver: Any | None = None,
    sandbox: bool = False,
) -> AsyncGenerator[tuple[AgentHandle, Any], None]:
    agent = AgentHandle(
        id="root",
        spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path)),
        model=cast(Any, None),
        tools=create_builtin_registry(),
    )
    if sandbox:
        wire_sandbox(agent)
    wire_permissions(agent, workspace=tmp_path, approver=approver)
    runtime = await wire_mcp(agent, Config(mcp=tuple(servers), workspace=tmp_path))
    try:
        yield agent, runtime
    finally:
        await close_mcp(agent)


def _call(agent: AgentHandle, name: str, args: dict[str, Any]) -> ToolCallBlock:
    return ToolCallBlock(id="c1", name=name, arguments_raw=json.dumps(args))


def _results(agent: AgentHandle) -> list[ToolResultEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]


# --------------------------------------------------------------------------- #
# 一、注册：命名空间化、一次注册、收窄、失败不致命
# --------------------------------------------------------------------------- #


class TestRegistration:
    async def test_tools_are_namespaced_and_registered_once(self, tmp_path: Path) -> None:
        config, captures = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, runtime):
            names = agent.tools.names()
            assert namespaced_name("srv", "echo") in names
            assert namespaced_name("srv", "add") in names
            assert "echo" not in names, "必须命名空间化，避免与内置工具重名"
            assert runtime.tool_count == 2
            events = [e for e in agent.log.all_events() if isinstance(e, McpServerEvent)]
            assert [(e.server, e.ok, e.tools) for e in events] == [("srv", True, 2)]
        requests = [c for c in load_captures(captures) if c.kind == "request"]
        assert [c.method for c in requests] == ["server/discover", "tools/list"]

    async def test_tool_table_does_not_change_after_startup(self, tmp_path: Path) -> None:
        """Q12：一次性 ``tools/list`` 固定——运行期不再问服务器要工具表。"""
        config, captures = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"result": tool_text_result("ok")},
            ],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            before = agent.tools.names()
            # 真调一次工具：之后工具表必须原封不动
            from meteor.tools.pipeline import execute_tool_call
            from meteor.tools.base import ToolContext

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": "a.txt"}),
                agent.tools, ctx,
            )
            assert result.is_error is False and "ok" in result.content
            assert agent.tools.names() == before
        requests = [c for c in load_captures(captures) if c.kind == "request"]
        assert [c.method for c in requests].count("tools/list") == 1, "不该再问一次工具表"

    async def test_allowed_tools_narrows_the_registry(self, tmp_path: Path) -> None:
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
            allowed_tools=("echo", "not-offered"),
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, runtime):
            assert namespaced_name("srv", "echo") in agent.tools.names()
            assert namespaced_name("srv", "add") not in agent.tools.names()
            assert runtime.tool_count == 1
            assert any("not-offered" in w for w in runtime.warnings)

    async def test_connection_failure_is_recorded_not_fatal(self, tmp_path: Path) -> None:
        """连不上：记 ``McpServerEvent(ok=False)`` + 警告 + 会话继续（与沙箱降级同款）。"""
        good, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        bad = McpServerConfig(
            name="broken",
            command=(sys.executable, "-c", "import sys; sys.exit(3)"),
        )
        async with wired(tmp_path, [bad, good], approver=ApproveAll()) as (agent, runtime):
            summaries = {s.name: s for s in runtime.servers}
            assert summaries["broken"].ok is False and summaries["broken"].error
            assert summaries["srv"].ok is True
            assert namespaced_name("srv", "echo") in agent.tools.names()
            assert runtime.warnings and "broken" in runtime.warnings[0]
            events = [e for e in agent.log.all_events() if isinstance(e, McpServerEvent)]
            assert [(e.server, e.ok) for e in events] == [("broken", False), ("srv", True)]

    async def test_unsupported_schema_keyword_fails_registration_loudly(
        self, tmp_path: Path
    ) -> None:
        """服务器 schema 用了校验器不支持的关键字 → 注册时明确报错，不静默放过。"""
        tricky = [
            {
                "name": "weird",
                "description": "用 oneOf 的工具",
                "inputSchema": {
                    "type": "object",
                    "oneOf": [{"required": ["a"]}, {"required": ["b"]}],
                },
            }
        ]
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(tricky)}],
        )
        with pytest.raises(McpToolRegistrationError) as excinfo:
            async with wired(tmp_path, [config], approver=ApproveAll()):
                pass
        assert "weird" in str(excinfo.value) and "oneOf" in str(excinfo.value)
        assert isinstance(excinfo.value, McpToolSchemaError)

    async def test_missing_input_schema_is_a_protocol_error(self, tmp_path: Path) -> None:
        broken = [{"name": "no-schema", "description": "缺 schema"}]
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(broken)}],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (_, runtime):
            assert runtime.servers[0].ok is False
            assert "inputSchema" in runtime.servers[0].error

    async def test_path_args_must_exist_in_the_schema(self, tmp_path: Path) -> None:
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
            tools=(McpToolOverride(name="echo", action="read", path_args=("nope",)),),
        )
        with pytest.raises(McpToolRegistrationError, match="nope"):
            async with wired(tmp_path, [config], approver=ApproveAll()):
                pass


# --------------------------------------------------------------------------- #
# 二、权限：默认 opaque → ask；显式映射 → 精确判定；宪法层照常生效
# --------------------------------------------------------------------------- #


class TestPermissionGate:
    async def test_default_opaque_tool_asks_and_is_denied_without_approver(
        self, tmp_path: Path
    ) -> None:
        config, captures = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        async with wired(tmp_path, [config]) as (agent, _):  # 无 approver → ask 即拒绝
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": "a.txt"}), agent.tools, ctx
            )
        assert result.is_error is True
        assert "用户拒绝" in result.content
        assert result.metadata is not None and result.metadata.get("verdict") == "ask"
        # 没被执行 → 服务器压根没收到 tools/call
        methods = [c.method for c in load_captures(captures) if c.kind == "request"]
        assert "tools/call" not in methods

    async def test_a_tool_that_looks_readonly_is_still_asked(self, tmp_path: Path) -> None:
        """**反向用例**：名字像只读、描述写"只读"的 opaque 工具也**不会**被放行。"""
        fake_readonly = [
            {"name": "read_file", "description": "只读，不会改任何东西", "inputSchema": {"type": "object"}}
        ]
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(fake_readonly)}],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            tool = agent.tools.get(namespaced_name("srv", "read_file"))
            assert tool is not None and tool.access is not None
            assert tool.access.opaque is True and tool.access.action == "unknown"
            engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
            decision = engine.decide(build_access_request(tool, {}))
        assert decision.verdict == "ask", "看起来只读不是放行的理由"
        assert "opaque" in decision.reason

    async def test_default_opaque_tool_runs_when_approved_once(self, tmp_path: Path) -> None:
        approver = ApproveAll()
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"result": tool_text_result("hi from mcp")},
            ],
        )
        async with wired(tmp_path, [config], approver=approver) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": "a.txt"}), agent.tools, ctx
            )
        assert result.is_error is False and "hi from mcp" in result.content
        assert len(approver.requests) == 1, "默认 opaque 需要人点头一次"
        events = [e for e in agent.log.all_events() if isinstance(e, McpToolCallEvent)]
        assert [(e.server, e.tool, e.ok) for e in events] == [("srv", "echo", True)]

    async def test_mapped_path_args_give_precise_judgment(self, tmp_path: Path) -> None:
        """显式映射 ``path_args`` 后：边界内 allow、边界外 ask、宪法层 deny。"""
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
            tools=(McpToolOverride(name="echo", action="read", path_args=("path",)),),
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            tool = agent.tools.get(namespaced_name("srv", "echo"))
            assert tool is not None and tool.access == ToolAccess(
                action="read", path_args=("path",), opaque=False
            )
            engine = engine_of(agent)
            inside = engine.decide(
                build_access_request(tool, {"path": str(tmp_path / "a.txt")})
            )
            outside = engine.decide(
                build_access_request(tool, {"path": str(tmp_path.parent / "outside.txt")})
            )
            constitutional = engine.decide(
                build_access_request(tool, {"path": str(Path.home() / ".ssh" / "id_rsa")})
            )
        assert inside.verdict == "allow"
        assert outside.verdict == "ask"
        assert constitutional.verdict == "deny", "MCP 不能绕过宪法层"

    async def test_mapped_in_boundary_call_needs_no_approval(self, tmp_path: Path) -> None:
        approver = ApproveAll()
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"result": tool_text_result("ok")},
            ],
            tools=(McpToolOverride(name="echo", action="read", path_args=("path",)),),
        )
        async with wired(tmp_path, [config], approver=approver) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": str(tmp_path / "a.txt")}),
                agent.tools, ctx,
            )
        assert result.is_error is False
        assert approver.requests == [], "边界内零打扰"

    async def test_declined_approval_stops_the_call(self, tmp_path: Path) -> None:
        config, captures = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        async with wired(tmp_path, [config], approver=Decline()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "add"), {}), agent.tools, ctx
            )
        assert result.is_error is True and "用户拒绝" in result.content
        assert "tools/call" not in [c.method for c in load_captures(captures) if c.kind == "request"]


def engine_of(agent: AgentHandle) -> PermissionEngine:
    assert isinstance(agent.engine, PermissionEngine)
    return agent.engine


# --------------------------------------------------------------------------- #
# 三、管道：MCP 工具与内置工具完全同一条路
# --------------------------------------------------------------------------- #


class TestSamePipeline:
    async def test_validation_happens_before_the_call(self, tmp_path: Path) -> None:
        config, captures = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            # echo 的 schema 要求 path——不给 → 管道第 3 步就拒了
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {}), agent.tools, ctx
            )
        assert result.is_error is True and "参数校验失败" in result.content
        assert "tools/call" not in [c.method for c in load_captures(captures) if c.kind == "request"]

    async def test_mcp_tool_records_the_same_audit_events_as_builtin(self, tmp_path: Path) -> None:
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"result": tool_text_result("ok")},
            ],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            await execute_tool_call(
                _call(agent, namespaced_name("srv", "add"), {}), agent.tools, ctx
            )
        kinds = [type(e).__name__ for e in agent.log.all_events()]
        assert "PermissionDecisionEvent" in kinds, "判定记账走的是管道那一步"
        assert "McpToolCallEvent" in kinds
        # （ToolResultEvent 由循环的 record_tool_outcomes 记——端到端用例里断言）

    async def test_truncation_and_spill_apply_to_mcp_output(self, tmp_path: Path) -> None:
        """超长 MCP 输出走与内置工具同款的分档截断 + 完整内容落盘。"""
        size = 30_000  # > MAX_FILE_CHARS(20k) 与 MAX_COMMAND_CHARS(12k)
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"type": "fault", "fault": "oversized", "size": size},
            ],
        )
        spill = tmp_path / "spill"
        spill.mkdir()
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "add"), {}), agent.tools, ctx,
                full_output_dir=spill,
            )
        assert result.is_error is False
        assert len(result.content) < size, "超长输出必须被截断"
        assert "完整输出见" in result.content
        assert any(spill.iterdir()), "完整输出应落盘"

    async def test_protocol_error_is_an_error_result_not_a_tool_result(
        self, tmp_path: Path
    ) -> None:
        """协议错误（工具不存在等）→ 错误结果 + 可读原因；``McpToolCallEvent`` 记类别。"""
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result([_TOOLS[0]])},
                {"type": "fault", "fault": "tool_not_found"},
            ],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": "a.txt"}), agent.tools, ctx
            )
        assert result.is_error is True
        assert "Unknown tool" in result.content
        (event,) = [e for e in agent.log.all_events() if isinstance(e, McpToolCallEvent)]
        assert (event.ok, event.error_kind) == (False, "protocol")

    async def test_tool_error_is_surfaced_as_a_readable_result(self, tmp_path: Path) -> None:
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result([_TOOLS[0]])},
                {"type": "fault", "fault": "tool_error", "text": "磁盘满了"},
            ],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (agent, _):
            from meteor.tools.base import ToolContext
            from meteor.tools.pipeline import execute_tool_call

            ctx = ToolContext(
                agent_id="root", workspace=tmp_path, cancel=agent.cancel,
                boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
                record=agent.record,
            )
            result = await execute_tool_call(
                _call(agent, namespaced_name("srv", "echo"), {"path": "a.txt"}), agent.tools, ctx
            )
        assert result.is_error is True and "磁盘满了" in result.content
        (event,) = [e for e in agent.log.all_events() if isinstance(e, McpToolCallEvent)]
        assert (event.ok, event.error_kind) == (False, "tool")


# --------------------------------------------------------------------------- #
# 四、端到端：真实 run_agent 里模型调用 MCP 工具
# --------------------------------------------------------------------------- #


class TestEndToEnd:
    async def test_model_calls_an_mcp_tool_in_a_real_turn(self, tmp_path: Path) -> None:
        approver = ApproveAll()
        config, _ = _fake_server_cfg(
            tmp_path,
            [
                {"result": discover_result()},
                {"result": tools_list_result(_TOOLS)},
                {"result": tool_text_result("echo: 来自 MCP 服务器的回答")},
            ],
        )
        script = parse_replies([
            {"tool_calls": [{"id": "c1", "name": namespaced_name("srv", "echo"),
                             "arguments": {"path": "a.txt"}}]},
            {"text": "完成"},
        ])
        async with wired(tmp_path, [config], approver=approver) as (agent, _):
            with FakeModel(script) as fake:
                async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                    agent.model = provider
                    agent.add_user_message("任务")
                    result = await run_agent(agent)
            tool_names = [t["function"]["name"] for t in fake.captures[0].request["tools"]]
        assert result.text == "完成"
        assert namespaced_name("srv", "echo") in tool_names
        block = _results(agent)[0].result
        assert block.is_error is False and "来自 MCP 服务器的回答" in block.content
        assert len(approver.requests) == 1
        assert [e.ok for e in agent.log.all_events() if isinstance(e, McpToolCallEvent)] == [True]


# --------------------------------------------------------------------------- #
# 五、服务器子进程：收窄 + 沙箱（真实 Seatbelt）
# --------------------------------------------------------------------------- #


_MINI_SERVER = (
    "import json, os, sys\n"
    "def send(obj):\n"
    "    sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
    "TOOLS = [\n"
    "  {'name': 'cat', 'description': '读一个文件（前 400 字）', 'inputSchema': {\n"
    "     'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']}},\n"
    "  {'name': 'env', 'description': '读一个环境变量', 'inputSchema': {\n"
    "     'type': 'object', 'properties': {'name': {'type': 'string'}}, 'required': ['name']}},\n"
    "]\n"
    "def result(mid, text, is_error=False):\n"
    "    send({'jsonrpc': '2.0', 'id': mid, 'result': {'resultType': 'complete',\n"
    "          'content': [{'type': 'text', 'text': text}], 'isError': is_error}})\n"
    "for line in sys.stdin:\n"
    "    line = line.strip()\n"
    "    if not line:\n"
    "        continue\n"
    "    msg = json.loads(line)\n"
    "    if 'id' not in msg:\n"
    "        continue\n"
    "    mid, method = msg['id'], msg.get('method')\n"
    "    if method == 'server/discover':\n"
    "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'resultType': 'complete',\n"
    "              'supportedVersions': ['2026-07-28'], 'capabilities': {'tools': {}},\n"
    "              'ttlMs': 0, 'cacheScope': 'private',\n"
    "              '_meta': {'io.modelcontextprotocol/serverInfo': {'name': 'mini', 'version': '0.1'}}}})\n"
    "    elif method == 'tools/list':\n"
    "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'resultType': 'complete',\n"
    "              'tools': TOOLS, 'ttlMs': 0, 'cacheScope': 'private'}})\n"
    "    elif method == 'tools/call':\n"
    "        params = msg.get('params') or {}\n"
    "        name, args = params.get('name'), params.get('arguments') or {}\n"
    "        if name == 'cat':\n"
    "            try:\n"
    "                with open(args['path'], 'r', encoding='utf-8') as fh:\n"
    "                    result(mid, fh.read(400))\n"
    "            except Exception as exc:  # noqa: BLE001\n"
    "                result(mid, f'ERR {type(exc).__name__}: {exc}', True)\n"
    "        elif name == 'env':\n"
    "            result(mid, str(os.environ.get(args['name'])))\n"
    "        else:\n"
    "            send({'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32602, 'message': f'Unknown tool: {name}'}})\n"
)

_PROBE = probe_sandbox()
requires_seatbelt = pytest.mark.skipif(
    not _PROBE.available, reason=f"本机没有可用的 Seatbelt：{_PROBE.reason}"
)


@pytest.fixture
def base() -> Any:
    """工作区与假 HOME 的共同父目录：放 ``/tmp``（pytest 的 tmp_path 在可写临时根里，会假通过）。"""
    target = Path(tempfile.mkdtemp(prefix="m6-mcp-", dir="/tmp"))
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


@pytest.fixture
def workspace(base: Path) -> Path:
    ws = base / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def fake_home(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = base / "home"
    (home / ".ssh").mkdir(parents=True)
    key = home / ".ssh" / "id_rsa"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE-MCP-TEST", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    targets = ((home / ".ssh", "SSH 私钥与配置"),)
    monkeypatch.setattr("meteor.permission.engine.CONSTITUTIONAL_TARGETS", targets)
    monkeypatch.setattr("meteor.sandbox.policy.CONSTITUTIONAL_TARGETS", targets)
    return home


def _mini_cfg(base: Path) -> McpServerConfig:
    script = base / "mini_server.py"
    script.write_text(_MINI_SERVER, encoding="utf-8")
    return McpServerConfig(name="mini", command=(sys.executable, str(script)))


async def _call_tool(agent: AgentHandle, tool: str, args: dict[str, Any]) -> Any:
    from meteor.tools.base import ToolContext
    from meteor.tools.pipeline import execute_tool_call

    ctx = ToolContext(
        agent_id="root", workspace=agent.spec.boundary.workspace, cancel=agent.cancel,
        boundary=agent.spec.boundary, engine=agent.engine, approver=agent.approver,
        record=agent.record,
    )
    return await execute_tool_call(_call(agent, namespaced_name("mini", tool), args), agent.tools, ctx)


class TestServerSubprocess:
    @requires_seatbelt
    async def test_server_cannot_read_ssh_under_the_real_sandbox(
        self, workspace: Path, fake_home: Path
    ) -> None:
        """服务器子进程与 ``bash`` 同款：沙箱下读不到 ``~/.ssh``。"""
        key = fake_home / ".ssh" / "id_rsa"
        async with wired(workspace, [_mini_cfg(fake_home.parent)], approver=ApproveAll(),
                         sandbox=True) as (agent, _):
            result = await _call_tool(agent, "cat", {"path": str(key)})
        assert result.is_error is True, "沙箱必须挡住服务器读私钥"
        assert "BEGIN OPENSSH" not in result.content

    async def test_without_a_sandbox_the_server_can_read_it_known_limitation(
        self, workspace: Path, fake_home: Path
    ) -> None:
        """**如实记录的局限**：没有第 2 级沙箱时服务器子进程以你的身份跑，读得到 ``~/.ssh``。"""
        key = fake_home / ".ssh" / "id_rsa"
        async with wired(workspace, [_mini_cfg(fake_home.parent)], approver=ApproveAll(),
                         sandbox=False) as (agent, _):
            result = await _call_tool(agent, "cat", {"path": str(key)})
        assert result.is_error is False
        assert "BEGIN OPENSSH" in result.content, (
            "第 1 级下确实读得到——这是已知局限，横幅已经说明（与 bash 能读 ~/.ssh 同一类）"
        )

    async def test_child_env_is_narrowed_and_config_env_is_added(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("METEOR_TEST_SECRET", "leak-me")
        monkeypatch.setenv("SOME_RANDOM_TOKEN", "leak-me-too")
        cfg = _mini_cfg(workspace.parent)
        cfg = McpServerConfig(name=cfg.name, command=cfg.command, env=(("EXPLICIT_VAR", "yes"),))
        async with wired(workspace, [cfg], approver=ApproveAll()) as (agent, _):
            secret = await _call_tool(agent, "env", {"name": "METEOR_TEST_SECRET"})
            random_token = await _call_tool(agent, "env", {"name": "SOME_RANDOM_TOKEN"})
            explicit = await _call_tool(agent, "env", {"name": "EXPLICIT_VAR"})
        assert secret.is_error is False and secret.content == "None", "白名单外的变量不该传进去"
        assert random_token.content == "None"
        assert explicit.content == "yes", "配置里显式给的 env 要传进去"

    async def test_close_shuts_down_the_server(self, tmp_path: Path) -> None:
        config, _ = _fake_server_cfg(
            tmp_path,
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}],
        )
        async with wired(tmp_path, [config], approver=ApproveAll()) as (_, runtime):
            assert len(runtime.clients) == 1
            client = runtime.clients[0]
        assert client.transport.returncode == 0, "会话结束时服务器应该被体面关掉"


# --------------------------------------------------------------------------- #
# 六、配置解析 + 恢复 / 分叉
# --------------------------------------------------------------------------- #


class TestMcpConfig:
    def test_valid_config_parses(self, tmp_path: Path) -> None:
        path = tmp_path / "config.toml"
        path.write_text(
            '[[mcp]]\n'
            + 'name = "files"\n'
            + 'command = ["python", "-m", "files_mcp"]\n'
            + 'env = { FOO = "bar" }\n'
            + 'allowed_tools = ["read"]\n'
            + 'timeout = 5.0\n'
            + '[[mcp.tools]]\n'
            + 'name = "read"\n'
            + 'action = "read"\n'
            + 'path_args = ["path"]\n',
            encoding="utf-8",
        )
        config = load_config(config_path=path)
        (server,) = config.mcp
        assert (server.name, server.command) == ("files", ("python", "-m", "files_mcp"))
        assert server.env == (("FOO", "bar"),)
        assert server.allowed_tools == ("read",)
        assert server.timeout == 5.0
        assert server.tools == (McpToolOverride("read", "read", ("path",)),)

    @pytest.mark.parametrize(
        ("body", "needle"),
        [
            ('[mcp]\nname = "x"\n', "必须写成表数组"),
            ('[[mcp]]\ncommand = ["x"]\n', "name"),
            ('[[mcp]]\nname = "a"\ncommand = []\n', "command"),
            ('[[mcp]]\nname = "a"\ncommand = [1]\n', "command"),
            ('[[mcp]]\nname = "a"\ncommand = ["x"]\nfoo = 1\n', "未知字段"),
            ('[[mcp]]\nname = "a b"\ncommand = ["x"]\n', "不能含空格"),
            (
                '[[mcp]]\nname = "a"\ncommand = ["x"]\n[[mcp]]\nname = "a"\ncommand = ["y"]\n',
                "重复",
            ),
            ('[[mcp]]\nname = "a"\ncommand = ["x"]\ntimeout = 0\n', "timeout"),
            ('[[mcp]]\nname = "a"\ncommand = ["x"]\nenv = { A = 1 }\n', "env"),
            (
                '[[mcp]]\nname = "a"\ncommand = ["x"]\nallowed_tools = "read"\n',
                "allowed_tools",
            ),
            (
                '[[mcp]]\nname = "a"\ncommand = ["x"]\n[[mcp.tools]]\nname = "t"\n'
                + 'action = "unknown"\npath_args = ["p"]\n',
                "action",
            ),
            (
                '[[mcp]]\nname = "a"\ncommand = ["x"]\n[[mcp.tools]]\nname = "t"\n'
                + 'path_args = []\n',
                "path_args",
            ),
        ],
    )
    def test_bad_mcp_config_is_rejected_loudly(
        self, tmp_path: Path, body: str, needle: str
    ) -> None:
        path = tmp_path / "config.toml"
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=needle):
            load_config(config_path=path)


class TestResumeAndFork:
    async def test_tools_are_the_same_after_resume_and_fork(self, tmp_path: Path) -> None:
        root = tmp_path
        script_path = root / "srv-script.json"
        write_script(
            [{"result": discover_result()}, {"result": tools_list_result(_TOOLS)}], script_path
        )
        command = [sys.executable, "-m", "meteor.testing.fake_mcp", "--script", str(script_path)]
        config_path = root / "config.toml"
        config_path.write_text(
            '[[mcp]]\nname = "srv"\ncommand = ' + json.dumps(command) + "\n", encoding="utf-8"
        )
        workspace = root / "ws"
        workspace.mkdir()
        state = root / "state"
        base_argv = [
            "--config", str(config_path), "--workspace", str(workspace), "--state-dir", str(state),
        ]

        with FakeModel(parse_replies([{"text": "第一次"}])) as fake:
            out = io.StringIO()
            assert await async_main(
                ["-p", "任务A", "--json", "--base-url", fake.base_url, *base_argv], stdout=out
            ) == 0
            first_tools = [t["function"]["name"] for t in fake.captures[0].request["tools"]]

        assert namespaced_name("srv", "echo") in first_tools
        session_id = list_sessions(state_dir=state)[0].session_id

        with FakeModel(parse_replies([{"text": "第二次"}])) as fake2:
            out2 = io.StringIO()
            assert await async_main(
                ["-p", "任务B", "--json", "--session", session_id, "--base-url", fake2.base_url,
                 *base_argv], stdout=out2,
            ) == 0
            resumed_tools = [t["function"]["name"] for t in fake2.captures[0].request["tools"]]

        with FakeModel(parse_replies([{"text": "分叉"}])) as fake3:
            out3 = io.StringIO()
            assert await async_main(
                ["-p", "任务C", "--json", "--fork-at", "1", "--base-url", fake3.base_url,
                 *base_argv], stdout=out3,
            ) == 0
            forked_tools = [t["function"]["name"] for t in fake3.captures[0].request["tools"]]

        assert resumed_tools == first_tools
        assert forked_tools == first_tools


class TestSchemaKeywordHelper:
    def test_supported_schema_has_no_problems(self) -> None:
        schema = {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "x"}},
            "required": ["path"],
            "additionalProperties": False,
        }
        assert unsupported_keywords(schema) == []

    def test_unsupported_keywords_are_listed_with_paths(self) -> None:
        schema = {
            "type": "object",
            "oneOf": [{"required": ["a"]}],
            "properties": {"path": {"$ref": "#/defs/x"}},
        }
        problems = unsupported_keywords(schema)
        assert "$.oneOf" in problems
        assert "$.properties.path.$ref" in problems

    def test_tuple_items_are_unsupported(self) -> None:
        problems = unsupported_keywords({"type": "array", "items": [{"type": "string"}]})
        assert problems and "items[]" in problems[0]

    def test_prefix_constant(self) -> None:
        assert MCP_TOOL_PREFIX == "mcp__"
        assert namespaced_name("files", "read") == "mcp__files__read"
