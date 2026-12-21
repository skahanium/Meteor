"""工具注册表、输出截断与统一执行管道的单元测试。"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.tools import (
    Tool,
    ToolContext,
    ToolRegistry,
    ToolResult,
    execute_tool_call,
    truncate_output,
)
from meteor.types import ToolCallBlock


def make_ctx(tmp_path: Path, cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(
        agent_id="root",
        workspace=tmp_path,
        cancel=cancel or CancelToken(),
    )


def make_echo_tool(name: str = "echo") -> Tool:
    async def run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(
            content=f"echo:{args['text']}",
            metadata={"source": name},
        )

    return Tool(
        name=name,
        description="原样回显输入文本",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1},
                "repeat": {"type": "integer", "minimum": 1},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        execute=run,
    )


class TestToolRegistry:
    def test_register_lookup_order_and_narrowing(self) -> None:
        t1 = make_echo_tool("read_file")
        t2 = make_echo_tool("bash")
        registry = ToolRegistry([t1, t2])

        assert len(registry) == 2
        assert "read_file" in registry
        assert registry.names() == ("read_file", "bash")
        assert [s.name for s in registry.specs()] == ["read_file", "bash"]

        narrowed = registry.narrow(("bash",))
        assert narrowed.names() == ("bash",)
        assert narrowed.get("read_file") is None
        assert [s.name for s in registry.specs(("read_file",))] == ["read_file"]

    def test_duplicate_or_empty_name_rejected(self) -> None:
        registry = ToolRegistry((make_echo_tool("bash"),))
        with pytest.raises(ValueError, match="重复注册"):
            registry.register(make_echo_tool("bash"))
        with pytest.raises(ValueError, match="不能为空"):
            registry.register(make_echo_tool("   "))


class TestTruncateOutput:
    def test_short_text_unchanged(self) -> None:
        assert truncate_output("hello", max_chars=10) == "hello"

    def test_long_text_preserves_head_and_tail_within_limit(self) -> None:
        text = "HEAD_" + ("x" * 500) + "_TAIL"
        truncated = truncate_output(text, max_chars=160)
        assert len(truncated) <= 160
        assert truncated.startswith("HEAD_")
        assert truncated.endswith("_TAIL")
        assert "已截断中间" in truncated
        assert f"原始共 {len(text)} 字符" in truncated

    def test_includes_full_output_path_hint(self) -> None:
        text = "A" * 500
        truncated = truncate_output(text, max_chars=200, full_output_path="/tmp/out.log")
        assert len(truncated) <= 200
        assert "/tmp/out.log" in truncated

    def test_tiny_max_chars_and_invalid_max_chars(self) -> None:
        assert truncate_output("abcdefghij", max_chars=5) == "abcde"
        with pytest.raises(ValueError, match="大于 0"):
            truncate_output("abc", max_chars=0)


class TestExecuteToolCall:
    async def test_success_path_returns_paired_result_and_metadata(self, tmp_path: Path) -> None:
        registry = ToolRegistry((make_echo_tool(),))
        call = ToolCallBlock(id="call_1", name="echo", arguments_raw='{"text": "你好"}')
        result = await execute_tool_call(call, registry, make_ctx(tmp_path))

        assert result.tool_call_id == "call_1"
        assert result.content == "echo:你好"
        assert result.is_error is False
        assert result.metadata == {"source": "echo"}

    async def test_unknown_tool_returns_readable_error(self, tmp_path: Path) -> None:
        registry = ToolRegistry((make_echo_tool("read_file"),))
        call = ToolCallBlock(id="call_1", name="fly", arguments_raw="{}")
        result = await execute_tool_call(call, registry, make_ctx(tmp_path))

        assert result.tool_call_id == "call_1"
        assert result.is_error is True
        assert "未知工具" in result.content
        assert "read_file" in result.content

    async def test_empty_arguments_treated_as_empty_object(self, tmp_path: Path) -> None:
        async def ping(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="pong")

        tool = Tool(name="ping", description="ping", parameters={"type": "object"}, execute=ping)
        registry = ToolRegistry((tool,))
        call = ToolCallBlock(id="c1", name="ping", arguments_raw="   ")
        result = await execute_tool_call(call, registry, make_ctx(tmp_path))

        assert result.is_error is False
        assert result.content == "pong"

    async def test_invalid_or_non_object_json_returns_error(self, tmp_path: Path) -> None:
        registry = ToolRegistry((make_echo_tool(),))

        broken = await execute_tool_call(
            ToolCallBlock(id="c1", name="echo", arguments_raw='{"text": "未闭合'),
            registry,
            make_ctx(tmp_path),
        )
        assert broken.is_error is True
        assert "合法 JSON" in broken.content

        array_args = await execute_tool_call(
            ToolCallBlock(id="c2", name="echo", arguments_raw='["not", "object"]'),
            registry,
            make_ctx(tmp_path),
        )
        assert array_args.is_error is True
        assert "JSON 对象" in array_args.content

        nan_args = await execute_tool_call(
            ToolCallBlock(id="c3", name="echo", arguments_raw='{"text": "hi", "repeat": NaN}'),
            registry,
            make_ctx(tmp_path),
        )
        assert nan_args.is_error is True
        assert "非标准 JSON 常量" in nan_args.content

    async def test_schema_validation_failure_blocks_execution(self, tmp_path: Path) -> None:
        called = False

        async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            nonlocal called
            called = True
            return ToolResult(content="should not run")

        tool = Tool(
            name="echo",
            description="echo",
            parameters=make_echo_tool().parameters,
            execute=run,
        )
        registry = ToolRegistry((tool,))
        call = ToolCallBlock(id="c1", name="echo", arguments_raw='{"text": "hi", "repeat": true}')
        result = await execute_tool_call(call, registry, make_ctx(tmp_path))

        assert called is False
        assert result.is_error is True
        assert "$.repeat" in result.content

    async def test_tool_exception_is_caught_as_error_result(self, tmp_path: Path) -> None:
        async def boom(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            raise RuntimeError("磁盘只读")

        tool = Tool(name="boom", description="boom", parameters={"type": "object"}, execute=boom)
        registry = ToolRegistry((tool,))
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="boom", arguments_raw="{}"),
            registry,
            make_ctx(tmp_path),
        )

        assert result.is_error is True
        assert "RuntimeError" in result.content
        assert "磁盘只读" in result.content

    async def test_cancel_error_and_asyncio_cancelled_propagate(self, tmp_path: Path) -> None:
        async def raise_cancel(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            raise CancelError("用户中断")

        async def raise_asyncio_cancel(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            raise asyncio.CancelledError

        registry = ToolRegistry(
            (
                Tool("c1", "c1", {"type": "object"}, raise_cancel),
                Tool("c2", "c2", {"type": "object"}, raise_asyncio_cancel),
            )
        )

        with pytest.raises(CancelError, match="用户中断"):
            await execute_tool_call(
                ToolCallBlock(id="id1", name="c1", arguments_raw="{}"),
                registry,
                make_ctx(tmp_path),
            )

        with pytest.raises(asyncio.CancelledError):
            await execute_tool_call(
                ToolCallBlock(id="id2", name="c2", arguments_raw="{}"),
                registry,
                make_ctx(tmp_path),
            )

    async def test_already_cancelled_token_aborts_before_tool_runs(self, tmp_path: Path) -> None:
        token = CancelToken()
        token.cancel("提前取消")
        registry = ToolRegistry((make_echo_tool(),))
        with pytest.raises(CancelError, match="提前取消"):
            await execute_tool_call(
                ToolCallBlock(id="c1", name="echo", arguments_raw='{"text": "hi"}'),
                registry,
                make_ctx(tmp_path, cancel=token),
            )

    async def test_truncation_applied_and_records_metadata_without_mutating_input(
        self, tmp_path: Path
    ) -> None:
        original_meta: dict[str, Any] = {"path": "big.log"}

        async def big(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(content="START_" + ("Z" * 1000) + "_END", metadata=original_meta)

        registry = ToolRegistry((Tool("big", "big", {"type": "object"}, big),))
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="big", arguments_raw="{}"),
            registry,
            make_ctx(tmp_path),
            max_output_chars=180,
        )

        assert result.is_error is False
        assert len(result.content) <= 180
        assert result.content.startswith("START_")
        assert result.content.endswith("_END")
        assert result.metadata is not None
        assert result.metadata["path"] == "big.log"
        assert result.metadata["truncated"] is True
        assert result.metadata["original_chars"] == 1010
        # 不污染工具内部持有的原字典
        assert "truncated" not in original_meta


class TestToolsLayerDiscipline:
    def test_tools_layer_does_not_import_upper_or_sibling_layers(self) -> None:
        """按架构分层图，tools/ 不得引用 agent/、model/、context/、app/。"""
        forbidden = ("meteor.agent", "meteor.model", "meteor.context", "meteor.app")
        for path in sorted(Path("src/meteor/tools").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden), f"{path} 导入了 {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden), f"{path} 导入了 {node.module}"
