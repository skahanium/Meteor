"""事件流 → 终端文本的单次渲染器（M1 的 REPL 渲染器，REPL 退役后迁到这里，M7-12）。

``meteor -p "任务"`` 的非 JSON 单次模式用它把事件流打印到终端；JSON 模式有自己的消费者
（``json_mode.py``），TUI 有自己的面板（``tui/``）。**只读事件**，不碰核心状态（ADR-0011）。
"""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape as escape_markup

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

__all__ = ["StreamRenderer", "format_snapshot", "preview_one_line"]

_PREVIEW_LEN = 120


def preview_one_line(text: str, limit: int = _PREVIEW_LEN) -> str:
    """把多行文本压成一行预览（超长截断）。"""
    single = " ".join(text.strip().splitlines())
    if len(single) <= limit:
        return single
    return single[:limit] + "…"


def format_snapshot(snapshot: AgentSnapshot) -> str:
    """把 ``AgentSnapshot`` 格式化成可读摘要（``/snapshot`` 与 ``-p`` 模式共用）。"""
    u = snapshot.usage
    rate = u.cache_hit_rate * 100
    active = ", ".join(snapshot.active_tool_calls) if snapshot.active_tool_calls else "无"
    return (
        f"agent={snapshot.name} ({snapshot.agent_id}) | status={snapshot.status} | "
        + f"steps={snapshot.step} | active_tools={active}\n"
        + f"tokens: prompt={u.prompt_tokens} (cached={u.cached_tokens}, {rate:.1f}%), "
        + f"completion={u.completion_tokens}, total={u.total_tokens}"
    )


class StreamRenderer:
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
            args_preview = escape_markup(preview_one_line(event.arguments_raw, limit=90))
            name = escape_markup(event.name)
            self._console.print(
                f"[cyan]▶ {name}[/cyan] [dim]{args_preview}[/dim]",
                highlight=False,
            )
        elif isinstance(event, ToolResultEvent):
            self._end_stream_line()
            r = event.result
            mark = "[red]✗[/red]" if r.is_error else "[green]✓[/green]"
            preview = escape_markup(preview_one_line(r.content, limit=100))
            name = escape_markup(event.name)
            self._console.print(
                f"  {mark} [dim]{name} ({event.duration_ms}ms, {len(r.content)} 字符)：[/dim]{preview}",
                highlight=False,
            )
        elif isinstance(event, AgentCancelledEvent):
            # ``-p`` 模式被 Ctrl-C / SIGTERM 取消时要有可见提示（原 REPL 渲染器就有这一支）。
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
