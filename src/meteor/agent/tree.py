"""智能体树：派生、注册、回收、深度上限与树级快照（M7-3 / ADR-0023）。

**树不是新的一层**（ADR-0004）：它是"循环的参数"这一决定的直接结果——
每个智能体是一个 ``AgentHandle``，父子关系挂在句柄上（``parent`` / ``children`` /
``depth``），整棵树共享一个日志（``EventLog``）。本模块只做五件事：

1. **派生**（``spawn_child``）：校验深度上限 → 接父子引用 → 记 ``AgentSpawnedEvent``；
2. **回收**（``finish_child`` / ``discard_subtree``）：从父的 ``children`` 摘掉 →
   记 ``AgentFinishedEvent``；
3. **深度校验**（``DepthLimitError``）：超过 ``max_depth`` 的派生**拒绝并给出可读原因**；
4. **查询**（``children_of`` / ``descendants`` / ``subtree_ids`` / ``depth_of`` / ``root_of``）；
5. **树级快照**（``tree_snapshot``）：从单节点 ``AgentSnapshot`` **聚合**出
   ``TreeSnapshot``——不另算一套事实（D5）。

三条硬纪律：

* **深度上限按"还能派生几层"算**：``AgentSpec.max_depth`` 是**该节点最多能再往下
  派生几层**（根默认 3 → 最多到第 3 层）。``spawn_child`` 检查父的剩余额度：
  父的 ``max_depth <= 0`` 时再派子会被拒绝（``depth = parent.depth + 1`` 会超出允许的
  深度）。子节点的 ``max_depth`` 缺省 = 父 - 1（不给就更窄也不给更宽）；
* **子句柄的取消令牌是父令牌的 ``child()``**：父取消 → 整棵子树取消，子取消不影响父
  （``cancel.py`` 的既有树形原语，不新发明）；
* **血缘一致**：``AgentSpawnedEvent`` 记在**父**的事件流上（见 ``types.py``），
  ``child_id`` 首次出现在那一条事件里；子智能体每条事件的 ``parent_id`` 与之一致。
  **不引入全局注册表**：树的全部状态都在句柄的父子指针里（根句柄就是入口）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from meteor.cancel import CancelToken
from meteor.context.recovery import read_lineage
from meteor.agent.self_built import begin_self_built_turn
from meteor.types import (
    AgentFinishedEvent,
    AgentSpawnedEvent,
    AgentSpec,
    Budget,
    LogEvent,
    TreeNodeSnapshot,
    TreeSnapshot,
    TurnFinishedEvent,
    TurnStartedEvent,
)

if TYPE_CHECKING:  # pragma: no cover - 类型检查用
    from meteor.agent.handle import AgentHandle

__all__ = [
    "TreeError",
    "DepthLimitError",
    "spawn_child",
    "attach_child",
    "check_spawnable",
    "finish_child",
    "discard_subtree",
    "discard_children",
    "children_of",
    "descendants",
    "subtree_ids",
    "depth_of",
    "root_of",
    "effective_tree_budget",
    "shared_approval_lock",
    "open_turn",
    "tree_snapshot",
]


class TreeError(ValueError):
    """树操作失败（父子关系不合法等）。"""


class DepthLimitError(TreeError):
    """派生被深度上限拒绝——**可读原因**（不是静默截断）。"""


def check_spawnable(parent: AgentHandle, child_id: str) -> None:
    """只做派生前的合法性检查（深度上限、id 唯一性）——不建句柄、不记事件。

    工程档需要在创建 worktree 之前就知道这次派生是否合法：否则脏工作区被拒绝
    前可能已经建了 worktree，或留下了 ``AgentSpawnedEvent``。
    """
    if not child_id or not child_id.strip():
        raise TreeError("子智能体 id 不能为空")
    if child_id == parent.id:
        raise TreeError("子智能体 id 不能与父节点相同")
    tree_root = root_of(parent)
    if child_id in subtree_ids(tree_root):
        raise TreeError(
            f"id {child_id!r} 已在当前树里（整棵树里 id 必须唯一）"
        )
    if parent.spec.max_depth <= 0:
        raise DepthLimitError(
            f"不能为 {parent.id!r} 再派生子智能体：它已到深度上限"
            + f"（depth={parent.depth}，max_depth={parent.spec.max_depth}）。"
            + "继续往下派会超出整棵树的最大深度——请在父节点或更高层完成这项工作；"
            + "确实需要更深才把父规格的 max_depth 调大。"
        )


def spawn_child(
    parent: AgentHandle,
    child_id: str,
    *,
    spec: AgentSpec | None = None,
    model: Any | None = None,
    tools: Any | None = None,
    cancel: CancelToken | None = None,
    record_event: bool = True,
) -> AgentHandle:
    """在 ``parent`` 之下派生一个子智能体并登记（M7-3）。

    做四件事（顺序有讲究）：

    1. **深度校验**：父的 ``max_depth <= 0`` 时拒绝（``DepthLimitError``，理由写清
       "父节点已到最大深度"）；
    2. **接父子引用**：``child.parent = parent``、``parent.children.append(child)``、
       ``child.depth = parent.depth + 1``；
    3. **共享日志**：子句柄沿用父的 ``log``（整棵树共用一个日志，序号连续）；
    4. **记 ``AgentSpawnedEvent``**：**记在父的事件流上**（``agent_id=父``）。

    Args:
        parent: 要派生在其下的父句柄。
        child_id: 子智能体的 id（**整棵树里唯一**：已存在即 ``TreeError``）。
        spec: 子规格；缺省用父的规格并把 ``max_depth`` 减一（"最多再派生几层"）。
            边界在这里做结构层收窄（更宽直接 ``BoundaryWidenError``）；预算与判定器 /
            审批器 / 沙箱的继承是 M7-4 的 ``agent/inheritance.py`` 的 ``inherit_spec`` 的职责。
        model: 子用的模型提供者；缺省沿用父的。
        tools: 子的工具表；缺省沿用父的。
        cancel: 子的取消令牌；缺省用 ``parent.cancel.child()``（父取消级联到子）。
        record_event: 是否记 ``AgentSpawnedEvent``（测试可用 ``False`` 只看结构）。

    Raises:
        DepthLimitError: 父节点已到深度上限。
        TreeError: ``child_id`` 非法或与树里已有节点重名。
        BoundaryWidenError: 子边界比父更宽。
    """
    from meteor.agent.handle import AgentHandle as _AgentHandle
    from meteor.permission.boundary import narrow_boundary

    check_spawnable(parent, child_id)

    # 深度上限沿边递减：显式 spec 也不能把子节点的额度调得比「父 - 1」更大
    # （否则一条链可以绕过根的 max_depth 一路往下派）。
    allowed_depth = max(0, parent.spec.max_depth - 1)
    if spec is None:
        child_spec = replace(parent.spec, max_depth=allowed_depth)
    elif spec.max_depth > allowed_depth:
        child_spec = replace(spec, max_depth=allowed_depth)
    else:
        child_spec = spec
    # 边界在**结构层**也要收窄（M7 审查）：本函数是导出的派生入口，不只
    # ``spawn_inherited_child`` 会调它——只读父派一个 danger-full-access 的子，不能因为
    # "预算 / 判定器的继承是 inheritance.py 的事"就通过。``narrow_boundary`` 是纯函数，
    # 幂等：``spawn_inherited_child`` 已收窄过的 spec 再过一遍结果不变。
    child_spec = replace(
        child_spec, boundary=narrow_boundary(parent.spec.boundary, child_spec.boundary)
    )
    child: _AgentHandle = _AgentHandle(
        id=child_id,
        spec=child_spec,
        model=parent.model if model is None else model,
        # 子句柄沿用父的注册表**对象**（恢复后的 wiring、技能 / MCP 工具都靠这张共享表
        # 传播）。自造工具 L2 的作用域不靠"一人一张表"，而靠注册时把共用同一张表的
        # 树外句柄拆成副本（``agent/self_built.py::_detach_foreign``，ADR-0026）。
        tools=parent.tools if tools is None else tools,
        parent_id=parent.id,
        log=parent.log,
        events=parent.events,
        cancel=parent.cancel.child() if cancel is None else cancel,
    )
    attach_child(parent, child)

    if record_event:
        parent.record(
            AgentSpawnedEvent(
                agent_id=parent.id,
                parent_id=parent.parent_id,
                child_id=child_id,
                child_name=child_spec.name,
                depth=child.depth,
                max_depth=child_spec.max_depth,
                model=child_spec.model,
                # 派生那一刻生效的工具白名单与预算：恢复只认日志，不记就会沿用父的
                # （收窄过的子智能体恢复后拿回全部工具与更宽的预算）。
                allowed_tools=child_spec.allowed_tools,
                budget_max_steps=child_spec.budget.max_steps,
                budget_max_tokens=child_spec.budget.max_tokens,
                budget_max_cost_cents=(
                    round(child_spec.budget.max_cost * 100)
                    if child_spec.budget.max_cost is not None
                    else None
                ),
            )
        )
    return child


def attach_child(parent: AgentHandle, child: AgentHandle) -> None:
    """把一个已构造好的子句柄接到 ``parent`` 之下——**不记** ``AgentSpawnedEvent``。

    与 ``spawn_child`` 的"接父子引用"是同一段接线，只写一遍：父指针 / 子列表 / 深度 /
    树级预算，以及"父结束 → 子必须结束"的取消级联与回收钩子（每个父只挂一次）。
    重复接到同一个父上是幂等的（不会在 ``children`` 里出现两次）。

    恢复与分叉（M7-9）从日志血缘重建句柄树时用它：那时 ``AgentSpawnedEvent`` 早已在
    日志里，不能再记一条；取消令牌由调用方在构造子句柄时传 ``parent.cancel.child()``。
    """
    child.parent_id = parent.id
    child.parent = parent
    child.depth = parent.depth + 1
    child.tree_budget = effective_tree_budget(parent)
    if not any(existing is child for existing in parent.children):
        parent.children.append(child)
    if parent.reap_hook is None:
        # 父结束 → 子必须结束（ADR-0023）：每个父只挂一次「取消即回收子树」的回调
        # （不往 loop.py 加行）；回收钩子给异常路径（``abort_unfinished_turn``）复用，
        # ``replace_cancel`` 换令牌时会重新挂到新令牌上（见 ``AgentHandle.replace_cancel``）。
        parent.reap_hook = lambda reason: discard_children(parent, reason=reason)
        parent.cancel.on_cancel(
            lambda _reason, _parent=parent: _parent.reap_children("cancelled")
        )


def finish_child(
    parent: AgentHandle,
    child: AgentHandle,
    *,
    reason: str = "completed",
    record_event: bool = True,
    discard_worktree: bool = False,
) -> None:
    """回收一个子智能体：从父的 ``children`` 摘掉，记 ``AgentFinishedEvent``（M7-3）。

    ``AgentFinishedEvent`` **记在子智能体自己的事件流上**（``agent_id=子``）——
    结束是它自己的事。重复回收幂等（子已摘掉就不再写事件）。

    ``discard_worktree=True`` 只在父取消 / 父异常结束的整树回收路径传（M7-8）：
    丢弃工程档子智能体的 worktree 不留孤儿；子智能体自己出错 / 正常结束时保留
    worktree 给父智能体审查、合并或显式放弃。
    """
    if child in parent.children:
        parent.children.remove(child)
        if discard_worktree:
            _discard_child_worktree(parent, child)
        if record_event and reason:
            if _has_open_turn(child.log.all_events(), [child.id]):
                # 子的 turn 还开着：它的收尾事件（工具结果 / 取消 / turn 结束）还没落账，
                # 现在记"已结束"会排在它们前面。先挂起，等 turn 收尾时由
                # ``agent/cleanup.py::abort_unfinished_turn`` 补记。
                child.pending_finish_reason = reason
            else:
                child.record(
                    AgentFinishedEvent(agent_id=child.id, parent_id=parent.id, reason=reason)
                )


def _discard_child_worktree(parent: AgentHandle, child: AgentHandle) -> None:
    """父取消 / 异常结束回收子树时，顺手清理它的工程档 worktree（不留孤儿）。

    只在 ``discard_worktree=True`` 的整树回收路径（父取消 / 父异常结束 / 派生失败）
    调用。子智能体**自己**正常完成、出错或被取消时 worktree **保留**给父智能体审查、
    合并或显式放弃（父可能还在跑，产物对它有用）。清理失败不覆盖原始收尾流程。
    """
    boundary = child.spec.boundary
    if boundary.write_isolation != "git-worktree":
        return
    root = root_of(parent)
    root_ws = root.spec.boundary.workspace
    try:
        from meteor.agent.worktrees import discard_worktree, worktree_for

        discard_worktree(root_ws, child.id)
        target = worktree_for(root_ws, child.id)
        worktrees = getattr(root, "worktrees", None)
        if isinstance(worktrees, list):
            worktrees[:] = [item for item in worktrees if item != target]
    except Exception:  # noqa: BLE001 - 清理失败不能覆盖收尾
        return


def discard_subtree(parent: AgentHandle, child: AgentHandle, *, reason: str = "cancelled") -> None:
    """回收 ``child`` 及其全部后代（先收叶子，后收根）——父取消 / 异常路径用（M7-3）。

    先取消 ``child`` 的令牌（还在跑的子树立即停下），再把每一对父子从树上摘掉并记
    ``AgentFinishedEvent``（``reason``）。
    """
    try:
        child.cancel.cancel(reason)
    except Exception:  # noqa: BLE001 - 取消失败不能阻止回收与记账
        pass
    for grandchild in list(child.children):
        discard_subtree(child, grandchild, reason=reason)
    finish_child(parent, child, reason=reason, discard_worktree=True)


def discard_children(agent: AgentHandle, *, reason: str = "cancelled") -> None:
    """父智能体结束时回收仍在树上的子节点（M7-3 / ADR-0023：父结束则子必须结束）。

    只处理**仍挂在** ``agent.children`` 上的节点（已经 ``finish_child`` 回收过的
    不会重复记事件）；每个子节点连子树一起取消令牌并记 ``AgentFinishedEvent``。
    ``reason="completed"`` 时已完成（``status == "completed"``）的子保留该原因，
    其余未完成的子记为 ``"cancelled"``——不把没跑完的子说成"完成"。
    """
    for child in list(agent.children):
        child_reason = "cancelled" if reason == "completed" and child.status != "completed" else reason
        try:
            discard_subtree(agent, child, reason=child_reason)
        except Exception:  # noqa: BLE001 - 一个节点回收失败不能阻止其余节点回收
            continue


def children_of(agent: AgentHandle) -> tuple[AgentHandle, ...]:
    """直接子句柄（按派生顺序）。"""
    return tuple(agent.children)


def descendants(agent: AgentHandle) -> tuple[AgentHandle, ...]:
    """``agent`` 的全部后代句柄（先序，不含自己）。"""
    out: list[AgentHandle] = []
    for child in agent.children:
        out.append(child)
        out.extend(descendants(child))
    return tuple(out)


def subtree_ids(agent: AgentHandle) -> tuple[str, ...]:
    """``agent`` 自己 + 全部后代的 id（先序）。"""
    return (agent.id, *(child.id for child in descendants(agent)))


def depth_of(agent: AgentHandle) -> int:
    """``agent`` 在树里的深度（根为 0）。"""
    return agent.depth


def root_of(agent: AgentHandle) -> AgentHandle:
    """沿 ``parent`` 指针走到根（根 = ``parent is None`` 的那个）。"""
    current = agent
    seen: set[int] = set()
    while current.parent is not None and id(current) not in seen:
        seen.add(id(current))
        current = current.parent
    return current


def effective_tree_budget(agent: AgentHandle) -> Budget:
    """该智能体所在树的**树级预算**（M7-4）：根的显式 ``tree_budget`` 优先；
    根没显式给时用根自己的 ``spec.budget``（根 = 树的会话累计账本）。

    任意节点都沿 ``parent`` 走到根再取——非根的 ``tree_budget`` 只是继承来的副本，
    不能拿它当"树级总量"的来源（那会让某一层的节点预算变成整棵树的上限）。
    """
    root = root_of(agent)
    explicit = root.tree_budget
    if isinstance(explicit, Budget):
        return explicit
    return root.spec.budget


def shared_approval_lock(agent: AgentHandle) -> asyncio.Lock:
    """整棵树共用的审批锁（M7-11）：挂在根句柄上、首次用到时创建。

    M3 时每批并行工具一把锁就够（只有根一个智能体）；多智能体之后，两个子智能体
    同时 ``ask`` 会让提示叠在一起——锁的粒度必须是**整棵树**。非根节点沿 ``parent``
    走到根再取，和树级预算同一口径（恢复 / 分叉重建的树也成立）。
    """
    root = root_of(agent)
    lock = root.approval_lock
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        root.approval_lock = lock
    return lock


def tree_snapshot(agent: AgentHandle) -> TreeSnapshot:
    """从单节点 ``AgentSnapshot`` **聚合**出整棵树的 ``TreeSnapshot``（D5）。

    节点按**先序遍历**（根在前，子节点跟在各自父节点之后）。每个节点含：
    单节点快照（``agent.snapshot()``，语义零变化）、深度、子 id、该节点的预算规格。
    """
    root = root_of(agent)
    nodes: list[TreeNodeSnapshot] = []

    def visit(handle: AgentHandle) -> None:
        nodes.append(
            TreeNodeSnapshot(
                agent=handle.snapshot(),
                depth=handle.depth,
                children=tuple(child.id for child in handle.children),
                budget=handle.spec.budget,
            )
        )
        for child in handle.children:
            visit(child)

    visit(root)
    return TreeSnapshot(root_id=root.id, nodes=tuple(nodes))


def _has_open_turn(events: Sequence[LogEvent], agent_ids: Iterable[str]) -> bool:
    """这些智能体里有没有哪一个的 turn 还开着（按日志顺序配对开始 / 收尾）。"""
    wanted = set(agent_ids)
    open_turns: dict[str, str] = {}
    for event in events:
        if isinstance(event, TurnStartedEvent):
            if event.agent_id in wanted:
                open_turns[event.agent_id] = event.turn_id
        elif isinstance(event, TurnFinishedEvent):
            if open_turns.get(event.agent_id) == event.turn_id:
                open_turns.pop(event.agent_id, None)
    return bool(open_turns)


def open_turn(agent: AgentHandle, turn_id: str) -> None:
    """记一条 ``TurnStartedEvent``；非根智能体在没有祖先 turn 开着时，由父链托管续写。

    子智能体正常只在父的循环里跑（``delegate`` 在父的工具调用里执行子的 ``run_agent``），
    所以子的 turn 开始时一定有祖先的 turn 开着（``validate_log`` 不变量 8）。但**恢复 /
    分叉出的非根智能体**可以直接续写——那时所有 turn 都已收尾，续写出来的日志会被严格
    恢复拒绝。这里在祖先链上按 根 → 父 的顺序各开一个 ``host-<turn_id>-<祖先 id>``
    边界，把续写托管给父链；轮次结束时由 ``agent/cleanup.py`` 按相反顺序收尾（见
    ``abort_unfinished_turn``）。正常委派（祖先 turn 已开着）不会多记任何事件。
    """
    events = agent.log.all_events()
    lineage = read_lineage(events)
    ancestors = lineage.ancestors(agent.id)
    if ancestors and not _has_open_turn(events, ancestors):
        for ancestor in reversed(ancestors):  # 根 → … → 直接父
            parent_id = lineage.parent_of(ancestor)
            host_id = f"host-{turn_id}-{ancestor}"
            agent.host_turns.append((ancestor, parent_id, host_id))
            agent.record(
                TurnStartedEvent(agent_id=ancestor, parent_id=parent_id, turn_id=host_id)
            )
    agent.record(TurnStartedEvent(agent_id=agent.id, parent_id=agent.parent_id, turn_id=turn_id))
    # turn 边界：自造工具 L2 在这里结算"连续 N 轮没被调用"的摘除（M7-13 / ADR-0026）——
    # 摘除会改工具说明书前缀，只在轮次边界做，轮次中间不动。
    begin_self_built_turn(agent)
