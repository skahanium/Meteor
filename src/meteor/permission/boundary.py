"""边界收窄器：``child_boundary = parent ∩ child``（M7-4 / ADR-0004 / ADR-0023）。

ADR-0004 的五条硬约束之一：**子边界 = 父边界 ∩ 子规格，永远不能更宽**。
本模块是那半句话的可执行形态——纯函数、只依赖 ``types.py`` 与 ``permission.paths``：

* **更宽就拒绝**（``BoundaryWidenError``，理由可读），**不静默截断、不悄悄放宽**；
* 三项有宽窄次序：工作区（子 ⊆ 父）、档位（read-only < workspace-write < danger-full-access）、
  主机白名单（子 ⊆ 父）；
* ``write_root``（M7-7 写收窄）：父有写收窄时子必须也有一个写收窄，且落在父工作区之内、
  不能是父工作区本身（不能退回"写整个工作区"）；父没有写收窄时，子可以加一个更窄的
  写目录，但不能指向父工作区之外；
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

    child_write_root = (
        normalize(child.write_root) if child.write_root is not None else None
    )
    if parent.write_root is not None and child.mode != "read-only":
        parent_root = normalize(parent.write_root)
        parent_container = parent_root.parent
        if child_write_root is None:
            raise BoundaryWidenError(
                "父边界有写收窄（write_root），子智能体却要求写整个工作区——"
                + "子边界不能比父更宽（写目录只能收窄，不能丢掉）。"
            )
        # 默认档写隔离：每个子智能体拥有**自己的**私有目录，同属
        # ``<工作区>/.meteor/agents/`` 容器（兄弟目录，不互相覆盖）；其余写收窄
        # 只允许落在父写目录之内。容器本身不能当写目录（那等于共享所有子智能体的目录）。
        is_private_sibling = (
            child_write_root.parent == parent_container
            and parent_container.name == "agents"
            and parent_container.parent.name == ".meteor"
        )
        inside_parent = is_within(child_write_root, parent_root)
        # 只认两种收窄：与父同属 ``.meteor/agents`` 容器的兄弟目录（默认档，每个子智能体
        # 一份），或落在父写目录之内。"子智能体自己的私有目录"本身不算——它只看子工作区，
        # 不看父的写目录；父的 write_root 不在 ``.meteor/agents`` 下时（程序化设置），
        # 它会让子写到父被拒绝的位置。
        if child_write_root == parent_container or not (is_private_sibling or inside_parent):
            if parent.write_isolation == "git-worktree":
                raise BoundaryWidenError(
                    f"子智能体的写目录 {child_write_root} 不在父（工程档 git worktree）的写目录 "
                    + f"{parent_root} 之内——工程档子智能体的世界是它的 worktree：它不能再派"
                    + "会写文件的后代（默认档孙智能体的私有目录在主工作区的 .meteor/agents 下，"
                    + "落在 worktree 之外）。只读后代可以；要嵌套委派请用默认档。"
                )
            raise BoundaryWidenError(
                f"子智能体的写目录 {child_write_root} 不在父写目录的私有容器之内——"
                + "子边界不能比父更宽（写目录只能收窄，不能换到别处或更外层）。"
            )
    elif child_write_root is not None:
        if child_write_root == parent_ws or not is_within(child_write_root, parent_ws):
            raise BoundaryWidenError(
                f"子智能体的写目录 {child_write_root} 不在父工作区 {parent_ws} 之内——"
                + "写目录只能收窄到父工作区里的子目录，不能换到别处或更外层。"
            )

    return Boundary(
        workspace=child_ws,
        mode=child.mode,
        write_isolation=child.write_isolation,
        allowed_hosts=child.allowed_hosts,
        write_root=child_write_root,
    )


def narrowed_boundary_ok(parent: Boundary, child: Boundary) -> bool:
    """只回答"能不能收窄"（不抛异常），供调用方做尽早的预检。"""
    try:
        narrow_boundary(parent, child)
    except BoundaryWidenError:
        return False
    return True
