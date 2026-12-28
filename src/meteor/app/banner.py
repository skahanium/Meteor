"""启动横幅：诚实告知当前处于第几级拦截（ADR-0007 / 原则 3 / ADR-0022）。

**为什么需要它**：收窄（第 1 级）是可靠的，但它只限制"没给的东西"——
它防不住子进程用**已有权限**做越界的事。只要传了 ``HOME``，``bash`` 子进程
就能读 ``~/.ssh``。

所以启动时必须把这件事说清楚，而不是让人以为有沙箱。**诚实比好看重要**：
``danger-full-access`` 是合法档位，把它藏起来只会让人在不知情时更危险。

M6-2 之后横幅报告的是**实际生效**的级别（``SandboxStatus.level``），不是探测结果——
探测到 Seatbelt 可用但第 2 级实装尚未接线时，仍然必须显示第 1 级，
否则就是 ADR-0007 点名的"以为有沙箱其实没有"。

M6-7 补了钩子那一行：装了谁、挂在哪个点、是观察型还是闸门型——
用户不该被一个看不见的钩子影响行为（``--list-hooks`` 给的是同一份事实的纯文本版）。
M6-8 补了技能那一行：装了几份、目录在哪（没有技能时如实说出目录，用户才知道往哪儿放）。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich.markup import escape as escape_markup

from meteor.hooks.base import HookRegistry
from meteor.sandbox import SandboxStatus
from meteor.skills import Skill
from meteor.types import Boundary

__all__ = [
    "permission_banner_lines",
    "hook_banner_lines",
    "skill_banner_lines",
    "mcp_banner_lines",
]

_MODE_LABELS = {
    # read-only 的文案按沙箱级别分两种（见 ``_mode_label``）：
    # 第 2 级生效时"只读"由操作系统强制，bash 不再逐条询问；降级时每条命令都要人点头。
    "read-only": "read-only（写一律拒绝；没有操作系统沙箱，bash 每条命令需批准）",
    "workspace-write": "workspace-write（默认；边界内零打扰）",
    "danger-full-access": "danger-full-access（跳过路径判定；宪法层仍然拒绝）",
}
_READONLY_ENFORCED = "read-only（写一律拒绝；只读由操作系统沙箱强制，bash 不再逐条询问）"
_READONLY_ENFORCED_ISOLATION = "read-only（写一律拒绝；只读由隔离环境强制，bash 不再逐条询问）"
#: 沙箱未接线时第 3 级的如实说明（没有隔离环境就必须说清楚）。
_ISOLATION_UNWIRED = "第 3 级（隔离环境）：接口已留、尚未实装——本次会话没有隔离环境"


def _level_of(sandbox: SandboxStatus | None) -> int:
    """实际生效的级别——拿不到就按第 1 级（保守，不谎称有强制者）。"""
    level = getattr(sandbox, "level", 1)
    return level if isinstance(level, int) and not isinstance(level, bool) else 1


def _mode_label(mode: str, sandbox: SandboxStatus | None) -> str:
    """档位文案——``read-only`` 在第 2 级及以上生效时换一句，两种都不撒谎。"""
    if mode == "read-only" and _level_of(sandbox) >= 2:
        return _READONLY_ENFORCED_ISOLATION if _level_of(sandbox) >= 3 else _READONLY_ENFORCED
    return _MODE_LABELS.get(mode, escape_markup(mode))


def _level_line(sandbox: SandboxStatus | None) -> str:
    """渲染拦截级别那一行——三种文案，都不撒谎。"""
    if sandbox is None:
        # 沙箱未接线：既不能说有沙箱，也不能说"探测失败"。
        return (
            "[dim]拦截级别：第 1 级（收窄 + 判定）——沙箱未接线，"
            "bash 子进程仍以你的身份运行，能读 ~/.ssh 等文件。[/dim]"
        )
    if sandbox.level >= 3:
        return (
            f"[dim]拦截级别：第 3 级（隔离环境生效）——{escape_markup(sandbox.reason)}。"
            "bash 子进程在隔离环境里运行，越界做不到。[/dim]"
        )
    if sandbox.level == 2:
        return (
            f"[dim]拦截级别：第 2 级（操作系统沙箱生效）——{escape_markup(sandbox.reason)}。"
            "bash 子进程被操作系统限制，越界做不到。[/dim]"
        )
    return (
        f"[dim]拦截级别：第 1 级（收窄 + 判定）——没有操作系统沙箱："
        f"{escape_markup(sandbox.reason)}。"
        "bash 子进程仍以你的身份运行，能读 ~/.ssh 等文件。[/dim]"
    )


def _isolation_line(sandbox: SandboxStatus | None) -> str:
    """第 3 级（隔离环境）那一行——**未实装就必须说清楚**，不能让人以为有隔离环境。"""
    note = _ISOLATION_UNWIRED if sandbox is None else sandbox.isolation_note
    return f"[dim]{escape_markup(note)}[/dim]"


def permission_banner_lines(
    boundary: Boundary, sandbox: SandboxStatus | None = None
) -> list[str]:
    """返回启动时要打印的权限提示行（rich 标记，调用方负责 escape 动态内容）。

    Args:
        boundary: 智能体的能力边界（决定档位那一行）。
        sandbox: 沙箱状态（决定级别那一行）。``None`` = 未接线，按第 1 级如实说明。
    """
    mode = boundary.mode
    lines = [
        _level_line(sandbox),
        _isolation_line(sandbox),
        f"[dim]当前档位：{_mode_label(mode, sandbox)}[/dim]",
    ]
    if mode == "danger-full-access":
        lines.append(
            "[bold yellow]注意：danger-full-access 跳过了路径判定——"
            + "只有宪法层（凭证、日志、规则）仍然受保护。[/bold yellow]"
        )
    return lines


def hook_banner_lines(registry: HookRegistry | None) -> list[str]:
    """返回启动时要打印的钩子提示行（rich 标记；动态内容已 escape）。

    没有钩子时也照实说一句"无"——沉默会让人以为"没装就是没有"，而实际上
    钩子可能来自一个他忘了的 ``config.toml``。
    """
    hooks = () if registry is None else registry.hooks()
    if registry is None or not hooks:
        return ["[dim]钩子：无（未装载任何钩子）[/dim]"]
    lines = [f"[dim]钩子：已装载 {len(hooks)} 个[/dim]"]
    for hook in hooks:
        kind = "闸门型，只能加严" if hook.kind == "gate" else "观察型，只记日志"
        own = getattr(hook, "timeout", None)
        timeout = own if isinstance(own, (int, float)) and own > 0 else registry.timeout
        lines.append(
            f"[dim]  · {escape_markup(hook.name)}（{escape_markup(str(hook.point))}，"
            + f"{kind}，超时 {timeout:g} 秒）[/dim]"
        )
    return lines


def skill_banner_lines(skills: Sequence[Skill], directory: Path) -> list[str]:
    """返回启动时要打印的技能提示行（rich 标记；动态内容已 escape）。

    没有技能时如实说出目录在哪——用户才知道该往哪儿放，而不是以为"没这功能"。
    """
    where = escape_markup(str(directory))
    if not skills:
        return [f"[dim]技能：无（目录 {where} 不存在或为空）[/dim]"]
    lines = [f"[dim]技能：已装载 {len(skills)} 份（目录 {where}）[/dim]"]
    lines.extend(
        f"[dim]  · {escape_markup(skill.name)}：{escape_markup(skill.summary)}[/dim]"
        for skill in skills
    )
    return lines


def mcp_banner_lines(runtime: Any | None) -> list[str]:
    """MCP 服务器的连接结果（rich 标记；动态内容已 escape）。

    没配服务器时返回空列表——不该给不用 MCP 的人多打一行噪音。
    连上的写工具数；连不上的把原因写出来（与沙箱降级同款：如实说明，不静默）。
    """
    if runtime is None or not getattr(runtime, "servers", None):
        return []
    servers = runtime.servers
    connected = [server for server in servers if server.ok]
    lines = [
        f"[dim]MCP：{len(connected)}/{len(servers)} 台服务器已连接，"
        + f"{runtime.tool_count} 个工具（MCP 工具默认需要人工批准）[/dim]"
    ]
    for server in servers:
        if server.ok:
            lines.append(f"[dim]  · {escape_markup(server.name)}：{server.tools} 个工具[/dim]")
        else:
            lines.append(
                f"[dim]  · {escape_markup(server.name)}：连接失败——"
                + f"{escape_markup(server.error)}[/dim]"
            )
    return lines
