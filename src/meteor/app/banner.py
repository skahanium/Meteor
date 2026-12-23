"""启动横幅：诚实告知当前处于第几级拦截（ADR-0007 / 原则 3）。

**为什么需要它**：收窄（第 1 级）是可靠的，但它只限制"没给的东西"——
它防不住子进程用**已有权限**做越界的事。只要传了 ``HOME``，``bash`` 子进程
就能读 ``~/.ssh``。操作系统沙箱（第 2 级）要等 M6。

所以启动时必须把这件事说清楚，而不是让人以为有沙箱。**诚实比好看重要**：
`danger-full-access` 是合法档位，把它藏起来只会让人在不知情时更危险。
"""

from __future__ import annotations

from rich.markup import escape as escape_markup

from meteor.types import Boundary

__all__ = ["permission_banner_lines", "SANDBOX_LEVEL"]

#: 当前实现的拦截级别。M3 = 1（收窄 + 判定），M6 才有第 2 级（操作系统沙箱）。
SANDBOX_LEVEL = 1

_MODE_LABELS = {
    "read-only": "read-only（写一律拒绝；bash 每条命令需批准）",
    "workspace-write": "workspace-write（默认；边界内零打扰）",
    "danger-full-access": "danger-full-access（跳过路径判定；宪法层仍然拒绝）",
}


def permission_banner_lines(boundary: Boundary) -> list[str]:
    """返回启动时要打印的权限提示行（rich 标记，调用方负责 escape 动态内容）。"""
    mode = boundary.mode
    lines = [
        f"[dim]拦截级别：第 {SANDBOX_LEVEL} 级（收窄 + 判定）"
        + "——bash 子进程仍以你的身份运行，能读 ~/.ssh 等文件；操作系统沙箱在第 2 级（尚未实现）。[/dim]",
        f"[dim]当前档位：{_MODE_LABELS.get(mode, escape_markup(mode))}[/dim]",
    ]
    if mode == "danger-full-access":
        lines.append(
            "[bold yellow]注意：danger-full-access 跳过了路径判定——"
            + "只有宪法层（凭证、日志、规则）仍然受保护。[/bold yellow]"
        )
    return lines
