"""子智能体的边界与预算继承的**应用入口**（M7-4 / M7-5 / ADR-0004 / ADR-0023）。

核心实现在 ``agent/inheritance.py``（``agent/delegate.py`` 需要调用它，而
``agent/`` 不能依赖 ``app/``）。本模块保留公开导出，并把引擎派生接到
``wire_child_permissions``（``app/permissions.py``）上——**这是 app 层
"新分支要重装什么"的既有接缝**，测试与 ``session_wiring`` 继续从这里导入。

三条硬约束不变：

1. **子边界 = 父边界 ∩ 子规格，永远不能更宽**——``inherit_spec`` 调
   ``permission.boundary.narrow_boundary``（更宽直接 ``BoundaryWidenError``）；
2. **预算有树级总量和每节点上限**——每节点上限是子 spec 的 ``budget``（不得比父宽：
   ``max_tokens`` / ``max_cost`` 只能更小或相同）；树级总量 = 根的会话累计账本，
   子句柄继承父的 ``tree_budget``；
3. **判定器从父引擎派生**（``PermissionEngine.derive_child``）：继承规则 / 额外根 /
   宪法层 / 只读根，**只收窄**。

另外两条配套决定：

* **MCP 与钩子的保守默认**：子智能体继承父的钩子注册表，但**不默认拿到 MCP 工具**
  （``mcp__*`` 只在子规格显式列出时才给）——委派是贵的，不该默认把外部工具也交出去；
* **资源清理沿树**：``tree_cleanup`` 收集整棵树的登记簿（会话关闭时跑）。
"""

from __future__ import annotations

from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.agent.inheritance import (
    MCP_TOOL_PREFIX,
    InheritanceError,
    allowed_tool_names_for_child,
    inherit_budget,
    inherit_spec,
    spawn_inherited_child as _spawn_inherited_child,
    tree_cleanup,
)
from meteor.app.permissions import wire_child_permissions
from meteor.types import AgentSpec, Boundary

__all__ = [
    "InheritanceError",
    "inherit_spec",
    "inherit_budget",
    "allowed_tool_names_for_child",
    "spawn_inherited_child",
    "tree_cleanup",
    "MCP_TOOL_PREFIX",
]


def _wire_child_engine(agent: AgentHandle, parent_engine: Any, boundary: Boundary) -> None:
    """app 层的引擎派生接线：走 ``wire_child_permissions``（M7-4 的单一入口）。"""
    wire_child_permissions(agent, parent_engine=parent_engine, boundary=boundary)


def spawn_inherited_child(
    parent: AgentHandle,
    child_id: str,
    *,
    child_spec: AgentSpec | None = None,
    model: Any | None = None,
    record_event: bool = True,
) -> AgentHandle:
    """派生一个继承父边界与预算的子智能体（公开入口；引擎派生走 ``wire_child_permissions``）。"""
    return _spawn_inherited_child(
        parent,
        child_id,
        child_spec=child_spec,
        model=model,
        record_event=record_event,
        _wire_engine=_wire_child_engine,
    )
