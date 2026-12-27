"""边界收窄器：``child_boundary = parent ∩ child``（M7-4 / ADR-0004 / ADR-0023）。

ADR-0004 的五条硬约束之一：**子边界 = 父边界 ∩ 子规格，永远不能更宽**。
本模块是那半句话的可执行形态——纯函数、只依赖 ``types.py`` 与 ``permission.paths``：

* **更宽就拒绝**（``BoundaryWidenError``，理由可读），**不静默截断、不悄悄放宽**；
* 三项有宽窄次序：工作区（子 ⊆ 父）、档位（read-only < workspace-write < danger-full-access）、
  主机白名单（子 ⊆ 父）；
* ``write_isolation`` 不是宽窄维度（私有目录 / worktree 是两种隔离方式，不是能力大小），
  原样保留子规格的值。

为什么放 ``permission/`` 而不是 ``agent/``：它是纯数据判定（只看 ``Boundary`` 两个值），
而 ``agent/`` 与 ``app/`` 都要用它。放这里、只依赖 ``types`` + ``paths``，方向向下、不成环。
"""

from __future__ import annotations

from meteor.permission.paths import is_within, normalize
from meteor.types import Boundary, SandboxMode

__all__ = [
    "BoundaryWidenError",
    "MODE_RANK",
    "narrow_boundary",
    "narrowed_boundary_ok",
]

#: 档位的宽窄次序（数值越大越宽）。
MODE_RANK: dict[SandboxMode, int] = {
    "read-only": 0,
    "workspace-write": 1,
    "danger-full-access": 2,
}


class BoundaryWidenError(ValueError):
    """试图创建一个边界比父更宽的子智能体（永远禁止）。"""


def narrow_boundary(parent: Boundary, child: Boundary) -> Boundary:
    """``parent ∩ child``：子边界只能在父边界之内（或相等）。

    Raises:
        BoundaryWidenError: 任一项比父更宽——错误信息写清是哪一项、为什么。
    """
    parent_ws = normalize(parent.workspace)
    child_ws = normalize(child.workspace)
    if not is_within(child_ws, parent_ws):
        raise BoundaryWidenError(
            f"子智能体的工作区 {child_ws} 不在父边界的工作区 {parent_ws} 之内——"
            + "子边界不能比父更宽（工作区只能收窄，不能换到别处或更外层的目录）。"
        )

    child_rank = MODE_RANK[child.mode]
    parent_rank = MODE_RANK[parent.mode]
    if child_rank > parent_rank:
        raise BoundaryWidenError(
            f"子智能体的档位 {child.mode!r} 比父的 {parent.mode!r} 更宽——"
            + "子边界不能比父更宽（档位只能更窄：read-only < workspace-write < danger-full-access）。"
        )

    parent_hosts = set(parent.allowed_hosts)
    unknown_hosts = tuple(host for host in child.allowed_hosts if host not in parent_hosts)
    if unknown_hosts:
        raise BoundaryWidenError(
            "子智能体申请的主机 "
            + "、".join(unknown_hosts)
            + " 不在父边界的 allowed_hosts 白名单内——子边界不能比父更宽。"
        )

    return Boundary(
        workspace=child_ws,
        mode=child.mode,
        write_isolation=child.write_isolation,
        allowed_hosts=child.allowed_hosts,
    )


def narrowed_boundary_ok(parent: Boundary, child: Boundary) -> bool:
    """只回答"能不能收窄"（不抛异常），供调用方做尽早的预检。"""
    try:
        narrow_boundary(parent, child)
    except BoundaryWidenError:
        return False
    return True
