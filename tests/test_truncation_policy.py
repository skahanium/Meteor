"""M4-6 工具输出截断策略：按类型分档 + 完整输出落盘。

三条关键纪律：
* **错误信息上限最小**——模型需要的是原因，不是整段堆栈；
* **截断后告知完整内容在哪**——模型能自己决定要不要去读；
* **不改说明书文本**——当前六个工具的说明书估算已占首轮输入九成以上，改它等于打掉缓存。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.cancel import CancelToken
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import (
    Tool,
    ToolAccess,
    ToolContext,
    ToolRegistry,
    ToolResult,
    create_builtin_registry,
    execute_tool_call,
)
from meteor.tools.truncate import (
    MAX_COMMAND_CHARS,
    MAX_ERROR_CHARS,
    MAX_FILE_CHARS,
    estimate_tokens,
    max_chars_for,
    truncate_output,
)
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    ToolCallBlock,
    ToolResultEvent,
)


def make_ctx(workspace: Path) -> ToolContext:
    return ToolContext(agent_id="root", workspace=workspace, cancel=CancelToken())


def big_tool(name: str, size: int, *, is_error: bool = False,
             access: ToolAccess | None = None) -> Tool:
    async def run(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(content="x" * size, is_error=is_error)

    return Tool(
        name=name, description="d",
        parameters={"type": "object", "properties": {}},
        execute=run, access=access,
    )


class TestLimits:
    def test_three_tiers_are_different(self) -> None:
        assert MAX_FILE_CHARS != MAX_COMMAND_CHARS != MAX_ERROR_CHARS

    def test_error_limit_is_smallest(self) -> None:
        """错误信息上限最小——模型需要的是原因，不是整段堆栈。"""
        assert MAX_ERROR_CHARS < MAX_COMMAND_CHARS < MAX_FILE_CHARS

    def test_max_chars_for_each_kind(self) -> None:
        assert max_chars_for("file") == MAX_FILE_CHARS
        assert max_chars_for("command") == MAX_COMMAND_CHARS
        assert max_chars_for("error") == MAX_ERROR_CHARS

    def test_unknown_kind_falls_back_to_command(self) -> None:
        """未知类型回落居中的那一档——既不最宽也不最窄。"""
        assert max_chars_for(cast(Any, "mystery")) == MAX_COMMAND_CHARS


class TestTruncateOutput:
    def test_short_text_unchanged(self) -> None:
        assert truncate_output("hello", max_chars=100) == "hello"

    def test_never_exceeds_limit(self) -> None:
        for limit in (10, 100, 1000, 4000):
            assert len(truncate_output("y" * 50_000, max_chars=limit)) <= limit

    def test_keeps_head_and_tail(self) -> None:
        text = "HEAD" + ("z" * 5000) + "TAIL"
        out = truncate_output(text, max_chars=500)
        assert out.startswith("HEAD")
        assert out.endswith("TAIL")

    def test_marker_reports_chars_tokens_and_path(self) -> None:
        out = truncate_output("z" * 30_000, max_chars=4000,
                              full_output_path="/tmp/full.txt")
        assert "已截断中间" in out
        assert "30000 字符" in out
        assert "token" in out
        assert "/tmp/full.txt" in out

    def test_zero_limit_rejected(self) -> None:
        with pytest.raises(ValueError, match="大于 0"):
            truncate_output("x", max_chars=0)

    def test_estimate_tokens_is_rough(self) -> None:
        """估算按 4 字符 1 token——只是估算，文档已标注。"""
        assert estimate_tokens("x" * 400) == 100
        assert estimate_tokens("") == 1


class TestPipelineIntegration:
    async def test_error_result_uses_smallest_limit(self, tmp_path: Path) -> None:
        tool = big_tool("failing", 10_000, is_error=True)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="failing", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.is_error is True
        assert result.metadata is not None
        assert result.metadata["output_kind"] == "error"
        assert len(result.content) <= MAX_ERROR_CHARS

    async def test_read_tool_uses_file_limit(self, tmp_path: Path) -> None:
        tool = big_tool("reader", 30_000,
                        access=ToolAccess(action="read", path_args=()))
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="reader", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.metadata is not None
        assert result.metadata["output_kind"] == "file"
        assert len(result.content) <= MAX_FILE_CHARS

    async def test_exec_tool_uses_command_limit(self, tmp_path: Path) -> None:
        tool = big_tool("runner", 30_000,
                        access=ToolAccess(action="exec", opaque=True))
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="runner", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.metadata is not None
        assert result.metadata["output_kind"] == "command"
        assert len(result.content) <= MAX_COMMAND_CHARS

    async def test_explicit_limit_wins(self, tmp_path: Path) -> None:
        """显式传入 max_output_chars 时优先——保留 M1 的调用方式。"""
        tool = big_tool("runner", 30_000)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="runner", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
            max_output_chars=500,
        )
        assert len(result.content) <= 500

    async def test_short_output_not_truncated(self, tmp_path: Path) -> None:
        tool = big_tool("small", 100)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="small", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.metadata is None or not result.metadata.get("truncated")


class TestFullOutputSpill:
    async def test_full_output_is_written_and_referenced(self, tmp_path: Path) -> None:
        spill_dir = tmp_path / "spill"
        tool = big_tool("runner", 30_000)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="runner", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
            full_output_dir=spill_dir,
        )
        assert result.metadata is not None
        path = result.metadata.get("full_output_path")
        assert path is not None
        assert Path(path).exists()
        assert len(Path(path).read_text(encoding="utf-8")) == 30_000, "落盘内容必须完整"
        assert path in result.content, "模型要知道完整内容在哪"

    async def test_no_spill_dir_means_no_path(self, tmp_path: Path) -> None:
        tool = big_tool("runner", 30_000)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="runner", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.metadata is not None
        assert "full_output_path" not in result.metadata

    async def test_spill_failure_does_not_break_tool(self, tmp_path: Path) -> None:
        """落盘失败不该让工具调用失败——只是拿不到"完整内容在哪"的提示。"""
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")  # 文件占位，mkdir 会失败
        tool = big_tool("runner", 30_000)
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="runner", arguments_raw="{}"),
            ToolRegistry((tool,)), make_ctx(tmp_path),
            full_output_dir=blocker / "sub",
        )
        assert result.is_error is False
        assert "已截断中间" in result.content


class TestNoDoubleTruncationForReadFile:
    async def test_read_file_keeps_its_own_pagination(self, tmp_path: Path) -> None:
        """read_file 已有分页机制——输出截断只是兜底，不该改变它的分页行为。"""
        from meteor.tools import make_read_file_tool

        (tmp_path / "big.txt").write_text("line\n" * 500, encoding="utf-8")
        tool = make_read_file_tool()
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "big.txt"}'),
            ToolRegistry((tool,)), make_ctx(tmp_path),
        )
        assert result.is_error is False
        # 分页信息还在（read_file 的分页语义没被截断破坏）
        assert "行 1-" in result.content
        assert "共 500 行" in result.content


class TestToolDescriptionsUnchanged:
    """不改说明书文本——改它等于打掉前缀缓存（原理 02 实测说明书占首轮 90%）。"""

    def test_builtin_tool_descriptions_are_stable(self) -> None:
        registry = create_builtin_registry()
        for name in registry.names():
            tool = registry.get(name)
            assert tool is not None
            description = tool.description
            assert description, f"{name} 的说明书不该为空"
            assert "truncat" not in description.lower()
            assert "截断" not in description


class TestLoopUsesTieredLimitsByDefault:
    """M4-6 接线的回归：分档截断必须在**真实循环**里生效。

    缺陷：``loop.py`` 曾经始终传 ``max_output_chars=20000``（M1 默认值），
    把 command 12000 / error 4000 两档全部覆盖掉——管道单测全绿，真实会话却
    只有一档。这里用真实 ``run_agent`` 与假模型把三档钉死。
    """

    async def test_command_and_error_tiers_apply_in_the_loop(self, tmp_path: Path) -> None:
        exec_tool = big_tool(
            "big_exec", 30_000, access=ToolAccess(action="exec", opaque=True)
        )
        fail_tool = big_tool(
            "big_fail", 10_000, is_error=True, access=ToolAccess(action="exec", opaque=True)
        )
        script = parse_replies(
            [
                {"tool_calls": [{"id": "ok", "name": "big_exec", "arguments": {}}]},
                {"tool_calls": [{"id": "bad", "name": "big_fail", "arguments": {}}]},
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root", model="fake-model",
                        boundary=Boundary(workspace=tmp_path),
                        budget=Budget(max_steps=10),
                    ),
                    model=provider,
                    tools=ToolRegistry((exec_tool, fail_tool)),
                )
                assert agent.max_output_chars is None, "默认必须是自动分档"
                agent.add_user_message("跑两个大输出")
                await run_agent(agent)

        results = {
            e.result.tool_call_id: e.result
            for e in agent.log.all_events()
            if isinstance(e, ToolResultEvent)
        }
        ok = results["ok"]
        bad = results["bad"]
        assert ok.metadata is not None and ok.metadata["output_kind"] == "command"
        assert len(ok.content) <= MAX_COMMAND_CHARS, "command 档必须真的生效"
        assert bad.metadata is not None and bad.metadata["output_kind"] == "error"
        assert len(bad.content) <= MAX_ERROR_CHARS, "error 档必须真的生效"

    async def test_full_output_is_spilled_when_handle_has_a_dir(self, tmp_path: Path) -> None:
        spill_dir = tmp_path / "session-tmp"
        tool = big_tool("big_exec", 30_000, access=ToolAccess(action="exec", opaque=True))
        script = parse_replies(
            [
                {"tool_calls": [{"id": "ok", "name": "big_exec", "arguments": {}}]},
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root", model="fake-model",
                        boundary=Boundary(workspace=tmp_path),
                        budget=Budget(max_steps=10),
                    ),
                    model=provider,
                    tools=ToolRegistry((tool,)),
                    full_output_dir=spill_dir,
                )
                agent.add_user_message("跑一个大输出")
                await run_agent(agent)

        result = next(
            e.result
            for e in agent.log.all_events()
            if isinstance(e, ToolResultEvent)
        )
        assert result.metadata is not None
        full_path = result.metadata.get("full_output_path")
        assert full_path is not None
        assert Path(full_path).exists()
        assert len(Path(full_path).read_text(encoding="utf-8")) == 30_000
        assert full_path in result.content, "截断提示里必须告诉模型完整输出在哪"
        assert len(result.content) <= MAX_COMMAND_CHARS
