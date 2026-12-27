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

import sys
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from rich.console import Console
from rich.markup import escape as escape_markup

from meteor.agent.handle import AgentHandle
from meteor.agent.undo import UndoError, describe_undo_outcome
from meteor.app.approver import TerminalApprover
from meteor.app.banner import permission_banner_lines
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.session_wiring import (
    SessionStartup,
    SessionWiringError,
    describe_sessions,
    fork_session,
)
from meteor.app.turn import run_turn_with_sigint
from meteor.context.fork import ForkError, ForkPoint
from meteor.context.log import SessionLogError
from meteor.session import SessionError, SessionInfo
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

__all__ = ["ReplRenderer", "format_snapshot", "run_repl"]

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


async def run_repl(
    agent: AgentHandle,
    *,
    console: Console | None = None,
    session: Any | None = None,
    state_dir: Path | None = None,
    session_info: SessionInfo | None = None,
) -> int:
    """启动交互式终端 REPL；输入 ``/exit`` 或按 Ctrl-D 退出。

    没有交互式终端（stdin 不是 TTY 且未显式传入 ``session``）时直接报错退出：
    与其让 ``prompt_toolkit`` 打印警告后对着管道空转，不如明确告诉用户该用 ``-p``。
    """
    out = console if console is not None else Console()
    if session is None and not (sys.stdin and sys.stdin.isatty()):
        out.print(
            "[bold red]错误：REPL 需要交互式终端。[/bold red]\n"
            + "请改用单次任务模式：meteor -p '<你的任务>'，或加上 --json 输出事件流。"
        )
        return 2
    prompt_session = (
        session if session is not None else PromptSession(history=InMemoryHistory())
    )
    renderer = ReplRenderer(out)
    unsubscribe = agent.events.add_listener(renderer)
    # 只管理 REPL 内部通过 /fork 新打开的会话句柄；调用方传入的初始句柄仍由调用方关闭。
    owned_fork: SessionStartup | None = None

    model_label = escape_markup(agent.spec.model)
    ws_label = escape_markup(str(agent.spec.boundary.workspace))
    out.print(
        f"[bold]Meteor[/bold] · model=[cyan]{model_label}[/cyan] · "
        + f"workspace=[dim]{ws_label}[/dim]"
    )
    # 诚实告知当前拦截级别：收窄防不住子进程用已有权限做的事（原则 3）。
    for line in permission_banner_lines(agent.spec.boundary, agent.sandbox):
        out.print(line, highlight=False)
    out.print(
        "[dim]命令：/snapshot 状态快照，/sessions 列会话，/fork <N> 分叉，"
        + "/undo [N] 撤销最近 N 条可逆副作用，/help 帮助，/exit 或 Ctrl-D 退出。[/dim]"
    )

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
                    + "/sessions  列出全部会话（按时间倒序）\n"
                    + "/fork <N>  从第 N 条用户消息之前分叉，原会话不动\n"
                    + "/undo [N]  撤销最近 N 条可逆写副作用（默认 1；只追加 UndoEvent）\n"
                    + "/exit      退出 REPL（或 Ctrl-D）\n"
                    + "Ctrl-C     生成或执行工具期间按下可取消当前轮[/dim]"
                )
                continue
            if text == "/sessions":
                out.print(
                    describe_sessions(state_dir=state_dir, workspace=agent.spec.boundary.workspace),
                    markup=False,
                    highlight=False,
                )
                continue
            if text == "/fork" or text.startswith("/fork "):
                forked = _handle_fork(agent, session_info, text, out, state_dir)
                if forked is not None:
                    # 切换活动分支：解除旧渲染订阅 → 绑定新事件流 → 释放上一次 /fork 的日志句柄。
                    unsubscribe()
                    if owned_fork is not None:
                        owned_fork.close()
                    owned_fork = forked
                    agent = forked.agent
                    session_info = forked.info
                    unsubscribe = agent.events.add_listener(renderer)
                continue
            if text == "/snapshot":
                out.print(format_snapshot(agent.snapshot()), markup=False, highlight=False)
                continue
            if text == "/undo" or text.startswith("/undo "):
                _handle_undo(agent, text, out)
                continue

            agent.replace_cancel(CancelToken())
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
        if owned_fork is not None:
            owned_fork.close()


def _handle_undo(agent: AgentHandle, text: str, out: Console) -> None:
    """处理 ``/undo [N]``：撤销最近 N 条可逆写副作用（默认 1），只追加 UndoEvent。"""
    parts = text.split()
    if len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()) or (
        len(parts) == 2 and int(parts[1]) < 1
    ):
        out.print("[yellow]用法：/undo [N]（N 从 1 起，表示最近 N 条可逆副作用）[/yellow]")
        return
    count = int(parts[1]) if len(parts) == 2 else 1
    try:
        outcome = agent.undo(last_n=count, reason=f"REPL /undo {count}")
    except UndoError as exc:
        out.print(f"[red]撤销失败：{escape_markup(str(exc))}[/red]")
        return
    out.print(describe_undo_outcome(outcome), markup=False, highlight=False)


def _handle_fork(
    agent: AgentHandle,
    session_info: SessionInfo | None,
    text: str,
    out: Console,
    state_dir: Path | None,
) -> SessionStartup | None:
    """处理 ``/fork <N>``：从第 N 条用户消息之前分叉，原会话不动。

    返回新分支的 ``SessionStartup``，由调用方重新绑定事件流渲染器并接管
    新日志句柄的关闭生命周期；失败或参数不合法时返回 None，留在原分支。

    只调 ``fork_session`` 这个公开入口，不读日志内部。
    """
    parts = text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        out.print("[yellow]用法：/fork <N>（N 从 1 起，表示第几条用户消息之前）[/yellow]")
        return None
    if session_info is None:
        out.print("[yellow]当前会话没有落盘，无法分叉（内存日志没有可复制的文件）。[/yellow]")
        return None

    index = int(parts[1])
    try:
        forked = fork_session(
            session_info,
            ForkPoint.before_user_message(index),
            provider=agent.model,
            tools=agent.tools,
            spec=agent.spec,
            state_dir=state_dir,
            max_output_chars=agent.max_output_chars,
            pricing=agent.prices,
        )
    except (ForkError, SessionWiringError, SessionError, SessionLogError, ValueError) as exc:
        out.print(f"[red]分叉失败：{escape_markup(str(exc))}[/red]")
        return None

    # 终端审批器持有取消令牌：新分支必须换一个绑定到新令牌的实例，不能沿用旧分支的。
    approver = (
        TerminalApprover(console=out, cancel=forked.agent.cancel)
        if isinstance(agent.approver, TerminalApprover)
        else agent.approver
    )
    # M6-2：新分支也要有自己的沙箱状态与降级留痕——不能沿用旧分支的。
    # M6-5：**必须先于** wire_permissions（判定器按生效级别决定 read-only 语义）。
    wire_sandbox(forked.agent)
    # M6-7：钩子配置跟着分支走——同一份注册表（钩子本身无状态，分支之间共用安全）。
    # 不重放历史钩子：恢复出来的事件只是数据，钩子只在新的调用点上触发。
    forked.agent.hooks = agent.hooks
    # M6-12：MCP 运行时**共享、不拥有**——分叉出来的分支沿用父分支那批已启动的服务器
    # （工具对象本来就在共享的工具表里，闭包引用父分支的 client）；不重新启动、也不归它关。
    # 会话结束时由初始句柄统一 ``close_mcp`` 一次。
    forked.agent.mcp = agent.mcp
    warnings, errors = wire_permissions(
        forked.agent,
        workspace=forked.info.workspace,
        mode=agent.spec.boundary.mode,
        approver=approver,
        session=forked.info,
        # M6-8：只读根（技能目录）跟着分支走——父分支的判定器已经装好了，
        # 分支不能因为换了判定器就把"技能不可写"丢掉。
        readonly_roots=tuple(getattr(agent.engine, "readonly_roots", ()) or ()),
    )
    for warning in warnings:
        out.print(f"[yellow]注意：{escape_markup(warning)}[/yellow]", highlight=False)
    for error in errors:
        out.print(f"[bold red]权限配置错误：{escape_markup(error)}[/bold red]", highlight=False)
    out.print(
        f"[green]已分叉[/green] 到会话 {escape_markup(forked.info.session_id)}"
        + f"（{forked.restored_events} 条事件，源 {escape_markup(str(forked.base_session_id))}）"
    )
    if forked.budget_note:
        out.print(f"[dim]{escape_markup(forked.budget_note)}[/dim]", highlight=False)
    return forked
