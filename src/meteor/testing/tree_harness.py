"""多智能体测试夹具：树句柄工厂与小树构造（M7-2）。

**现状缺口**（M7 规划时的现状表）：`tests/test_agent_loop.py:38-61` 的 ``make_agent``
硬编码 ``id="root"``，没有 parent / depth / 子句柄工厂；组一棵树只能手写十几个字段。

本模块补上：

* ``build_agent(...)`` —— 造一个 ``AgentHandle``，接受 ``agent_id`` / ``parent_id`` /
  ``logs``（多个智能体**共用一个日志**——血缘与序号由同一个日志分配）/
  ``events`` / ``provider`` / ``workspace`` / ``max_depth`` 等；
* ``AgentTree`` —— 一棵小树的工厂：``tree.child("a")`` 自动填 ``parent_id`` 与
  ``spec.max_depth``（父 → 子递减），``tree.agents`` 是 ``{id: AgentHandle}``；
* ``tree.small()`` —— 现成的"一棵小树"：根 + 两个子节点（多智能体用例的最小形状）；
* ``tree.by_child(parent_id)`` / ``tree.parent_of(agent_id)`` / ``tree.tree_shape()`` ——
  断言用的只读视图（不依赖 Textual）。M7-3 落地后，树级快照用
  ``agent/tree.py`` 的 ``tree_snapshot(root)``（``TreeSnapshot``）；单节点仍看
  ``agent.snapshot()``。

纪律：

* **不写日志的额外事件**——全走 ``agent.record()``（先日志后事件）；
* **共用日志**：树里全部 agent 用同一个 ``InMemoryLog``，否则 ``validate_log``
  的序号连续性会炸（``seq`` 从 1 起连续）；
* **``AgentTree`` 接真的父子指针**：``child.parent`` / ``parent.children`` / ``depth`` /
  ``cancel`` 子令牌与 ``agent/tree.py`` 的 ``spawn_child`` 一致（只是不记
  ``AgentSpawnedEvent``——夹具不替你写日志事件）；深度校验与 ``DepthLimitError``
  在 ``agent/tree.py``，本夹具按同样的递减规则算 ``max_depth``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.cancel import CancelToken
from meteor.context.log import EventLog, InMemoryLog
from meteor.model.base import ModelProvider
from meteor.tools.base import ToolRegistry
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary, Budget, LogEvent

__all__ = ["build_agent", "AgentTree", "tree_shape", "small_tree"]


def build_agent(
    provider: ModelProvider,
    *,
    agent_id: str = "root",
    parent_id: str | None = None,
    workspace: Path,
    logs: EventLog | None = None,
    events: EventStream | None = None,
    tools: ToolRegistry | None = None,
    max_steps: int = 30,
    max_depth: int = 3,
    allowed_tools: tuple[str, ...] | None = None,
    name: str | None = None,
    cancel: CancelToken | None = None,
) -> AgentHandle:
    """造一个 ``AgentHandle``——与 ``tests/test_agent_loop.py`` 的 ``make_agent`` 同形，
    但支持 ``agent_id`` / ``parent_id`` / 共享 ``logs`` / ``max_depth``。
    """
    spec = AgentSpec(
        name=name or agent_id,
        model="deepseek-chat",
        boundary=Boundary(workspace=workspace),
        allowed_tools=allowed_tools,
        budget=Budget(max_steps=max_steps),
        max_depth=max_depth,
    )
    return AgentHandle(
        id=agent_id,
        spec=spec,
        model=provider,
        tools=tools if tools is not None else create_builtin_registry(),
        parent_id=parent_id,
        log=logs if logs is not None else InMemoryLog(),
        events=events if events is not None else EventStream(),
        cancel=cancel if cancel is not None else CancelToken(),
    )


@dataclass
class AgentTree:
    """一棵小树的句柄工厂：``tree.child("a")`` 自动填 ``parent_id`` 与递减的 ``max_depth``。

    Attributes:
        workspace: 所有节点的共同工作区。
        provider: 模型桩（多智能体用例里是 ``ScriptedProvider``——按 agent 分配剧本）。
        log: 全树共享的日志（``validate_log`` 按它查序号连续与血缘）。
        agents: ``{agent_id: AgentHandle}``（按创建顺序）。
    """

    workspace: Path
    provider: ModelProvider
    log: EventLog = field(default_factory=InMemoryLog)
    agents: dict[str, AgentHandle] = field(default_factory=dict)
    start_depth: int = 3

    # -- 构造 --------------------------------------------------------------- #

    def root(
        self,
        agent_id: str = "root",
        *,
        max_steps: int = 30,
        max_depth: int | None = None,
        tools: ToolRegistry | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        events: EventStream | None = None,
    ) -> AgentHandle:
        """建根节点（已存在就直接返回它）。"""
        if agent_id in self.agents:
            return self.agents[agent_id]
        handle = build_agent(
            self.provider,
            agent_id=agent_id,
            parent_id=None,
            workspace=self.workspace,
            logs=self.log,
            events=events,
            tools=tools,
            max_steps=max_steps,
            max_depth=self.start_depth if max_depth is None else max_depth,
            allowed_tools=allowed_tools,
        )
        self.agents[agent_id] = handle
        return handle

    def child(
        self,
        agent_id: str,
        *,
        parent: str | None = None,
        max_steps: int = 30,
        tools: ToolRegistry | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        events: EventStream | None = None,
    ) -> AgentHandle:
        """建一个子智能体（``parent`` 缺省挂到根；``max_depth`` 从父递减）。"""
        if agent_id in self.agents:
            return self.agents[agent_id]
        parent_id = parent if parent is not None else "root"
        if parent_id not in self.agents:
            if parent is None:
                # 缺省父节点（根）不存在时顺手建出来。
                self.root()
            else:
                raise KeyError(
                    f"父节点 {parent_id!r} 不存在（先建它：tree.child({parent_id!r}) 或 tree.root…）"
                )
        parent_agent = self.agents[parent_id]
        handle = build_agent(
            self.provider,
            agent_id=agent_id,
            parent_id=parent_id,
            workspace=self.workspace,
            logs=self.log,
            events=events if events is not None else parent_agent.events,
            tools=tools,
            max_steps=max_steps,
            max_depth=max(0, parent_agent.spec.max_depth - 1),
            allowed_tools=allowed_tools,
            cancel=parent_agent.cancel.child(),
        )
        # 与 ``agent/tree.py`` 的 ``spawn_child`` 同款的真实父子指针（不写日志事件：
        # 夹具的 ``events_of`` 断言假定日志里只有测试自己写的事件）。
        handle.parent = parent_agent
        handle.depth = parent_agent.depth + 1
        parent_agent.children.append(handle)
        self.agents[agent_id] = handle
        return handle

    def small(self, *, children: tuple[str, ...] = ("a", "b")) -> AgentTree:
        """现成的"一棵小树"：根 + 若干直接子节点（多智能体用例的最小形状）。"""
        self.root()
        for child_id in children:
            self.child(child_id, parent="root")
        return self

    # -- 只读视图 ----------------------------------------------------------- #

    def events_of(self, agent_id: str) -> tuple[LogEvent, ...]:
        """该 agent 的事件（从共享日志按 ``agent_id`` 过滤）。"""
        return self.log.events_for(agent_id)

    def by_child(self, parent_id: str | None = None) -> tuple[str, ...]:
        """直接子节点 id（``parent_id=None`` 返回根）。"""
        return tuple(
            aid
            for aid, handle in self.agents.items()
            if (handle.parent_id is None if parent_id is None else handle.parent_id == parent_id)
        )

    def parent_of(self, agent_id: str) -> str | None:
        handle = self.agents.get(agent_id)
        return None if handle is None else handle.parent_id

    def shape(self) -> dict[str, tuple[str | None, int]]:
        """``{agent_id: (parent_id, max_depth)}``——断言树形状用。"""
        return {
            aid: (handle.parent_id, handle.spec.max_depth)
            for aid, handle in self.agents.items()
        }


def tree_shape(tree: AgentTree) -> dict[str, tuple[str | None, int]]:
    """模块级便捷函数（与 ``AgentTree.shape`` 等价）。"""
    return tree.shape()


def small_tree(provider: ModelProvider, workspace: Path) -> AgentTree:
    """便捷入口：根 + 两个子节点。"""
    return AgentTree(workspace=workspace, provider=provider).small()
