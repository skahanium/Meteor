"""恢复：从落盘日志重建一个可继续对话的智能体句柄（M2-4；M7-9 多智能体）。

**恢复 = 重新读日志 + 一次不变量校验 + 换回句柄**，没有别的动作。
不"修好"日志、不重建消息数组、不猜测缺失的部分——日志是唯一事实来源
（ADR-0008），恢复只是把它读回来再投影。

为什么放在 ``agent/`` 而不是 ``context/``：``restore_agent`` 要构造
``AgentHandle``，而 ``context/`` 按分层纪律不得导入 ``agent/``（架构守卫会拦）。
校验函数 ``validate_log`` 留在 ``context/recovery.py``，那里它只依赖日志层。

**恢复后投影等价**是 M2 的最高验收标准：多轮多工具会话落盘后由新进程读回，
投影出的 ``ModelRequest`` 与原进程逐字段相同。这条成立，"日志是唯一事实来源"
才不是一句口号——本模块的测试用逐字段相等来断言它。

**多智能体（M7-9）**：整棵树共用一个日志，恢复不能只换回一个"裸句柄"。
``restore_agent`` 按日志里的血缘（事件 ``parent_id`` + ``agent_spawned``）重建**整棵
句柄树**（``RestoredAgent.handles`` 按 id 索引）：目标句柄带 ``parent_id`` / ``parent`` /
``depth``，父链上的判定器 / 审批器 / 沙箱 / 钩子 / MCP 运行时沿树装配——判定器从父引擎
逐级 ``derive_child`` 收窄，其余沿用（与派生时的 ``_finish_spawn``、分叉重装同款）。
已经结束的子智能体（日志里有它的 ``agent_finished``）只接血缘指针，不再挂回父的
``children``：它们不是活动子树，根取消时不能把它们当成还在跑的子节点去回收。

返回值 ``RestoredAgent`` 显式持有打开的 ``FileSessionLog``（供 ``with`` 或
``.close()`` 关闭），同时附带恢复时的 ``problems`` 与 ``warnings`` 便于上层展示。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.agent.self_built import strip_self_built
from meteor.agent.tree import attach_child, effective_tree_budget
from meteor.cancel import CancelToken
from meteor.context.assembler import (
    CompactingAssembler,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.fork import root_agent_id
from meteor.context.log import EventLog, FileSessionLog
from meteor.context.recovery import Lineage, read_lineage, validate_log
from meteor.model.base import ModelProvider
from meteor.permission.boundary import BoundaryWidenError
from meteor.session import (
    SessionInfo,
    ensure_session_temp_dir,
    ensure_snapshot_dir,
    migrate_legacy_temp_dir,
    session_temp_dir,
)
from meteor.tools.base import ToolRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import (
    AgentFinishedEvent,
    AgentSpawnedEvent,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    LogEvent,
    PriceTable,
    WorktreeEvent,
)

__all__ = ["RecoveryError", "RestoredAgent", "TreeAssembly", "rebuild_tree", "restore_agent"]


class RecoveryError(Exception):
    """恢复失败：日志文件缺失、指定的智能体不在日志里，或严格模式下校验发现问题。

    携带 ``problems``：校验器报告的全部问题，便于调用方一次性展示，
    而不是只看到第一条。
    """

    def __init__(self, message: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems


@dataclass(frozen=True)
class TreeAssembly:
    """重建句柄树时的父链装配来源（M7-9）。

    * ``engine``：给**目标**句柄（``agent_id``）的判定器；目标的后代从它逐级
      ``derive_child``（边界只收窄）。目标不是根时，根与目标的兄弟节点只是血缘
      脚手架，**不**拿到目标那个收窄过的判定器（那不是它们的边界）——要让整棵树
      都有判定器，请以根为目标、传根的判定器。
    * ``approver`` / ``sandbox`` / ``hooks`` / ``mcp``：整棵树沿用同一份
      （审批器与沙箱共享、钩子注册表无状态、MCP 运行时共享不拥有）。注意恢复比派生宽松：
      派生时子句柄的 MCP 默认是 ``None``（保守默认），恢复出的子句柄沿用父的那一份。

    全部缺省 ``None`` = 不装配（M7-9 之前的行为）；``hooks`` 缺省用句柄自带的空注册表。
    """

    engine: Any | None = None
    approver: Any | None = None
    sandbox: Any | None = None
    hooks: Any | None = None
    mcp: Any | None = None


@dataclass(frozen=True)
class RestoredAgent:
    """恢复出的句柄与它打开的日志文件。

    ``restore_agent`` 打开的是一个**真实的文件句柄**，必须有明确的关闭途径；
    而 ``AgentHandle.log`` 声明为 ``EventLog`` 协议（只有 append / 读两侧），
    刻意不暴露 ``close``——日志的所有权属于创建它的人。

    把关闭动作放在这里而不是往 ``EventLog`` 协议上加 ``close``：
    协议是"只追加可读"的最小接缝，``InMemoryLog`` 根本没有可关的东西。
    恢复方要的是"我开的文件我关"，用 ``with`` 表达最直接。
    """

    agent: AgentHandle
    log: FileSessionLog
    #: 会话身份（来自 ``session.json``）——**不是** ``agent.id``。
    #: 多智能体日志里一个会话含多个智能体，两者不能混用。
    session_id: str
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: 按日志血缘重建的整棵句柄树（M7-9），按 agent_id 索引；``agent`` 是其中的目标节点。
    handles: dict[str, AgentHandle] = field(default_factory=dict)

    @property
    def agent_id(self) -> str:
        """恢复出的智能体 id（``AgentHandle.id`` 的简写）。"""
        return self.agent.id

    def close(self) -> None:
        """刷盘并关闭日志文件（重复调用安全）。"""
        self.log.close()

    def __enter__(self) -> AgentHandle:
        return self.agent

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def restore_agent(
    info: SessionInfo,
    *,
    model: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    events: EventStream | None = None,
    assembler: ContextAssembler | None = None,
    max_output_chars: int | None = None,
    full_output_dir: Path | None = None,
    prices: PriceTable | None = None,
    strict: bool = True,
    allow_truncated_tail: bool = True,
    engine: Any | None = None,
    approver: Any | None = None,
    sandbox: Any | None = None,
    hooks: Any | None = None,
    mcp: Any | None = None,
    budget: Budget | None = None,
    parent: AgentHandle | None = None,
) -> RestoredAgent:
    """读会话日志 → 校验不变量 → 返回可直接继续对话的 ``AgentHandle``。

    恢复出的句柄用 ``FileSessionLog`` 打开**同一个**日志文件，因此新事件的
    ``seq`` 自动接在已有最大序号之后（``FileSessionLog`` 打开时续接）。

    Args:
        info: 会话身份（``meteor.session.load_session`` 的结果）。
        model: 模型提供者（恢复不关心它是哪个实现）。
        tools: 工具注册表。
        spec: 智能体规格；缺省时用 ``session.json`` 记录的 model / workspace 重建，
            保证恢复后的配置与建会话时一致。
        agent_id: 要恢复哪个智能体的对话（多智能体日志里按 id 取节点）。
        events: 事件流；缺省新建一个空流（前端随后订阅它）。
        assembler: 上下文投影器；缺省用**带压缩的** ``CompactingAssembler``
            （与 ``AgentHandle`` 默认一致）——必须与原进程用同一个配置，
            否则恢复后的压缩行为会漂移。要"只投影不压缩"显式传
            ``DefaultContextAssembler()``。
        max_output_chars: 工具输出总上限；``None`` 按类型自动分档（M4-6）。
        full_output_dir: 完整输出落盘目录；缺省用会话私有临时目录
            ``<state_dir>/tmp/<session_id>``（M5-8 按 ADR-0018 迁移；旧会话的
            ``<session>/tmp`` 会在恢复时迁移并写入 ``warnings``）。
        prices: 估算价目表（M5-6）；恢复会话时显式传入，否则 ``max_cost`` 不生效。
        budget: 本次生效的预算（显式 > 会话记录 > 本次启动配置，由接线层算好传入）；
            恢复非根智能体时脚手架与子句柄都靠它沿用会话的预算上限。缺省用默认预算。
        strict: 为真时校验发现问题就拒绝恢复并抛 ``RecoveryError``；
            为假时照常恢复，把问题留给调用方自己看。
        allow_truncated_tail: 为真（默认）时接受"尾部半行被丢弃"——
            半行是崩溃的正常产物，ADR-0017 明确它不算数据损坏；
            为假时只要打开日志产生了 ``warnings`` 就拒绝恢复，
            适合"我要一份完整历史，缺一条都不行"的场景。
        engine: 目标句柄的判定器（M7-9）；它的后代从它逐级 ``derive_child``。
        approver: 审批器，整棵重建的树沿用。
        sandbox: 沙箱状态，整棵重建的树沿用。
        hooks: 钩子注册表，整棵重建的树沿用；缺省用句柄自带的空注册表。
        mcp: MCP 运行时（共享、不拥有），整棵重建的树沿用。
        parent: 把恢复出的目标句柄接到一个**现存的**父句柄之下（父以上的链由调用方
            持有，不重建）；日志里记录的父智能体必须与它一致。给出时目标缺省的装配
            从这个父句柄继承（判定器 ``derive_child``、审批器 / 沙箱 / 钩子 / MCP 沿用）。

    Returns:
        ``RestoredAgent``：``.agent`` 是可继续对话的句柄（``add_user_message()``
            之后直接 ``run_agent()``），``.handles`` 是重建出的整棵树（M7-9），
            ``.close()`` 或 ``with`` 关闭日志文件，
            ``.problems`` / ``.warnings`` 是恢复时看到的诊断信息。

    Raises:
        RecoveryError: 日志文件缺失；或日志里没有 ``agent_id`` 的任何事件
            （多半是 id 写错，静默恢复出一个空会话更难查）；或 ``parent`` 与日志
            血缘不一致；或 ``strict`` 且校验发现问题；或子智能体的判定器无法从父引擎派生。
        meteor.context.log.SessionLogError: 日志格式版本不匹配或中间行损坏
            ——这两类是真损坏，**不**受 ``strict`` 影响，一律拒绝。
    """
    events_path = Path(info.events_path)
    if not events_path.is_file():
        raise RecoveryError(f"会话 {info.session_id!r} 没有事件日志文件：{events_path}")

    # 打开即修复尾部半行并读入内存镜像；格式不匹配与中间行损坏在这里直接抛，
    # 不受 strict 影响——真损坏没有"带病继续"的选项。
    log = FileSessionLog(events_path, create=False)

    try:
        if log.warnings and not allow_truncated_tail:
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志不完整，拒绝恢复"
                + "（传 allow_truncated_tail=True 可接受丢弃尾部半行）：\n"
                + "\n".join(f"  - {item}" for item in log.warnings)
            )
        recorded = log.all_events()
        problems = validate_log(recorded)
        if problems and strict:
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志校验发现 {len(problems)} 个问题，拒绝恢复"
                + "（传 strict=False 可忽略并继续）：\n"
                + "\n".join(f"  - {item}" for item in problems),
                problems=tuple(problems),
            )
        if len(recorded) > 0 and not log.events_for(agent_id):
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志里没有智能体 {agent_id!r} 的任何事件"
                + f"（日志里有：{'、'.join(sorted({e.agent_id for e in recorded}))}）"
            )
    except BaseException:
        # 校验失败时不能把打开的日志句柄泄漏给调用方。
        log.close()
        raise

    try:
        migration_warnings = migrate_legacy_temp_dir(info)
        # 旧会话（M5-8 之前）可能还没有新的 tmp/ 与 snapshots/ 目录：按需创建、0o700。
        ensure_session_temp_dir(info)
        ensure_snapshot_dir(info)
    except BaseException:
        # 迁移/建目录失败也不能泄漏刚打开的日志句柄。
        log.close()
        raise

    stream = events if events is not None else EventStream()
    root_id = root_agent_id(recorded) or agent_id
    try:
        handles = rebuild_tree(
            recorded,
            agent_id=agent_id,
            log=log,
            stream=stream,
            tools=tools,
            model=model,
            spec=spec,
            root_spec=spec if (spec is not None and agent_id == root_id) else _spec_from_session(info, root_id, budget=budget),
            workspace=Path(info.workspace),
            assembler=assembler,
            max_output_chars=max_output_chars,
            full_output_dir=full_output_dir if full_output_dir is not None else session_temp_dir(info),
            prices=prices,
            snapshot_store=SnapshotStore(info.snapshot_dir),
            assembly=TreeAssembly(
                engine=engine, approver=approver, sandbox=sandbox, hooks=hooks, mcp=mcp
            ),
            parent=parent,
        )
    except BaseException:
        log.close()
        raise
    return RestoredAgent(
        agent=handles[agent_id],
        log=log,
        session_id=info.session_id,
        problems=tuple(problems),
        warnings=tuple(log.warnings) + migration_warnings,
        handles=handles,
    )


def rebuild_tree(
    events: Sequence[LogEvent],
    *,
    agent_id: str,
    log: EventLog,
    stream: EventStream,
    tools: ToolRegistry,
    model: ModelProvider,
    spec: AgentSpec | None,
    root_spec: AgentSpec,
    workspace: Path,
    assembler: ContextAssembler | None,
    max_output_chars: int | None,
    full_output_dir: Path | None,
    prices: PriceTable | None,
    snapshot_store: SnapshotStore | None,
    assembly: TreeAssembly,
    parent: AgentHandle | None = None,
) -> dict[str, AgentHandle]:
    """按日志血缘重建整棵句柄树，并沿父链装配（M7-9；恢复与分叉共用）。

    自顶向下（根在前）为日志里出现过的每个智能体建一个 ``AgentHandle``，全部共享同一个
    ``log`` 与 ``events``（整棵树共用一个日志）。目标 ``agent_id`` 用调用方给的
    ``spec`` / ``model`` / ``assembler``；其余节点按 ``agent_spawned`` 记录的名字 / 模型 /
    深度额度与写隔离档位（``worktree`` 事件）重建规格——**不重放**历史边界里日志没记的
    细节（预算、工具白名单、只读档位沿用父的）。

    已结束的子智能体（日志里有它的 ``agent_finished``）只接血缘指针、不挂回 ``children``：
    它们不是活动子树，根取消 / 会话关闭时不能把它们当成还在跑的子节点去回收。

    Raises:
        RecoveryError: ``agent_id`` 不在日志里；``parent`` 与日志血缘不一致；
            子智能体的判定器无法从父引擎派生（边界比父宽——恢复不能放宽权限）。
    """
    lineage = read_lineage(events)
    if agent_id not in lineage.first_seen and lineage.first_seen:
        raise RecoveryError(
            f"日志里没有智能体 {agent_id!r} 的任何事件"
            + f"（日志里有：{'、'.join(lineage.first_seen)}）"
        )
    ids = list(lineage.first_seen)
    root_id = next((item for item in ids if lineage.parent_of(item) is None), agent_id)
    recorded_parent = lineage.parent_of(agent_id)
    if parent is not None:
        if recorded_parent is None:
            raise RecoveryError(
                f"日志里 {agent_id!r} 是根智能体（事件没有 parent_id），"
                + f"不能接到父句柄 {parent.id!r} 之下"
            )
        if recorded_parent != parent.id:
            raise RecoveryError(
                f"日志里 {agent_id!r} 的父智能体是 {recorded_parent!r}，"
                + f"与传入的父句柄 {parent.id!r} 不一致"
            )
        start = agent_id  # 父以上的链由调用方持有，只重建目标及其后代
    else:
        start = root_id

    order = _top_down_order(lineage, ids, start, include_unreachable=parent is None)
    if not order:
        order = [agent_id]  # 空日志（建了会话还没说话）：目标节点就是根
    finished = {
        event.agent_id for event in events if isinstance(event, AgentFinishedEvent)
    }
    handles: dict[str, AgentHandle] = {}
    if parent is not None:
        handles[parent.id] = parent
    #: 自造工具（L2）不随日志重建：恢复 / 分叉出来的会话要重新注册（ADR-0026）。
    #: 整棵树**共用这一张表**（恢复后的 wiring——技能、MCP 工具——要能传播到每个句柄）；
    #: L2 的作用域靠注册时把共用同一张表的树外句柄拆成副本（self_built._detach_foreign）。
    base_tools = strip_self_built(tools)
    derive_model = getattr(model, "with_agent", None)
    for current in order:
        parent_id = lineage.parent_of(current)
        parent_handle = handles.get(parent_id) if parent_id is not None else None
        is_target = current == agent_id
        if is_target and spec is not None:
            current_spec = spec
        elif current == root_id:
            current_spec = root_spec
        else:
            base = parent_handle.spec if parent_handle is not None else root_spec
            current_spec = _child_spec(
                base, lineage.spawned.get(current), current, workspace, events
            )
        handle = AgentHandle(
            id=current,
            spec=current_spec,
            model=model,
            tools=base_tools,
            parent_id=parent_handle.id if parent_handle is not None else parent_id,
            log=log,
            events=stream,
            # 目标用调用方的投影器配置；其余节点各用一份默认的带压缩投影器
            # （与派生出的子句柄一致——不共享同一个实例）。
            assembler=(
                assembler
                if is_target and assembler is not None
                else CompactingAssembler(inner=DefaultContextAssembler())
            ),
            max_output_chars=max_output_chars,
            full_output_dir=full_output_dir,
            prices=prices,
            snapshot_store=snapshot_store,
            cancel=parent_handle.cancel.child() if parent_handle is not None else CancelToken(),
        )
        if not is_target and callable(derive_model):
            # 模型栈通过 duck typing 给每个智能体一份"事件记到自己日志上"的视图。
            handle.model = cast(ModelProvider, derive_model(handle))
        # 恢复累计步数：让 snapshot().step 与兜底 tool_call_id 接续历史，而不是归零。
        handle.step = sum(
            1 for event in log.events_for(current) if isinstance(event, AssistantMessageEvent)
        )
        if parent_handle is not None:
            if current in finished:
                _link_finished(parent_handle, handle)
            else:
                attach_child(parent_handle, handle)
                # 上次会话在委派中途中断：这个子节点被接回树上但不会再有人跑它。
                # 标记下来，根的下一轮正常结束时由 cleanup 收尾（否则它永远挂在
                # /snapshot 里、也永远没有 agent_finished）。
                handle.recovered_incomplete = True  # type: ignore[attr-defined]
        _assemble(handle, parent_handle=parent_handle, is_target=is_target, assembly=assembly)
        handles[current] = handle
    return handles


def _top_down_order(
    lineage: Lineage, ids: Sequence[str], start: str, *, include_unreachable: bool = True
) -> list[str]:
    """从 ``start`` 自顶向下（父先于子）排列。

    ``include_unreachable=False`` 时只排 ``start`` 及其后代——传入现存父句柄时，父以上的
    链由调用方持有，不能在 ``handles`` 里被重建出的脚手架覆盖。
    """
    order: list[str] = []
    visited: set[str] = set()

    def visit(agent_id: str) -> None:
        if agent_id in visited:
            return
        visited.add(agent_id)
        order.append(agent_id)
        for child in ids:
            if child != agent_id and lineage.parent_of(child) == agent_id:
                visit(child)

    if start in ids:
        visit(start)
    if include_unreachable:
        for agent_id in ids:
            if agent_id not in visited:
                order.append(agent_id)
    return order


def _link_finished(parent: AgentHandle, child: AgentHandle) -> None:
    """给已结束的子节点接血缘指针，但不挂回 ``children``（它不是活动子树）。"""
    child.parent = parent
    child.depth = parent.depth + 1
    child.tree_budget = effective_tree_budget(parent)


def _child_spec(
    parent_spec: AgentSpec,
    spawn: AgentSpawnedEvent | None,
    agent_id: str,
    workspace: Path,
    events: Sequence[LogEvent],
) -> AgentSpec:
    """按 ``agent_spawned`` 记录重建子智能体规格（日志没记的沿用父的：预算、工具白名单、提示段）。"""
    name = (spawn.child_name or agent_id) if spawn is not None else agent_id
    model = (spawn.model or parent_spec.model) if spawn is not None else parent_spec.model
    allowed_depth = max(0, parent_spec.max_depth - 1)
    recorded_depth = spawn.max_depth if spawn is not None else allowed_depth
    # 日志里的 max_depth 不可信到可以超过根当前规格的程度：夹在"父的剩余额度 - 1"之内，
    # 否则一条伪造的 max_depth=99 就能让恢复出的子智能体无限往下派。
    max_depth = min(recorded_depth, allowed_depth)
    budget = parent_spec.budget
    if spawn is not None and any(
        value is not None
        for value in (spawn.budget_max_steps, spawn.budget_max_tokens, spawn.budget_max_cost_cents)
    ):
        budget = Budget(
            max_steps=spawn.budget_max_steps or parent_spec.budget.max_steps,
            max_tokens=(
                spawn.budget_max_tokens
                if spawn.budget_max_tokens is not None
                else parent_spec.budget.max_tokens
            ),
            max_cost=(
                spawn.budget_max_cost_cents / 100
                if spawn.budget_max_cost_cents is not None
                else parent_spec.budget.max_cost
            ),
        )
    return AgentSpec(
        name=name,
        model=model,
        boundary=_child_boundary(parent_spec.boundary, agent_id, workspace, events),
        system_sections=parent_spec.system_sections,
        # 派生记录里有白名单就按它（旧日志没记 → 沿用父的，并如实警告）。
        allowed_tools=(
            spawn.allowed_tools if spawn is not None and spawn.allowed_tools is not None
            else parent_spec.allowed_tools
        ),
        budget=budget,
        max_depth=max_depth,
    )


def _child_boundary(
    parent: Boundary, agent_id: str, workspace: Path, events: Sequence[LogEvent]
) -> Boundary:
    """重建子智能体的写边界：工程档（有 ``worktree`` 创建记录）收窄到它的 worktree，
    其余按默认档收窄到自己的私有目录；只读父之下的子智能体保持只读。"""
    worktree = any(
        isinstance(event, WorktreeEvent)
        and event.child_id == agent_id
        and event.action == "created"
        for event in events
    )
    if worktree:
        from meteor.agent.worktrees import worktree_for

        target = worktree_for(workspace, agent_id)
        return Boundary(
            workspace=target,
            mode=parent.mode,
            write_isolation="git-worktree",
            allowed_hosts=parent.allowed_hosts,
            write_root=target,
        )
    if parent.mode == "read-only":
        return Boundary(
            workspace=parent.workspace,
            mode="read-only",
            write_isolation="private-dir",
            allowed_hosts=parent.allowed_hosts,
        )
    from meteor.agent.private_dirs import private_dir_for

    return Boundary(
        workspace=parent.workspace,
        mode=parent.mode,
        write_isolation="private-dir",
        allowed_hosts=parent.allowed_hosts,
        write_root=private_dir_for(workspace, agent_id),
    )


def _assemble(
    handle: AgentHandle,
    *,
    parent_handle: AgentHandle | None,
    is_target: bool,
    assembly: TreeAssembly,
) -> None:
    """沿父链装配判定器 / 审批器 / 沙箱 / 钩子 / MCP（与派生时的 ``_finish_spawn`` 同款）。"""
    if parent_handle is None:
        # 树顶（或血缘不可达的节点）：判定器只给目标句柄，其余装配整棵树沿用。
        handle.engine = assembly.engine if is_target else None
        handle.approver = assembly.approver
        handle.sandbox = assembly.sandbox
        handle.mcp = assembly.mcp
    else:
        if is_target and assembly.engine is not None:
            handle.engine = assembly.engine
        else:
            parent_engine = parent_handle.engine
            derive = getattr(parent_engine, "derive_child", None)
            if callable(derive):
                try:
                    handle.engine = derive(boundary=handle.spec.boundary)
                except (BoundaryWidenError, ValueError) as exc:
                    raise RecoveryError(
                        f"无法为恢复的子智能体 {handle.id!r} 从父判定器派生"
                        + f"（子边界：{handle.spec.boundary}）：{exc}"
                    ) from exc
            else:
                handle.engine = parent_engine
        handle.approver = (
            assembly.approver if assembly.approver is not None else parent_handle.approver
        )
        handle.sandbox = (
            assembly.sandbox if assembly.sandbox is not None else parent_handle.sandbox
        )
        handle.mcp = assembly.mcp if assembly.mcp is not None else parent_handle.mcp
    if assembly.hooks is not None:
        handle.hooks = assembly.hooks
    elif parent_handle is not None:
        handle.hooks = parent_handle.hooks


def _spec_from_session(
    info: SessionInfo, agent_id: str, *, budget: Budget | None = None
) -> AgentSpec:
    """按 ``session.json`` 记录的 model / workspace 重建智能体规格。

    恢复时调用方常常只带了模型与工具，没有原进程的 ``AgentSpec``；
    用会话元信息重建，配置才不会悄悄变样（model 与工作区都是恢复的依据）。
    ``budget`` 是本次生效的预算（接线层按 显式 > 会话记录 > 本次启动配置 算好传入）；
    缺省取 ``AgentSpec`` 的默认值——预算不在会话元信息里。
    """
    return AgentSpec(
        name=agent_id,
        model=info.model,
        boundary=Boundary(workspace=info.workspace),
        budget=budget if budget is not None else Budget(),
    )
