"""终端 REPL 前端（prompt-toolkit + rich，ADR-0011）。

严格遵守前端架构约束：
* ``ReplRenderer`` 只订阅 ``AgentEvent``，不读核心循环内部状态；
* ``/snapshot`` 只通过公开的 ``agent.snapshot()`` 读取状态快照；
* **两态 Ctrl-C**：输入态清空当前行继续提示；运行态捕获 SIGINT 触发 ``CancelToken``，
  优雅结束当前轮并重置令牌，不杀死整个 REPL；
* **防富文本注入**：所有来自模型、工具参数、工具输出和错误消息的动态文本均经
  ``rich.markup.escape`` 转义，避免 ``[stderr]`` / ``[/dim]`` 等方括号破坏渲染。
"""

from __future__ import annotations

import asyncio
import signal
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from rich.console import Console
from rich.markup import escape as escape_markup

from meteor.agent.handle import AgentHandle, RunResult
from meteor.agent.loop import run_agent
from meteor.cancel import CancelToken
from meteor.model.base import ModelError
from meteor.types import (
    AgentCancelledEvent,
    AgentEvent,
    AgentSnapshot,
    ErrorEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolCallStartedEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
)

__all__ = ["ReplRenderer", "format_snapshot", "run_turn_with_sigint", "run_repl"]

_PREVIEW_LEN = 120


def _preview_one_line(text: str, limit: int = _PREVIEW_LEN) -> str:
    single = " ".join(text.strip().splitlines())
    if len(single) <= limit:
        return single
    return single[:limit] + "…"


def format_snapshot(snapshot: AgentSnapshot) -> str:
    """把 ``AgentSnapshot`` 格式化为可读摘要。"""
    u = snapshot.usage
    rate = u.cache_hit_rate * 100
    active = ", ".join(snapshot.active_tool_calls) if snapshot.active_tool_calls else "无"
    return (
        f"agent={snapshot.name} ({snapshot.agent_id}) | status={snapshot.status} | "
        + f"steps={snapshot.step} | active_tools={active}\n"
        + f"tokens: prompt={u.prompt_tokens} (cached={u.cached_tokens}, {rate:.1f}%), "
        + f"completion={u.completion_tokens}, total={u.total_tokens}"
    )


class ReplRenderer:
    """事件流 → 终端富文本渲染的纯消费者。"""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._mode: str = "idle"  # "idle" | "reasoning" | "text"

    def _end_stream_line(self) -> None:
        if self._mode != "idle":
            self._console.print()
            self._mode = "idle"

    def __call__(self, event: AgentEvent) -> None:
        if isinstance(event, TurnStartedEvent):
            self._mode = "idle"
        elif isinstance(event, ReasoningDeltaEvent):
            if self._mode != "reasoning":
                self._end_stream_line()
                self._console.print("[dim italic][思考] [/dim italic]", end="")
                self._mode = "reasoning"
            self._console.print(event.text, style="dim italic", end="", markup=False, highlight=False)
        elif isinstance(event, TextDeltaEvent):
            if self._mode != "text":
                self._end_stream_line()
                self._mode = "text"
            self._console.print(event.text, end="", markup=False, highlight=False)
        elif isinstance(event, ToolCallStartedEvent):
            self._end_stream_line()
            args_preview = escape_markup(_preview_one_line(event.arguments_raw, limit=90))
            name = escape_markup(event.name)
            self._console.print(
                f"[cyan]▶ {name}[/cyan] [dim]{args_preview}[/dim]",
                highlight=False,
            )
        elif isinstance(event, ToolResultEvent):
            self._end_stream_line()
            r = event.result
            mark = "[red]✗[/red]" if r.is_error else "[green]✓[/green]"
            preview = escape_markup(_preview_one_line(r.content, limit=100))
            name = escape_markup(event.name)
            self._console.print(
                f"  {mark} [dim]{name} ({event.duration_ms}ms, {len(r.content)} 字符)：[/dim]{preview}",
                highlight=False,
            )
        elif isinstance(event, AgentCancelledEvent):
            self._end_stream_line()
            reason = escape_markup(event.reason)
            self._console.print(f"[yellow][已取消] {reason}[/yellow]", highlight=False)
        elif isinstance(event, ErrorEvent):
            self._end_stream_line()
            code = escape_markup(event.code)
            message = escape_markup(event.message)
            self._console.print(
                f"[bold red][错误] {code}: {message}[/bold red]",
                highlight=False,
            )
        elif isinstance(event, TurnFinishedEvent):
            self._end_stream_line()
            u = event.usage
            rate = u.cache_hit_rate * 100
            reason = escape_markup(event.finish_reason)
            self._console.print(
                f"[dim][{reason}] tokens: in={u.prompt_tokens} "
                + f"(cached={u.cached_tokens}, {rate:.1f}%) out={u.completion_tokens}[/dim]",
                highlight=False,
            )


async def run_turn_with_sigint(agent: AgentHandle) -> RunResult:
    """运行一轮 ``run_agent``，期间把 Ctrl-C 映射为 ``agent.cancel.cancel()``。"""
    loop = asyncio.get_running_loop()
    installed = False

    def _on_sigint() -> None:
        agent.cancel.cancel("用户按下 Ctrl-C")

    if hasattr(signal, "SIGINT"):
        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            installed = True
        except (NotImplementedError, RuntimeError, ValueError):
            installed = False

    try:
        return await run_agent(agent)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGINT)


async def run_repl(
    agent: AgentHandle,
    *,
    console: Console | None = None,
    session: Any | None = None,
) -> int:
    """启动交互式终端 REPL；输入 ``/exit`` 或按 Ctrl-D 退出。"""
    out = console if console is not None else Console()
    prompt_session = (
        session if session is not None else PromptSession(history=InMemoryHistory())
    )
    renderer = ReplRenderer(out)
    unsubscribe = agent.events.add_listener(renderer)

    model_label = escape_markup(agent.spec.model)
    ws_label = escape_markup(str(agent.spec.boundary.workspace))
    out.print(
        f"[bold]Meteor[/bold] · model=[cyan]{model_label}[/cyan] · "
        + f"workspace=[dim]{ws_label}[/dim]"
    )
    out.print("[dim]命令：/snapshot 查看状态快照，/help 查看帮助，/exit 或 Ctrl-D 退出。[/dim]")

    try:
        while True:
            try:
                raw = await prompt_session.prompt_async("meteor> ")
            except KeyboardInterrupt:
                out.print("[dim]（已清空当前输入；输入 /exit 或按 Ctrl-D 退出）[/dim]")
                continue
            except EOFError:
                out.print("[dim]再见。[/dim]")
                return 0

            text = raw.strip()
            if not text:
                continue
            if text in ("/exit", "/quit"):
                out.print("[dim]再见。[/dim]")
                return 0
            if text == "/help":
                out.print(
                    "[dim]/snapshot  打印当前智能体状态快照\n"
                    + "/exit      退出 REPL（或 Ctrl-D）\n"
                    + "Ctrl-C     生成或执行工具期间按下可取消当前轮[/dim]"
                )
                continue
            if text == "/snapshot":
                out.print(format_snapshot(agent.snapshot()), markup=False, highlight=False)
                continue

            agent.cancel = CancelToken()
            agent.add_user_message(text)
            try:
                await run_turn_with_sigint(agent)
            except ModelError:
                # ErrorEvent 已由 renderer 打印，继续留在 REPL 中。
                pass
            except KeyboardInterrupt:
                agent.cancel.cancel("用户按下 Ctrl-C")
    finally:
        unsubscribe()
