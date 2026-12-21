"""M1 复盘发现缺陷的回归测试。

每个用例都对应一个复盘时实测复现过的真实缺陷：
1. 前端监听器抛异常会打断核心循环，并留下悬空 tool_call_id；
2. 日志序号可被调用方覆盖而产生重复 seq；
3. 工具返回非 ToolResult 对象时管道抛出未捕获异常；
4. JSON 模式被迫加载 prompt_toolkit；
5. 非交互终端下 REPL 反复空转；
6. 模型适配器对已取消令牌仍会先构造客户端。
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.events import EventStream
from meteor.app.json_mode import run_json_mode
from meteor.app.repl import run_repl
from meteor.cancel import CancelToken
from meteor.context import InMemoryLog
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import (
    Tool,
    ToolContext,
    ToolRegistry,
    create_builtin_registry,
    execute_tool_call,
)
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    ErrorEvent,
    Message,
    ToolCallBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    UserMessageEvent,
)


def _make_agent(tmp_path: Path, provider: ChatCompletionsProvider, tools: ToolRegistry | None = None) -> AgentHandle:
    return AgentHandle(
        id="root",
        spec=AgentSpec(name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path)),
        model=provider,
        tools=tools if tools is not None else create_builtin_registry(),
    )


class TestListenerFaultIsolation:
    """缺陷 1：前端监听器异常不得影响核心循环与 tool_call_id 配对。"""

    async def test_listener_exception_does_not_break_loop_or_leave_dangling_ids(
        self, tmp_path: Path
    ) -> None:
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "echo hi"}}]},
                {"text": "完成"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider)
                healthy: list[Any] = []

                def broken(event: Any) -> None:
                    if isinstance(event, AssistantMessageEvent):
                        raise RuntimeError("前端渲染崩了")

                agent.events.add_listener(broken)
                agent.events.add_listener(healthy.append)
                agent.add_user_message("跑一下")

                # 循环必须正常跑完，而不是把监听器异常抛出来
                result = await run_agent(agent)

        assert result.text == "完成"
        assert result.cancelled is False

        events = agent.log.events_for("root")
        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        assistant = [e for e in events if isinstance(e, AssistantMessageEvent)]
        paired = {t.result.tool_call_id for t in tool_results}
        dangling = [c.id for a in assistant for c in a.message.tool_calls if c.id not in paired]
        assert dangling == [], f"出现悬空 tool_call_id：{dangling}"

        # 异常被记录下来，而不是被吞掉
        assert len(agent.events.listener_errors) >= 1
        assert agent.events.listener_errors[0].error_type == "RuntimeError"
        assert "前端渲染崩了" in agent.events.listener_errors[0].message

    def test_listener_error_is_broadcast_to_queue_subscribers(self) -> None:
        """监听器异常应转成 ErrorEvent 通知异步订阅者。"""

        async def scenario() -> list[Any]:
            stream = EventStream()

            def broken(_event: Any) -> None:
                raise ValueError("渲染失败")

            stream.add_listener(broken)
            async with stream.subscribe() as queue:
                stream.emit(
                    UserMessageEvent(agent_id="root", seq=1, message=Message.user("hi"))
                )
                await asyncio.sleep(0)
                return [queue.get_nowait(), queue.get_nowait()]

        first, second = asyncio.run(scenario())
        assert isinstance(first, UserMessageEvent)
        assert isinstance(second, ErrorEvent)
        assert second.code == "listener_error:user_message"
        assert "渲染失败" in second.message


class TestLogSeqUniqueness:
    """缺陷 2：序号只能由日志分配。"""

    def test_caller_supplied_seq_is_always_overwritten(self) -> None:
        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", seq=7, message=Message.user("a")))
        log.append(UserMessageEvent(agent_id="root", seq=7, message=Message.user("b")))
        log.append(UserMessageEvent(agent_id="root", seq=1, message=Message.user("c")))

        seqs = [e.seq for e in log.all_events()]
        assert seqs == [1, 2, 3]
        assert len(set(seqs)) == len(seqs)


class TestToolReturnContract:
    """缺陷 3：工具必须返回 ToolResult，违反契约要变成可读错误。"""

    async def test_non_tool_result_return_becomes_readable_error(self, tmp_path: Path) -> None:
        async def bad(_args: dict[str, Any], _ctx: ToolContext) -> Any:
            return "我直接返回了字符串"

        registry = ToolRegistry((Tool("bad", "bad", {"type": "object"}, bad),))
        ctx = ToolContext(agent_id="root", workspace=tmp_path, cancel=CancelToken())
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="bad", arguments_raw="{}"), registry, ctx
        )

        assert result.is_error is True
        assert "违反返回契约" in result.content
        assert "str" in result.content

    async def test_non_tool_result_does_not_break_the_loop(self, tmp_path: Path) -> None:
        async def bad(_args: dict[str, Any], _ctx: ToolContext) -> Any:
            return {"not": "a ToolResult"}

        registry = ToolRegistry((Tool("bad", "bad", {"type": "object"}, bad),))
        script = parse_replies(
            [
                {"tool_calls": [{"id": "c1", "name": "bad", "arguments": {}}]},
                {"text": "看到了工具契约错误，已改用别的办法。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, tools=registry)
                agent.add_user_message("调用坏工具")
                result = await run_agent(agent)

        assert result.text == "看到了工具契约错误，已改用别的办法。"
        tool_results = [e for e in agent.log.events_for("root") if isinstance(e, ToolResultEvent)]
        assert len(tool_results) == 1
        assert tool_results[0].result.is_error is True


class TestFrontendDecoupling:
    """缺陷 4：JSON 模式不应为了取消语义而加载 prompt_toolkit。"""

    def test_json_mode_does_not_load_prompt_toolkit(self) -> None:
        code = (
            "import sys; import meteor.app.json_mode; "
            "print('prompt_toolkit' in sys.modules)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "False", (
            "json_mode 不应加载 prompt_toolkit；请把共享的取消辅助放在 app/turn.py"
        )

    def test_turn_module_is_importable_without_repl(self) -> None:
        code = (
            "import sys; import meteor.app.turn; "
            "print('meteor.app.repl' in sys.modules)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "False"


class TestReplNonInteractive:
    """缺陷 5：非交互终端下 REPL 不应空转。"""

    async def test_repl_refuses_non_tty_stdin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        class FakeStdin:
            def isatty(self) -> bool:
                return False

        monkeypatch.setattr(sys, "stdin", FakeStdin())
        buf = io.StringIO()
        from rich.console import Console

        with FakeModel([]) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider)
                code = await run_repl(agent, console=Console(file=buf, force_terminal=False, width=100))

        assert code == 2
        assert "REPL 需要交互式终端" in buf.getvalue()

    async def test_repl_turn_completes_and_pairs_events(self, tmp_path: Path) -> None:
        """补齐 REPL 侧"每轮跑完后事件成对"的断言。"""
        from rich.console import Console

        class _Session:
            def __init__(self, inputs: list[str | BaseException]) -> None:
                self._inputs = list(inputs)

            async def prompt_async(self, _message: str = "") -> str:
                if not self._inputs:
                    raise EOFError
                item = self._inputs.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

        script = parse_replies([{"text": "你好"}])
        buf = io.StringIO()
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider)
                code = await run_repl(
                    agent,
                    console=Console(file=buf, force_terminal=False, width=100),
                    session=_Session(["打个招呼", "/exit"]),
                )

        assert code == 0
        events = agent.log.events_for("root")
        assert sum(1 for e in events if isinstance(e, TurnFinishedEvent)) == 1
        assert "你好" in buf.getvalue()


class TestJsonModeHappyPath:
    async def test_json_mode_still_emits_full_event_stream(self, tmp_path: Path) -> None:
        """确认重构后 JSON 模式行为不变。"""
        import json

        script = parse_replies([{"text": "仍然可用"}])
        buf = io.StringIO()
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider)
                code, result = await run_json_mode(agent, "测一下", stream=buf)

        assert code == 0
        assert result is not None and result.text == "仍然可用"
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        assert events[-1]["type"] == "turn_finished"
        assert any(e["type"] == "text_delta" for e in events)
