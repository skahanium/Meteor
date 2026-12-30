"""TUI 斜杠命令（M7-12，从 REPL 迁来）：``/snapshot`` ``/sessions`` ``/fork <N>`` ``/undo [N]`` ``/help`` ``/exit``。

命令实现**不打印**，返回要显示的行——TUI 把它们写进通知区。这样命令逻辑可以在不开 Textual
的情况下测试，也不依赖某个具体的终端控件。

分叉沿用 REPL 时代的"新分支要重装什么"模板（沙箱 → 钩子 → MCP → 判定 → 审批器）：
新分支是一个新句柄，不能沿用旧分支的沙箱状态与判定器；MCP 运行时与钩子注册表共享、不拥有；
终端审批器持有取消令牌，所以要换一个绑定到新令牌的实例。
"""

from __future__ import annotations

from pathlib import Path

from meteor.agent.handle import AgentHandle
from meteor.agent.tree import tree_snapshot
from meteor.agent.undo import UndoError, describe_undo_outcome
from meteor.app.approver import TerminalApprover
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.session_wiring import (
    wire_recovered_children,
    SessionStartup,
    SessionWiringError,
    describe_sessions,
    fork_session,
)
from meteor.app.stream_render import format_snapshot
from meteor.context.fork import ForkError, ForkPoint
from meteor.context.log import SessionLogError
from meteor.session import SessionError, SessionInfo

__all__ = [
    "COMMANDS",
    "fork_branch",
    "help_lines",
    "parse_command",
    "sessions_lines",
    "snapshot_lines",
    "undo_lines",
]

#: 命令名 → 一句话说明（``/help`` 与补全提示共用）。
COMMANDS: dict[str, str] = {
    "/keys": "管理 API Key 配置档案：list / set / use / remove（密钥不回显）",
    "/snapshot": "打印整棵树的状态快照（每个智能体的状态 / 步数 / 用量）",
    "/sessions": "列出全部会话（按时间倒序）",
    "/fork <N>": "从第 N 条用户消息之前分叉，原会话不动",
    "/undo [N]": "撤销最近 N 条可逆写副作用（默认 1；只追加 UndoEvent）",
    "/help": "显示本帮助",
    "/exit": "退出（或 Ctrl-Q / Ctrl-D）",
}


def _is_count(text: str) -> bool:
    """参数是不是 ASCII 十进制数字（``'²'.isdigit()`` 为真但 ``int('²')`` 会抛 ``ValueError``）。"""
    return text.isascii() and text.isdigit()


def parse_command(text: str) -> tuple[str, str]:
    """把一行输入拆成 ``(命令名, 参数)``；不是斜杠命令时命令名为空字符串。"""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", stripped
    parts = stripped.split(maxsplit=1)
    return parts[0].lower(), (parts[1].strip() if len(parts) == 2 else "")


def help_lines() -> list[str]:
    return [f"{name:<12}{desc}" for name, desc in COMMANDS.items()] + [
        "Ctrl-C       运行态：第一次协作取消、第二次强制中断；输入态：清空当前行",
        "Ctrl-Q / Ctrl-D  退出",
    ]


def snapshot_lines(root: AgentHandle) -> list[str]:
    """整棵树的状态快照：每个节点一行 ``format_snapshot``，按先序缩进。"""
    lines: list[str] = []
    for node in tree_snapshot(root).nodes:
        lines.append("    " * node.depth + format_snapshot(node.agent))
    return lines


def sessions_lines(*, state_dir: Path | None, workspace: Path) -> list[str]:
    return describe_sessions(state_dir=state_dir, workspace=workspace).splitlines()


def undo_lines(agent: AgentHandle, argument: str) -> list[str]:
    """``/undo [N]``：撤销最近 N 条可逆写副作用（默认 1），只追加 UndoEvent。"""
    parts = argument.split()
    if len(parts) > 1 or (parts and not _is_count(parts[0])) or (parts and int(parts[0]) < 1):
        return ["用法：/undo [N]（N 从 1 起，表示最近 N 条可逆副作用）"]
    count = int(parts[0]) if parts else 1
    try:
        outcome = agent.undo(last_n=count, reason=f"/undo {count}")
    except UndoError as exc:
        return [f"撤销失败：{exc}"]
    return describe_undo_outcome(outcome).splitlines()


def fork_branch(
    agent: AgentHandle,
    session_info: SessionInfo | None,
    argument: str,
    *,
    state_dir: Path | None,
) -> tuple[SessionStartup | None, list[str]]:
    """``/fork <N>``：从第 N 条用户消息之前分叉，并按模板重装新分支。

    返回 ``(新分支, 要显示的行)``；参数不合法、当前会话没有落盘或分叉失败时返回
    ``(None, 原因)``，调用方留在原分支。只调 ``fork_session`` 这个公开入口，不读日志内部。
    """
    if not _is_count(argument):
        return None, ["用法：/fork <N>（N 从 1 起，表示第几条用户消息之前）"]
    if session_info is None:
        return None, ["当前会话没有落盘，无法分叉（内存日志没有可复制的文件）。"]
    try:
        forked = fork_session(
            session_info,
            ForkPoint.before_user_message(int(argument)),
            provider=agent.model,
            tools=agent.tools,
            spec=agent.spec,
            state_dir=state_dir,
            max_output_chars=agent.max_output_chars,
            pricing=agent.prices,
        )
    except (ForkError, SessionWiringError, SessionError, SessionLogError, ValueError) as exc:
        return None, [f"分叉失败：{exc}"]

    # 终端审批器持有取消令牌：新分支必须换一个绑定到新令牌的实例，不能沿用旧分支的。
    # 队列式审批器（TUI）不绑定令牌，沿用同一个即可。
    approver = (
        TerminalApprover(cancel=forked.agent.cancel)
        if isinstance(agent.approver, TerminalApprover)
        else agent.approver
    )
    # M6-2：新分支也要有自己的沙箱状态与降级留痕——不能沿用旧分支的。
    # M6-5：**必须先于** wire_permissions（判定器按生效级别决定 read-only 语义）。
    wire_sandbox(forked.agent)
    # M6-7：钩子配置跟着分支走——同一份注册表（钩子本身无状态，分支之间共用安全）。
    forked.agent.hooks = agent.hooks
    # M6-12：MCP 运行时**共享、不拥有**——新分支沿用已启动的服务器；不重新启动、也不归它关。
    forked.agent.mcp = agent.mcp
    warnings, errors = wire_permissions(
        forked.agent,
        workspace=forked.info.workspace,
        mode=agent.spec.boundary.mode,
        approver=approver,
        session=forked.info,
        # M6-8：只读根（技能目录）跟着分支走，不能因为换了判定器就把"技能不可写"丢掉。
        readonly_roots=tuple(getattr(agent.engine, "readonly_roots", ()) or ()),
    )
    wire_recovered_children(forked.agent)
    lines = [f"注意：{warning}" for warning in warnings]
    lines += [f"权限配置错误：{error}" for error in errors]
    lines.append(
        f"已分叉到会话 {forked.info.session_id}"
        + f"（{forked.restored_events} 条事件，源 {forked.base_session_id}）"
    )
    if forked.budget_note:
        lines.append(forked.budget_note)
    return forked, lines
