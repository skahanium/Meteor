"""子智能体的边界与预算继承（M7-4 / M7-5 / ADR-0004 / ADR-0023）。

ADR-0004 的两条硬约束在这里落地：

1. **子边界 = 父边界 ∩ 子规格，永远不能更宽**——``inherit_spec`` 调
   ``permission.boundary.narrow_boundary``（更宽直接 ``BoundaryWidenError``）；
2. **预算有树级总量和每节点上限**——每节点上限是子 spec 的 ``budget``（不得比父宽：
   ``max_tokens`` / ``max_cost`` 只能更小或相同）；树级总量 = 根的会话累计账本，
   子句柄继承父的 ``tree_budget``。

另外三条配套决定：

* **判定器从父引擎派生**（``PermissionEngine.derive_child``）：继承规则 / 额外根 /
  宪法层 / 只读根，**只收窄**；
* **MCP 与钩子的保守默认**：子智能体继承父的钩子注册表，但**不默认拿到 MCP 工具**
  （``mcp__*`` 只在子规格显式列出时才给）——委派是贵的，不该默认把外部工具也交出去；
* **资源清理沿树**：``tree_cleanup`` 收集整棵树的登记簿（会话关闭时跑）。

**落点（M7-5 起）**：实现放在 ``agent/`` 里——``agent/delegate.py`` 要派生继承后的子
智能体，但 ``agent/`` 不能依赖 ``app/``（守卫）。引擎派生默认直接走
``parent.engine.derive_child``；``app/inheritance.py`` 仍是 ``app/`` 与测试的公开入口，
并保留通过 ``wire_child_permissions`` 派生引擎的装配包装。底层 ``permission/`` 只依赖
``types`` / ``cancel``，方向仍然向下。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

from meteor.agent.handle import AgentHandle
from meteor.agent.tree import descendants, effective_tree_budget, spawn_child
from meteor.permission.boundary import narrow_boundary
from meteor.types import AgentSpec, Boundary, Budget

__all__ = [
    "InheritanceError",
    "inherit_spec",
    "inherit_budget",
    "allowed_tool_names_for_child",
    "spawn_inherited_child",
    "tree_cleanup",
    "MCP_TOOL_PREFIX",
]

#: MCP 工具名前缀（与 ``mcp/tools.py`` 一致；这里不导入 ``mcp/``，避免继承逻辑
#: 认识 MCP 的实现细节——只需要这个约定）。
MCP_TOOL_PREFIX = "mcp__"

#: 派生引擎的接线钩子（``app/`` 可选传入 ``wire_child_permissions``）。
EngineWirer = Callable[[AgentHandle, Any, Boundary], None]


class InheritanceError(ValueError):
    """子规格在继承后仍然不合法（预算比父宽 / 工具表无法收窄等）。"""


def inherit_budget(parent_budget: Budget, child_budget: Budget | None) -> Budget:
    """子预算不得比父宽（``max_tokens`` / ``max_cost`` 只能更小或相同）。

    **``None`` 在子预算里的含义是"沿用父的"**（不是"不设上限"）——
    一个 ``Budget(max_steps=30)`` 的默认子规格不该悄悄把父的 token 上限变成无限，
    那正是"子比父宽"最隐蔽的一种。

    * ``max_tokens`` / ``max_cost``：子给了更大的值 → ``InheritanceError``；
      没给（``None``）→ 继承父的；
    * ``max_steps``（每节点每轮）取两者较小者：子不能比父跑更多步。
    """
    base = parent_budget if child_budget is None else child_budget

    parent_tokens = parent_budget.max_tokens
    child_tokens = base.max_tokens
    if child_tokens is None:
        child_tokens = parent_tokens
    elif parent_tokens is not None and child_tokens > parent_tokens:
        raise InheritanceError(
            f"子智能体的 max_tokens={child_tokens} 大于父的 {parent_tokens}——"
            + "预算不能比父更宽（只能更小或相同）。"
        )

    parent_cost = parent_budget.max_cost
    child_cost = base.max_cost
    if child_cost is None:
        child_cost = parent_cost
    elif parent_cost is not None and child_cost > parent_cost:
        raise InheritanceError(
            f"子智能体的 max_cost={child_cost} 大于父的 {parent_cost}——"
            + "预算不能比父更宽（只能更小或相同）。"
        )

    return Budget(
        max_steps=min(base.max_steps, parent_budget.max_steps),
        max_tokens=child_tokens,
        max_cost=child_cost,
    )


def inherit_spec(
    parent_spec: AgentSpec,
    child_spec: AgentSpec | None = None,
) -> AgentSpec:
    """算出子智能体的**生效规格**：边界收窄 + 预算不更宽 + 深度递减。

    ``child_spec`` 缺省时等价于"用父的规格，但边界 / 深度按规则收窄"：
    ``max_depth = max(0, parent.max_depth - 1)``、``allowed_tools`` 沿用父的、
    ``budget`` 沿用父的。

    Raises:
        BoundaryWidenError: 子边界任一项比父宽（``permission.boundary.narrow_boundary``）。
        InheritanceError: 子预算比父宽。
    """
    if child_spec is None:
        child_spec = replace(
            parent_spec,
            max_depth=max(0, parent_spec.max_depth - 1),
        )
    narrowed_boundary = narrow_boundary(parent_spec.boundary, child_spec.boundary)
    budget = inherit_budget(parent_spec.budget, child_spec.budget)
    return replace(
        child_spec,
        boundary=narrowed_boundary,
        budget=budget,
        max_depth=min(child_spec.max_depth, max(0, parent_spec.max_depth - 1)),
    )


def allowed_tool_names_for_child(
    parent: AgentHandle,
    explicit: tuple[str, ...] | None,
) -> tuple[str, ...]:
    """算出子智能体实际能用的工具名（收窄 + MCP 保守默认）。

    * ``explicit is None``：父的全部工具**减去 ``mcp__*``**（保守默认——子默认不给 MCP）；
    * 给了 ``explicit``：与父当前可用的工具名**求交**（子不能用到父都没有的工具），
      且 ``mcp__*`` 只在显式列出时才保留。
    """
    parent_allowed = parent.spec.allowed_tools
    parent_names = parent.tools.names()
    if parent_allowed is not None:
        parent_names = tuple(name for name in parent_names if name in set(parent_allowed))
    parent_set = set(parent_names)
    if explicit is None:
        return tuple(name for name in parent_names if not name.startswith(MCP_TOOL_PREFIX))
    requested = [name for name in explicit if name in parent_set]
    return tuple(requested)


def spawn_inherited_child(
    parent: AgentHandle,
    child_id: str,
    *,
    child_spec: AgentSpec | None = None,
    model: Any | None = None,
    record_event: bool = True,
    _wire_engine: EngineWirer | None = None,
) -> AgentHandle:
    """派生一个**继承父边界与预算**的子智能体（M7-4 的组装入口）。

    做这些事（顺序有讲究——先算完、再建）：

    1. ``inherit_spec``：边界收窄（更宽直接拒）+ 预算不更宽 + 深度递减；``child_spec``
       缺省用父的规格；
    2. 工具表：``allowed_tool_names_for_child``（收窄 + MCP 保守默认）写进子 spec；
    3. ``agent.tree.spawn_child``：接父子引用、共享日志、挂 ``parent.cancel.child()``、
       记 ``AgentSpawnedEvent``；
    4. **判定器派生**：父引擎 ``derive_child(boundary=子边界)``（继承规则 / 额外根 /
       宪法层 / 只读根，只收窄）；审批器与沙箱、钩子沿用父的；
       子的 ``mcp`` 保持 ``None``（不默认把外部工具交给子）；
    5. **树级预算**：子句柄继承 ``tree.effective_tree_budget(parent)``。

    ``_wire_engine`` 只给 ``app/inheritance.py`` 用：把引擎派生接到
    ``wire_child_permissions`` 上；缺省直接调 ``parent.engine.derive_child``。

    Raises:
        BoundaryWidenError / InheritanceError / DepthLimitError / TreeError.
    """
    effective_spec = inherit_spec(parent.spec, child_spec)
    allowed = allowed_tool_names_for_child(parent, effective_spec.allowed_tools)
    effective_spec = replace(effective_spec, allowed_tools=allowed)

    child = spawn_child(
        parent,
        child_id,
        spec=effective_spec,
        model=model,
        tools=parent.tools,
        record_event=record_event,
    )
    if model is None:
        # 模型栈（app/model_wiring.py 的 ``ModelStack``）通过 duck typing 给每个
        # 智能体一份"事件记到自己日志上"的视图；agent/ 不导入 app/，只认这个方法。
        derive_model = getattr(parent.model, "with_agent", None)
        if callable(derive_model):
            from meteor.model.base import ModelProvider

            child.model = cast(ModelProvider, derive_model(child))
    # 判定器从父引擎派生：继承规则 / extra_roots / constitutional_extra / readonly_roots。
    parent_engine = parent.engine
    if parent_engine is not None and hasattr(parent_engine, "derive_child"):
        if _wire_engine is not None:
            _wire_engine(child, parent_engine, effective_spec.boundary)
        else:
            child.engine = parent_engine.derive_child(boundary=effective_spec.boundary)
    else:
        child.engine = parent_engine
    child.approver = parent.approver
    child.sandbox = parent.sandbox
    child.hooks = parent.hooks
    child.mcp = None  # 保守默认：不把 MCP 运行时交给子智能体
    child.prices = parent.prices
    child.max_output_chars = parent.max_output_chars
    child.full_output_dir = parent.full_output_dir
    child.snapshot_store = parent.snapshot_store
    child.tree_budget = effective_tree_budget(parent)
    return child


def tree_cleanup(root: AgentHandle, reason: str = "session_close") -> list[str]:
    """会话关闭时沿树收集清理：根与全部后代的 ``cleanup`` 登记簿各跑一遍。

    返回各节点清理的错误列表（与 ``CleanupRegistry.errors`` 拼在一起），不抛异常——
    多个节点里某一个清理失败不能阻止其余节点清理。
    """
    errors: list[str] = []
    for handle in (root, *descendants(root)):
        try:
            handle.cleanup.run(reason)
        except Exception as exc:  # noqa: BLE001 - 清理失败不能阻止后续
            errors.append(f"{handle.id}: {type(exc).__name__}: {exc}")
        errors.extend(f"{handle.id}: {item}" for item in handle.cleanup.errors)
    return errors
