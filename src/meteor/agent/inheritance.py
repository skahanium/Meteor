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
from pathlib import Path
from typing import Any, cast

from meteor.agent.handle import AgentHandle
from meteor.agent.private_dirs import (
    PrivateDirError,
    prepare_private_dir,
    private_dir_for,
    register_private_dir,
)
from meteor.agent.tree import check_spawnable, descendants, effective_tree_budget, root_of, spawn_child
from meteor.agent.worktrees import (
    WorktreeError,
    WorktreeUnavailable,
    create_worktree,
    register_worktree,
    worktree_for,
)
from meteor.permission.boundary import BoundaryWidenError, narrow_boundary
from meteor.permission.paths import normalize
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
    2. **两档写隔离（M7-7 / M7-8）**：
       * 默认档 ``write_isolation == "private-dir"``：把写收窄到 **主工作区** 的
         ``.meteor/agents/<agent_id>/``（读工作区照旧）——继承来的父私有写目录不沿用，
         每个子智能体有自己的目录；目录在建句柄后创建、权限 ``0o700``，并登记到根句柄
         供会话关闭清理；
       * 工程档 ``write_isolation == "git-worktree"``：基于当前 ``HEAD`` 创建
         ``.meteor/worktrees/<agent_id>`` 并把子边界收窄到该 worktree（工作区 = 写目录 =
         worktree）；非 Git / 零 commit 自动降级为默认档并记 ``WorktreeEvent(degraded)``
         告知父智能体；主工作区有未提交改动按 D8 拒绝创建；
    3. 工具表：``allowed_tool_names_for_child``（收窄 + MCP 保守默认）写进子 spec；
    4. ``agent.tree.spawn_child``：接父子引用、共享日志、挂 ``parent.cancel.child()``、
       记 ``AgentSpawnedEvent``；
    5. **判定器派生**：父引擎 ``derive_child(boundary=子边界)``（继承规则 / 额外根 /
       宪法层 / 只读根，只收窄）；审批器与沙箱、钩子沿用父的；
       子的 ``mcp`` 保持 ``None``（不默认把外部工具交给子）；
    6. **树级预算**：子句柄继承 ``tree.effective_tree_budget(parent)``。

    ``_wire_engine`` 只给 ``app/inheritance.py`` 用：把引擎派生接到
    ``wire_child_permissions`` 上；缺省直接调 ``parent.engine.derive_child``。

    Raises:
        BoundaryWidenError / InheritanceError / PrivateDirError / DepthLimitError / TreeError.
    """
    source = (
        child_spec
        if child_spec is not None
        else replace(parent.spec, max_depth=max(0, parent.spec.max_depth - 1))
    )
    root = root_of(parent)
    root_workspace = normalize(root.spec.boundary.workspace)
    requested_isolation = source.boundary.write_isolation
    effective_isolation = requested_isolation
    isolation_notice = ""
    # 工程档：先确认这次派生本身合法（深度 / id），再处理 worktree——脏工作区拒绝时
    # 不能留下半截 worktree 或 AgentSpawnedEvent。
    check_spawnable(parent, child_id)
    # 先做与 worktree 无关的合法性预检（预算不更宽 / 边界不更宽），避免建好
    # worktree 后才发现规格非法、留下需要回收的半成品。
    inherit_budget(parent.spec.budget, source.budget)
    use_worktree = (
        requested_isolation == "git-worktree"
        and source.boundary.mode != "read-only"
    )
    own_worktree: Path | None = None
    if use_worktree:
        # 创建前先做边界收窄预检（纯数据）：父边界装不下这个 worktree 时
        # 不创建、也不留半成品。之后 ``inherit_spec`` 还会再校验一次。
        candidate = normalize(worktree_for(root_workspace, child_id))
        try:
            narrow_boundary(
                parent.spec.boundary,
                replace(
                    source.boundary,
                    workspace=candidate,
                    write_root=candidate,
                    write_isolation="git-worktree",
                ),
            )
        except BoundaryWidenError as exc:
            raise InheritanceError(
                f"无法为子智能体创建工程档 worktree：{exc}"
            ) from exc
        try:
            info = create_worktree(root_workspace, child_id)
            own_worktree = info.path
            register_worktree(root, info.path)
        except WorktreeUnavailable as exc:
            # 非 Git 仓库 / 零 commit：自动降级为默认档私有目录，并明确告知父智能体。
            use_worktree = False
            effective_isolation = "private-dir"
            isolation_notice = str(exc)
        except WorktreeError as exc:
            raise InheritanceError(f"无法创建子智能体工程档 worktree：{exc}") from exc
    use_private_dir = (
        effective_isolation == "private-dir"
        and source.boundary.mode != "read-only"
    )
    own_root: Path | None = None
    if use_private_dir:
        # 先算出这个子智能体自己的写目录（**根工作区**的 ``.meteor/agents/<id>/``），
        # 再让收窄器校验它是否落在父写目录的容器内；每个子智能体有自己的目录，
        # 不沿用父的写目录，也不随 spec 的子工作区漂移——产物清单与关闭清理都以
        # 根工作区为基准。
        own_root = normalize(private_dir_for(root_workspace, child_id))
        source_for_narrow = replace(
            source,
            boundary=replace(
                source.boundary,
                write_root=own_root,
                write_isolation="private-dir",
            ),
        )
    elif use_worktree and own_worktree is not None:
        # 工程档：子边界收窄到 worktree 本身（工作区 = worktree，写收窄 = worktree）。
        # 收窄器会校验 worktree 落在父工作区之内。
        source_for_narrow = replace(
            source,
            boundary=replace(
                source.boundary,
                workspace=own_worktree,
                write_root=own_worktree,
                write_isolation="git-worktree",
            ),
        )
    else:
        source_for_narrow = source
    try:
        effective_spec = inherit_spec(parent.spec, source_for_narrow)
    except Exception:
        if use_worktree and own_worktree is not None:
            _discard_worktree_failure(root_workspace, child_id, own_worktree, root)
        raise
    if use_private_dir and (
        own_root is None
        or effective_spec.boundary.write_root != own_root
        or effective_spec.boundary.write_isolation != "private-dir"
    ):
        use_private_dir = False
    if use_worktree and (
        own_worktree is None
        or effective_spec.boundary.write_root != own_worktree
        or effective_spec.boundary.workspace != own_worktree
        or effective_spec.boundary.write_isolation != "git-worktree"
    ):
        # 收窄器不接受这个 worktree（例如父边界是更窄的子工作区）——丢掉它再报错。
        _discard_worktree_failure(root_workspace, child_id, own_worktree, root)
        raise InheritanceError(
            f"子智能体的 worktree {own_worktree} 无法收窄到父边界内——拒绝派生。"
        )
    allowed = allowed_tool_names_for_child(parent, effective_spec.allowed_tools)
    effective_spec = replace(effective_spec, allowed_tools=allowed)

    try:
        child = spawn_child(
            parent,
            child_id,
            spec=effective_spec,
            model=model,
            tools=parent.tools,  # 共享注册表对象；L2 作用域靠注册时拆开（ADR-0026）
            record_event=record_event,
        )
    except Exception:
        if use_worktree and own_worktree is not None:
            _discard_worktree_failure(root_workspace, child_id, own_worktree, root)
        raise
    if record_event:
        # 工程档的两条记账（创建 / 降级）与 ``AgentSpawnedEvent`` 同开关：测试用
        # ``record_event=False`` 只看结构时，不该多出一条事件。
        from meteor.types import WorktreeEvent

        if use_worktree and own_worktree is not None:
            parent.record(
                WorktreeEvent(
                    agent_id=parent.id,
                    parent_id=parent.parent_id,
                    action="created",
                    child_id=child.id,
                    path=str(own_worktree),
                    branch=f"meteor/{child.id}",
                    reason="工程档写隔离：基于 HEAD 创建独立 worktree",
                )
            )
        if effective_isolation == "private-dir" and requested_isolation == "git-worktree":
            parent.record(
                WorktreeEvent(
                    agent_id=parent.id,
                    parent_id=parent.parent_id,
                    action="degraded",
                    child_id=child.id,
                    reason=isolation_notice or "工程档不可用，已降级为默认档私有目录",
                )
            )
    # 派生后半段（目录 / 模型视图 / 引擎派生）失败时，子句柄已经挂在树上、
    # ``AgentSpawnedEvent`` 已经落账——必须把子节点摘掉、记 ``AgentFinishedEvent(error)``、
    # 丢弃它的工程档 worktree，再把原因抛给调用方；否则会留下"派生被拒绝却多出一个
    # 子节点 + 一个孤儿 worktree"的半成品。
    try:
        _finish_spawn(
            parent,
            child,
            root=root,
            root_workspace=root_workspace,
            child_id=child_id,
            use_private_dir=use_private_dir,
            effective_spec=effective_spec,
            model=model,
            _wire_engine=_wire_engine,
        )
    except Exception:
        from meteor.agent.tree import finish_child

        finish_child(parent, child, reason="error", discard_worktree=True)
        if use_private_dir:
            try:
                prepared = private_dir_for(root_workspace, child_id)
                private_dirs = getattr(root, "private_dirs", None)
                if isinstance(private_dirs, list):
                    private_dirs[:] = [item for item in private_dirs if item != prepared]
            except Exception:  # noqa: BLE001 - 清理失败不覆盖原始异常
                pass
        raise
    return child


def _finish_spawn(
    parent: AgentHandle,
    child: AgentHandle,
    *,
    root: AgentHandle,
    root_workspace: Path,
    child_id: str,
    use_private_dir: bool,
    effective_spec: AgentSpec,
    model: Any | None,
    _wire_engine: EngineWirer | None,
) -> None:
    """派生的后半段：建私有目录、派生模型视图与判定器、继承运行期协作对象。"""
    if use_private_dir:
        try:
            prepared = prepare_private_dir(root_workspace, child_id)
        except PrivateDirError as exc:
            raise InheritanceError(f"无法准备子智能体私有目录：{exc}") from exc
        register_private_dir(root, prepared)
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


def _discard_worktree_failure(
    root_workspace: Path, child_id: str, path: Path | None, root: AgentHandle
) -> None:
    """收窄失败时清理刚创建的 worktree（不留孤儿）。"""
    from meteor.agent.worktrees import discard_worktree

    try:
        discard_worktree(root_workspace, child_id)
    except Exception:  # noqa: BLE001 - 清理失败不覆盖拒绝原因
        pass
    if path is not None:
        worktrees = getattr(root, "worktrees", None)
        if isinstance(worktrees, list):
            worktrees[:] = [item for item in worktrees if item != path]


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
