"""分叉：从某条事件起投影另一条路径（M2-5 / ADR-0017）。

**分叉 = 复制前缀 + 后续独立追加**。原日志一字不动——ADR-0017 选的就是这条路：
每个会话文件永远是一条干净的线性历史，不引入分支索引，
于是恢复、审计、投影的代码一行都不用为分支特判。

两种用法：

* ``new_session=True``（默认）：把前缀复制进一个**新会话目录**，返回的句柄写新日志。
  原会话可以继续跑，新会话独立演进。
* ``new_session=False``：不落盘，返回一个只读 ``ForkView`` 上的句柄——
  适合"先试着跑一轮看看"，不想要就不要。

**分叉点必须落在干净边界上。** 截断到一半的 turn 会留下悬空 ``tool_call_id``
或没有收尾的 turn——带着这样的历史继续对话，多数厂商会直接拒绝整个请求。
所以两种模式都在建任何东西**之前**校验前缀，不干净就报清晰错误并提示改用
turn 边界（``before_user_message``）。

复制源严格只读（走 ``read_events_readonly``，连尾部半行都不修改原文件）；
复制后再校验一次并与原前缀逐条比对，漏事件或顺序错都会当场发现。

**多智能体（M7-9）**：整棵树共用一个日志，复制的前缀天然包含子智能体的事件
（不按 ``agent_id`` 过滤）；复制完按前缀里的血缘重建整棵句柄树，新分支上
``parent_id`` 与原分支逐条一致，父链装配与恢复同款（见 ``agent/recovery.py``）。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.agent.recovery import TreeAssembly, rebuild_tree
from meteor.context.assembler import (
    CompactingAssembler,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.fork import ForkError, ForkPoint, ForkView, root_agent_id
from meteor.context.log import FileSessionLog, read_events_readonly
from meteor.context.recovery import validate_log
from meteor.model.base import ModelProvider
from meteor.session import (
    SNAPSHOT_DIR_NAME,
    TEMP_DIR_NAME,
    SessionBudget,
    SessionInfo,
    new_session,
    session_path,
    session_temp_dir,
)
from meteor.tools.base import ToolRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import AgentSpec, Boundary, Budget, LogEvent, PriceTable, SnapshotEvent

__all__ = ["ForkedAgent", "fork_agent"]


@dataclass(frozen=True)
class ForkedAgent:
    """分叉出的句柄与它的来源信息。

    与 ``RestoredAgent`` 同样的理由：返回的不只是一个句柄，还要让调用方
    知道"我在哪条分支上"（``fork_point`` / ``base_session_id``），
    以及关掉自己打开的日志文件。
    """

    agent: AgentHandle
    #: 分叉出的新会话身份；``new_session=False`` 时为 None（未落盘）。
    session: SessionInfo | None
    base_session_id: str
    fork_point: ForkPoint
    #: 复制进新日志的事件条数（未落盘时是视图里的条数）。
    copied_events: int
    #: 打开日志时产生的告警（尾部半行等）。
    warnings: tuple[str, ...] = ()
    #: 按复制出的前缀重建的整棵句柄树（M7-9：分叉保留整棵树），按 agent_id 索引。
    handles: dict[str, AgentHandle] = field(default_factory=dict)

    @property
    def agent_id(self) -> str:
        return self.agent.id

    @property
    def session_id(self) -> str | None:
        """新会话 id；未落盘时为 None。"""
        return self.session.session_id if self.session is not None else None

    def close(self) -> None:
        """关闭新日志文件（未落盘时无操作；重复调用安全）。"""
        log = self.agent.log
        if isinstance(log, FileSessionLog):
            log.close()

    def __enter__(self) -> AgentHandle:
        return self.agent

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def fork_agent(
    base: SessionInfo,
    fork_point: ForkPoint,
    *,
    model: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    events: EventStream | None = None,
    assembler: ContextAssembler | None = None,
    max_output_chars: int | None = None,
    prices: PriceTable | None = None,
    new_session: bool = True,
    state_dir: Path | None = None,
    session_id: str | None = None,
    session_budget: SessionBudget | None = None,
    budget: Budget | None = None,
    engine: Any | None = None,
    approver: Any | None = None,
    sandbox: Any | None = None,
    hooks: Any | None = None,
    mcp: Any | None = None,
    parent: AgentHandle | None = None,
) -> ForkedAgent:
    """从 ``base`` 会话分叉出一条新路径。

    **分叉保留整棵树（M7-9）**：复制的是整棵树在该分叉点之前的前缀（不按 ``agent_id``
    过滤子智能体的事件），复制完再按前缀里的血缘重建整棵句柄树——新分支上根写的
    事件 ``parent_id`` 仍为空、子写的仍指向父，血缘与原分支逐条一致。

    Args:
        base: 源会话身份（原日志不会被修改）。
        fork_point: 分叉点（按 ``seq``、按第 N 条用户消息，或按某个智能体的第 N 条用户消息）。
        model: 模型提供者。
        tools: 工具注册表。
        spec: 智能体规格；缺省时沿用源会话的 model / workspace。
        budget: 本次生效的预算（接线层按 显式 > 会话记录 > 本次启动配置 算好传入）；
            分叉非根智能体时脚手架与子句柄都靠它沿用会话的预算上限。缺省用默认预算。
        agent_id: 分叉出的智能体 id（新分支上要继续对话的那个节点；整棵树都会重建）。
        events: 事件流；缺省新建。
        assembler: 上下文投影器；缺省**带压缩的** ``CompactingAssembler``
            （与 ``AgentHandle`` 默认一致；只读分叉视图上它自动跳过记账）。
        max_output_chars: 工具输出总上限；``None`` 按类型自动分档（M4-6）。
        prices: 估算价目表（M5-6）；分叉时显式传入，否则 ``max_cost`` 不生效。
        new_session: 为真时把前缀复制进一个新会话目录（后续写入新日志）；
            为假时只返回一个只读视图上的句柄，不落盘。
        state_dir: 新会话的状态目录；缺省沿用源会话所在的状态目录。
        session_id: 显式指定新会话 id；缺省自动生成。
        engine: 目标句柄的判定器（M7-9）；它的后代从它逐级 ``derive_child``。
        approver: 审批器，整棵重建的树沿用。
        sandbox: 沙箱状态，整棵重建的树沿用。
        hooks: 钩子注册表，整棵重建的树沿用；缺省用句柄自带的空注册表。
        mcp: MCP 运行时（共享、不拥有），整棵重建的树沿用。
        parent: 把新分支的目标句柄接到一个现存的父句柄之下；日志里记录的父智能体
            必须与它一致（用法与 ``restore_agent`` 相同）。

    Returns:
        ``ForkedAgent``：``.agent`` 是可继续对话的句柄，``.session`` 是新会话身份
            （未落盘时为 None），``.handles`` 是重建出的整棵树。用 ``with`` 或 ``.close()``
            关闭新日志。

    Raises:
        ForkError: 分叉点越界，或前缀不干净（截断在 turn 中间）。
        RecoveryError: ``parent`` 与前缀里的血缘不一致，或子判定器无法从父引擎派生。
        meteor.session.SessionError: 新会话 id 已被占用，或会话目录落在工作区之内。
        meteor.context.log.SessionLogError: 源日志格式版本不匹配或中间行损坏。
    """
    # 源日志**只读**：FileSessionLog 打开时会修复尾部半行（截断文件），
    # 而分叉从没被授权修别人的日志——"原日志一字不动"是硬要求。
    source_events, source_warnings = read_events_readonly(base.events_path)
    prefix = fork_point.resolve(source_events)

    # 先校验再建任何东西：半成品会话目录会被 list_sessions 当成有效会话。
    _reject_unclean_prefix(prefix, base=base, fork_point=fork_point)
    warnings = tuple(source_warnings)

    resolved_spec = spec if spec is not None else _spec_from_base(base, agent_id, budget=budget)
    stream = events if events is not None else EventStream()
    ctx = (
        assembler
        if assembler is not None
        else CompactingAssembler(inner=DefaultContextAssembler())
    )
    assembly = TreeAssembly(
        engine=engine, approver=approver, sandbox=sandbox, hooks=hooks, mcp=mcp
    )
    root_id = root_agent_id(prefix) or agent_id
    root_spec = (
        resolved_spec
        if agent_id == root_id
        else _spec_from_base(base, root_id, budget=budget)
    )

    def build(log: Any, copied: tuple[LogEvent, ...], *, full_output_dir: Path | None,
              snapshot_store: SnapshotStore | None) -> dict[str, AgentHandle]:
        return rebuild_tree(
            copied,
            agent_id=agent_id,
            log=log,
            stream=stream,
            tools=tools,
            model=model,
            # 没给 spec 时交给 rebuild_tree 按血缘重建（目标是子智能体时不能套根规格）。
            spec=spec,
            root_spec=root_spec,
            workspace=Path(root_spec.boundary.workspace),
            assembler=ctx,
            max_output_chars=max_output_chars,
            full_output_dir=full_output_dir,
            prices=prices,
            snapshot_store=snapshot_store,
            assembly=assembly,
            parent=parent,
        )

    if not new_session:
        view = ForkView(prefix)
        handles = build(view, prefix, full_output_dir=None, snapshot_store=None)
        return ForkedAgent(
            agent=handles[agent_id],
            session=None,
            base_session_id=base.session_id,
            fork_point=fork_point,
            copied_events=len(prefix),
            warnings=warnings,
            handles=handles,
        )

    preexisting = _preexisting_sibling_dirs(
        base, state_dir=state_dir, session_id=session_id
    )
    info = _create_fork_session(
        base,
        resolved_spec,
        state_dir=state_dir,
        session_id=session_id,
        budget=session_budget,
    )
    log: FileSessionLog | None = None
    try:
        log = FileSessionLog(info.events_path)
        _copy_prefix(log, prefix, base=base, fork_point=fork_point)
        # 复制完按新日志里的血缘重建整棵树（M7-9）：失败同样回滚，不留半成品会话目录。
        store = SnapshotStore(info.snapshot_dir)
        handles = build(
            log,
            log.all_events(),
            full_output_dir=session_temp_dir(info),
            snapshot_store=store,
        )
        # 分叉点之前的可撤销写入，它们的前像在**源会话**的快照目录里：一并复制过来，
        # 否则分叉会话的日志说"可撤销"、撤销时却报快照缺失（M7 审查发现）。
        snapshot_refs = [
            event.ref for event in log.all_events() if isinstance(event, SnapshotEvent)
        ]
        if snapshot_refs:
            store.import_refs(SnapshotStore(base.snapshot_dir), snapshot_refs)
    except BaseException:
        # 建日志、复制前缀或重建句柄树失败都不能留下半成品会话目录（含 M5-8 的 tmp/ 与 snapshots/）：
        # 那会被 list_sessions 当成有效会话，或留下无主的临时/快照目录。
        # 分叉**之前就已存在**的孤儿目录不动——与 new_session 的失败回滚同一口径。
        if log is not None:
            log.close()
        for directory in (info.temp_dir, info.snapshot_dir):
            if directory not in preexisting:
                shutil.rmtree(directory, ignore_errors=True)
        shutil.rmtree(info.path, ignore_errors=True)
        for container in (info.temp_dir.parent, info.snapshot_dir.parent):
            try:
                container.rmdir()
            except OSError:
                pass
        raise

    return ForkedAgent(
        agent=handles[agent_id],
        session=info,
        base_session_id=base.session_id,
        fork_point=fork_point,
        copied_events=len(prefix),
        warnings=warnings,
        handles=handles,
    )


def _reject_unclean_prefix(
    prefix: tuple[LogEvent, ...], *, base: SessionInfo, fork_point: ForkPoint
) -> None:
    """前缀必须能继续对话：悬空 ``tool_call_id`` 与半轮都要拒绝。"""
    problems = validate_log(prefix)
    if not problems:
        return
    raise ForkError(
        f"分叉点不干净：{fork_point.describe()}（源会话 {base.session_id!r}）"
        + f"截断出的前缀有 {len(problems)} 个问题，会留下悬空 tool_call_id 或半轮：\n"
        + "\n".join(f"  - {item}" for item in problems)
        + "\n请改用 turn 边界，例如 ForkPoint.before_user_message(N)。"
    )


def _preexisting_sibling_dirs(
    base: SessionInfo, *, state_dir: Path | None, session_id: str | None
) -> frozenset[Path]:
    """分叉目标会话的 ``tmp/<id>`` 与 ``snapshots/<id>`` 里，事先就存在的那几个。"""
    if session_id is None:
        return frozenset()  # 随机 ID 不可能事先存在
    resolved_state = state_dir if state_dir is not None else base.state_dir
    state_root = session_path(session_id, state_dir=resolved_state).parent.parent
    return frozenset(
        directory
        for directory in (
            state_root / TEMP_DIR_NAME / session_id,
            state_root / SNAPSHOT_DIR_NAME / session_id,
        )
        if directory.exists()
    )


def _create_fork_session(
    base: SessionInfo,
    spec: AgentSpec,
    *,
    state_dir: Path | None,
    session_id: str | None,
    budget: SessionBudget | None = None,
) -> SessionInfo:
    """为分叉建一个新会话目录（默认与源会话同属一个状态目录）。"""
    resolved_state = state_dir if state_dir is not None else base.state_dir
    return new_session(
        model=spec.model,
        workspace=spec.boundary.workspace,
        state_dir=resolved_state,
        session_id=session_id,
        budget=budget,
    )


def _copy_prefix(
    log: FileSessionLog,
    prefix: tuple[LogEvent, ...],
    *,
    base: SessionInfo,
    fork_point: ForkPoint,
) -> None:
    """把前缀逐条写进新日志，并确认没有漏事件、没有错顺序。

    写入走 ``append()``，由新日志重新分配序号。前缀已校验为从 1 严格连续，
    因此重分配后的序号必然与原来相同——``to_dict()`` 逐条相等既是内容比对，
    也是序号比对。
    """
    for event in prefix:
        log.append(event)

    copied = log.all_events()
    if len(copied) != len(prefix):
        raise ForkError(
            f"分叉自检失败：源前缀 {len(prefix)} 条，新日志 {len(copied)} 条"
            + f"（{fork_point.describe()}，源会话 {base.session_id!r}）"
        )
    for original, written in zip(prefix, copied):
        if original.to_dict() != written.to_dict():
            raise ForkError(
                f"分叉自检失败：seq={original.seq} 的事件复制后不一致"
                + f"（{fork_point.describe()}，源会话 {base.session_id!r}）"
            )

    problems = validate_log(copied)
    if problems:
        raise ForkError(
            f"分叉自检失败：复制前缀（{fork_point.describe()}，源会话 {base.session_id!r}）"
            + f"后校验发现 {len(problems)} 个问题：\n"
            + "\n".join(f"  - {item}" for item in problems)
        )


def _spec_from_base(base: SessionInfo, agent_id: str, *, budget: Budget | None = None) -> AgentSpec:
    """沿用源会话记录的 model / workspace 重建规格；``budget`` 是本次生效的预算。"""
    return AgentSpec(
        name=agent_id,
        model=base.model,
        boundary=Boundary(workspace=base.workspace),
        budget=budget if budget is not None else Budget(),
    )
