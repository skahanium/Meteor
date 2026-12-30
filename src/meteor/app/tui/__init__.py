"""Textual TUI 前端（M7-10 / M7-11 / M7-12 / ADR-0025）。

**只**订阅事件流（``EventStream.add_listener`` → 攒批 → ``post_message``）、读树级快照与
日志投影的预算账本，不访问核心私有属性、不直接引用会话日志实现类——两条前端守卫
（架构守卫）按 glob 覆盖本目录全部文件。
"""

from meteor.app.tui.app import (
    ApprovalChanged,
    MeteorApp,
    render_approvals,
    render_budget,
    render_tree_snapshot,
)
from meteor.app.tui.approver import PendingApproval, QueueApprover
from meteor.app.tui.commands import (
    fork_branch,
    help_lines,
    parse_command,
    sessions_lines,
    snapshot_lines,
    undo_lines,
)
from meteor.app.tui.entry import (
    NoTtyError,
    require_tty,
    run_tui,
    run_tui_turn,
    tui_signal_installer,
)
from meteor.app.tui.keys_commands import (
    KEYS_USAGE,
    KeysSetRequest,
    keys_list_lines,
    parse_keys_set,
)
from meteor.app.tui.pump import DEFAULT_BATCH_SIZE, EventBatch, EventPump

__all__ = [
    "ApprovalChanged",
    "DEFAULT_BATCH_SIZE",
    "EventBatch",
    "EventPump",
    "KEYS_USAGE",
    "KeysSetRequest",
    "MeteorApp",
    "NoTtyError",
    "PendingApproval",
    "QueueApprover",
    "fork_branch",
    "help_lines",
    "keys_list_lines",
    "parse_command",
    "parse_keys_set",
    "render_approvals",
    "render_budget",
    "render_tree_snapshot",
    "require_tty",
    "run_tui",
    "run_tui_turn",
    "sessions_lines",
    "snapshot_lines",
    "tui_signal_installer",
    "undo_lines",
]
