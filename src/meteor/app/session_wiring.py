"""会话接线：把"新建 / 恢复 / 分叉"收敛成一个前端可调用的入口（ADR-0011）。

**前端只调这里的公开函数，不读日志内部**——这是 M2-6 的核心纪律。
TUI 的 ``/sessions``、``/fork`` 与 CLI 的 ``--resume`` / ``--fork-at`` 都走这里，
于是"前端为了会话功能去碰 ``FileSessionLog`` 私有结构"这种耦合从结构上就不会发生。

为什么单独一个模块而不是塞进 ``cli.py``：TUI 也要用（``/fork <N>``），
而 ``cli.py`` 是入口、TUI 是前端，两者平级；把共享逻辑放在第三个模块里，
谁都不必导入谁。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import json
import os

from meteor.agent.cleanup import clear_spill_dir
from meteor.agent.fork import ForkedAgent, fork_agent
from meteor.agent.handle import AgentHandle
from meteor.agent.private_dirs import cleanup_private_dirs
from meteor.agent.worktrees import cleanup_worktrees, recover_orphan_worktrees
from meteor.app.inheritance import tree_cleanup
from meteor.app.permissions import wire_child_permissions
from meteor.agent.recovery import RestoredAgent, restore_agent
from meteor.agent.undo import (
    UndoOutcome,
    apply_undo,
    plan_undo,
    undo_notice,
)
from meteor.context.fork import ForkPoint
from meteor.context.log import FileSessionLog, read_events_readonly
from meteor.context.recovery import read_lineage, validate_log
from meteor.model.base import ModelProvider
from meteor.session import (
    SessionBudget,
    save_session_budget,
    SessionInfo,
    SessionNotFoundError,
    list_sessions,
    load_session,
    new_session,
)
from meteor.tools.base import ToolRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    HarnessMessageEvent,
    Message,
    PriceTable,
    UndoEvent,
)

__all__ = [
    "wire_recovered_children",
    "SessionStartup",
    "SessionWiringError",
    "start_new_session",
    "resume_session",
    "resume_latest_session",
    "fork_session",
    "describe_sessions",
    "undo_session",
]


class SessionWiringError(Exception):
    """会话接线失败（会话不存在、没有可恢复的会话、配置读不回来等）。"""


@dataclass(frozen=True)
class SessionStartup:
    """一次启动的会话结果：句柄 + 身份 + 诊断信息。

    统一三种来源（新建 / 恢复 / 分叉），让 CLI 与 TUI 用同一套代码处理，
    而不是各写一遍"如果是恢复就…如果是分叉就…"的分支。
    """

    agent: AgentHandle
    info: SessionInfo
    #: "new" | "restored" | "forked"
    kind: str
    #: 恢复/分叉时的事件条数；新建为 0。
    restored_events: int = 0
    fork_point: str | None = None
    base_session_id: str | None = None
    warnings: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    #: 打开的日志；调用方负责关闭（新建与分叉落盘时非空）。
    log_owner: object | None = None
    #: 生效预算的来源说明（沿用会话记录 / 本次指定并更新 / 新会话已记录）；没有钉住上限时为空。
    budget_note: str = ""
    _closed: bool = field(default=False, init=False, repr=False, compare=False)

    def close(self) -> None:
        """执行清理并关闭自己打开的日志（重复调用安全）。

        清理顺序（M5-7 + M7-7）：执行句柄登记簿的清理回调 → 删除本会话创建的
        私有写目录（``.meteor/agents/<id>/``，按会话保留、关闭时清理）→ 清空
        spill 目录里的文件（不删目录本身，也不碰子目录）→ 关闭日志文件。
        """
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        try:
            tree_cleanup(self.agent, "session_close")
        finally:
            try:
                cleanup_private_dirs(self.agent, reason="session_close")
            finally:
                try:
                    cleanup_worktrees(self.agent, reason="session_close")
                finally:
                    try:
                        clear_spill_dir(self.agent.full_output_dir)
                    finally:
                        owner = self.log_owner
                        close = getattr(owner, "close", None)
                        if callable(close):
                            close()


def _bind_provider(provider: ModelProvider, agent: AgentHandle) -> None:
    """若 provider 是可重绑定的模型栈（M5-3/M5-4），把事件回调绑到新句柄上。"""
    bind = getattr(provider, "bind_agent", None)
    if callable(bind):
        bind(agent)


def _pins_from_spec(budget: Budget) -> SessionBudget:
    """传入完整 ``spec`` 时，其中与默认值不同的维度视同显式指定。

    ``max_steps`` 永远有值，分不清"用户要的 30"与"默认的 30"；等于默认值时不钉住——
    恢复时它跟随当次配置，结果相同，除非用户之后改了全局配置（那正是期望的行为）。
    """
    defaults = Budget()
    return SessionBudget(
        max_steps=budget.max_steps if budget.max_steps != defaults.max_steps else None,
        max_tokens=budget.max_tokens,
        max_cost=budget.max_cost,
    )


def _merge_budget(
    recorded: SessionBudget,
    spec: AgentSpec | None,
    *,
    max_steps: int | None,
    max_tokens: int | None,
    max_cost: float | None,
    fallback: Budget | None = None,
    pins: SessionBudget | None = None,
) -> tuple[Budget, SessionBudget]:
    """算出本次生效的预算，以及应当随会话保存的预算记录。

    优先级与 model / workspace 是同一条规则：**显式指定 > 会话里记录的 > 本次启动的
    其余配置**（``fallback``：环境变量 / ``config.toml`` / 默认值）。

    * 显式指定：``pins``（CLI 新建会话时只有命令行给过的维度）、传入的 ``spec`` 里
      非默认的维度，或 ``max_*`` 参数；
    * 会话里记录的：``recorded``。``max_tokens`` / ``max_cost`` 是会话累计上限，
      不沿用的话重启一次就清零——重启就能绕过上限。

    ``spec`` 给出时它本身就是本次生效的规格。
    """
    if pins is not None:
        explicit = pins
    elif spec is not None:
        explicit = _pins_from_spec(spec.budget)
    else:
        explicit = SessionBudget(
            max_steps=max_steps, max_tokens=max_tokens, max_cost=max_cost
        )
    merged = SessionBudget(
        max_steps=explicit.max_steps if explicit.max_steps is not None else recorded.max_steps,
        max_tokens=(
            explicit.max_tokens if explicit.max_tokens is not None else recorded.max_tokens
        ),
        max_cost=explicit.max_cost if explicit.max_cost is not None else recorded.max_cost,
    )
    if spec is not None:
        return spec.budget, merged
    defaults = fallback if fallback is not None else Budget()
    return (
        Budget(
            max_steps=(
                merged.max_steps if merged.max_steps is not None else defaults.max_steps
            ),
            max_tokens=(
                merged.max_tokens if merged.max_tokens is not None else defaults.max_tokens
            ),
            max_cost=merged.max_cost if merged.max_cost is not None else defaults.max_cost,
        ),
        merged,
    )


def _budget_note(
    kind: str, before: SessionBudget, after: SessionBudget
) -> str:
    """把生效预算的来源说成一句人话；没有钉住任何上限时为空。"""
    if after.is_empty:
        return ""
    if kind == "new":
        head = "预算上限已记录到会话"
    elif kind == "forked":
        head = (
            "预算上限已记录到分叉会话" if after != before else "预算上限沿用源会话的记录"
        )
    elif after != before:
        head = "预算上限已更新会话记录"
    else:
        head = "预算上限沿用会话记录"
    return f"{head}：{'、'.join(_budget_parts(after))}"


def _budget_parts(budget: SessionBudget) -> list[str]:
    """把钉住的维度渲染成 ``name=value``（没有钉住的维度不出现）。"""
    parts: list[str] = []
    for name in ("max_steps", "max_tokens", "max_cost"):
        value = getattr(budget, name)
        if value is None:
            continue
        shown = f"{value:g}" if isinstance(value, float) else str(value)
        parts.append(f"{name}={shown}")
    return parts


def _resolve_spec(
    info: SessionInfo,
    spec: AgentSpec | None,
    agent_id: str,
    *,
    model_override: str | None = None,
    workspace_override: Path | None = None,
    budget: Budget | None = None,
) -> AgentSpec:
    """合并会话元信息与显式覆盖：命令行参数 > ``session.json`` > 本次启动的其余配置。

    ``spec`` 给出时直接采用；``budget`` 是 ``_merge_budget`` 算出的本次生效预算。
    """
    if spec is not None:
        return spec
    return AgentSpec(
        name=agent_id,
        model=model_override if model_override is not None else info.model,
        boundary=Boundary(
            workspace=workspace_override if workspace_override is not None else info.workspace
        ),
        budget=budget if budget is not None else Budget(),
    )


def start_new_session(
    *,
    model: str,
    workspace: Path,
    provider: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    state_dir: Path | None = None,
    session_id: str | None = None,
    max_output_chars: int | None = None,
    max_steps: int | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
    pricing: PriceTable | None = None,
    budget_pins: SessionBudget | None = None,
) -> SessionStartup:
    """新建会话并返回可对话的句柄（后续事件落盘）。

    日志用 ``FileSessionLog`` 打开——**从第一轮就落盘**，
    这样"建会话 → 中断 → 恢复"才成立（M2 的验收场景）。

    显式指定的预算上限（``max_*`` 参数，或 ``budget_pins``）会记进 ``session.json``，
    之后恢复会话时沿用。``budget_pins`` 用于"生效预算"与"需要跟着会话走的上限"
    不是同一份的场合：CLI 新建会话时 ``spec`` 里是解析过的全部配置，但只有命令行
    显式给过的维度才应该被记录（``config.toml`` 里的值仍作为每次启动的默认值）。
    """
    budget, pins = _merge_budget(
        SessionBudget(),
        spec,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
        pins=budget_pins,
    )
    info = new_session(
        model=model,
        workspace=workspace,
        state_dir=state_dir,
        session_id=session_id,
        budget=pins,
    )
    resolved = _resolve_spec(info, spec, agent_id, budget=budget)
    recover_orphan_worktrees(resolved.boundary.workspace)
    log = FileSessionLog(info.events_path)
    handle = AgentHandle(
        id=agent_id,
        spec=resolved,
        model=provider,
        tools=tools,
        log=log,
        max_output_chars=max_output_chars,
        full_output_dir=info.temp_dir,
        prices=pricing,
        snapshot_store=SnapshotStore(info.snapshot_dir),
    )
    _bind_provider(provider, handle)
    return SessionStartup(
        agent=handle,
        info=info,
        kind="new",
        log_owner=log,
        budget_note=_budget_note("new", SessionBudget(), pins),
    )


def resume_session(
    session_id: str,
    *,
    provider: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    state_dir: Path | None = None,
    model_override: str | None = None,
    workspace_override: Path | None = None,
    max_steps: int | None = None,
    max_output_chars: int | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
    pricing: PriceTable | None = None,
    strict: bool = True,
    allow_truncated_tail: bool = True,
    fallback_budget: Budget | None = None,
    engine: object | None = None,
    approver: object | None = None,
    sandbox: object | None = None,
    hooks: object | None = None,
    mcp: object | None = None,
    parent: AgentHandle | None = None,
) -> SessionStartup:
    """按 ID 恢复会话（``--session <id>``）。

    预算上限的优先级：本次显式指定（``max_*`` / ``spec``）> 会话里记录的 >
    ``fallback_budget``（本次启动的其余配置）。显式指定的新上限会写回会话。

    ``engine`` / ``approver`` / ``sandbox`` / ``hooks`` / ``mcp`` / ``parent`` 是多智能体
    恢复的父链装配（M7-9），原样交给 ``restore_agent``：整棵句柄树按日志血缘重建，
    判定器沿树逐级收窄，其余装配整树沿用。
    """
    try:
        info = load_session(session_id, state_dir=state_dir)
    except SessionNotFoundError as exc:
        raise SessionWiringError(str(exc)) from exc
    budget, pins = _merge_budget(
        info.budget,
        spec,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
        fallback=fallback_budget,
    )
    return _restore(
        info,
        provider=provider,
        tools=tools,
        spec=_resolve_spec(
            info,
            spec,
            agent_id,
            model_override=model_override,
            workspace_override=workspace_override,
            budget=budget,
        ),
        explicit_spec=spec is not None,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        pricing=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
        pins=pins,
        budget=budget,
        budget_note=_budget_note("restored", info.budget, pins),
        engine=engine,
        approver=approver,
        sandbox=sandbox,
        hooks=hooks,
        mcp=mcp,
        parent=parent,
    )


def resume_latest_session(
    *,
    provider: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    state_dir: Path | None = None,
    workspace: Path | None = None,
    model_override: str | None = None,
    workspace_override: Path | None = None,
    max_steps: int | None = None,
    max_output_chars: int | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
    pricing: PriceTable | None = None,
    strict: bool = True,
    allow_truncated_tail: bool = True,
    fallback_budget: Budget | None = None,
    engine: object | None = None,
    approver: object | None = None,
    sandbox: object | None = None,
    hooks: object | None = None,
    mcp: object | None = None,
    parent: AgentHandle | None = None,
) -> SessionStartup:
    """恢复最近一个会话（``--resume``）；没有会话时报清晰错误。

    预算上限的规则与 ``resume_session`` 相同；父链装配参数（M7-9）也原样转发。
    """
    sessions = list_sessions(state_dir=state_dir, workspace=workspace)
    if not sessions:
        raise SessionWiringError(
            "没有可恢复的会话"
            + (f"（工作区 {workspace}）" if workspace is not None else "")
            + "。先用不带 --resume 的方式跑一次，或用 --session <id> 指定。"
        )
    info = sessions[0]
    budget, pins = _merge_budget(
        info.budget,
        spec,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
        fallback=fallback_budget,
    )
    return _restore(
        info,
        provider=provider,
        tools=tools,
        spec=_resolve_spec(
            info,
            spec,
            agent_id,
            model_override=model_override,
            workspace_override=workspace_override,
            budget=budget,
        ),
        explicit_spec=spec is not None,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        pricing=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
        pins=pins,
        budget=budget,
        budget_note=_budget_note("restored", info.budget, pins),
        engine=engine,
        approver=approver,
        sandbox=sandbox,
        hooks=hooks,
        mcp=mcp,
        parent=parent,
    )


def _restore(
    info: SessionInfo,
    *,
    provider: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec,
    agent_id: str,
    max_output_chars: int | None,
    strict: bool,
    allow_truncated_tail: bool,
    pricing: PriceTable | None = None,
    pins: SessionBudget | None = None,
    budget_note: str = "",
    explicit_spec: bool = True,
    budget: Budget | None = None,
    engine: object | None = None,
    approver: object | None = None,
    sandbox: object | None = None,
    hooks: object | None = None,
    mcp: object | None = None,
    parent: AgentHandle | None = None,
) -> SessionStartup:
    recover_orphan_worktrees(spec.boundary.workspace)
    restored: RestoredAgent = restore_agent(
        info,
        model=provider,
        tools=tools,
        # 恢复根智能体时用会话记录 + 本次配置合并出的规格；恢复子智能体且调用方
        # 没有显式给规格时交给 restore_agent 按日志血缘重建（子规格的深度额度 /
        # 写隔离档位来自 agent_spawned / worktree 事件，不是会话元信息）。
        spec=spec if (explicit_spec or agent_id == "root") else None,
        budget=budget,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        prices=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
        engine=engine,
        approver=approver,
        sandbox=sandbox,
        hooks=hooks,
        mcp=mcp,
        parent=parent,
    )
    _bind_provider(provider, restored.agent)
    current = info
    if pins is not None and pins != info.budget:
        # 本次显式指定了新的上限：写回会话，下次恢复不带参数也沿用。
        current = save_session_budget(info, pins)
    return SessionStartup(
        agent=restored.agent,
        info=current,
        kind="restored",
        restored_events=len(restored.agent.log.all_events()),
        warnings=restored.warnings,
        problems=restored.problems,
        log_owner=restored,
        budget_note=budget_note,
    )


def wire_recovered_children(agent: AgentHandle) -> int:
    """给恢复 / 分叉接回来的子节点补上判定器、审批器与沙箱状态，返回补了几个。

    ``rebuild_tree`` 只在调用方显式传入 ``engine=`` 时沿父链派生；CLI / TUI 的恢复路径
    只给**根**装判定器，子节点的 ``engine`` 就是 ``None``——而管道看到 ``engine is None``
    会**跳过判定**（fail-open）。没有人去跑这些句柄时没事，但一个被接回树上的子节点
    不该带着"免判定"的状态存在：根装好之后沿树补一遍，缺什么补什么（只补 ``None``，
    不覆盖已有的）。
    """
    wired = 0

    def _walk(node: Any) -> None:
        nonlocal wired
        parent_engine = getattr(node, "engine", None)
        for child in tuple(getattr(node, "children", ()) or ()):
            if parent_engine is not None and getattr(child, "engine", None) is None:
                wire_child_permissions(child, parent_engine=parent_engine)
                wired += 1
            if getattr(child, "approver", None) is None:
                child.approver = getattr(node, "approver", None)
            if getattr(child, "sandbox", None) is None:
                child.sandbox = getattr(node, "sandbox", None)
            _walk(child)

    _walk(agent)
    return wired


def fork_session(
    base: SessionInfo,
    point: ForkPoint,
    *,
    provider: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    state_dir: Path | None = None,
    session_id: str | None = None,
    model_override: str | None = None,
    workspace_override: Path | None = None,
    max_steps: int | None = None,
    max_output_chars: int | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
    pricing: PriceTable | None = None,
    fallback_budget: Budget | None = None,
    engine: object | None = None,
    approver: object | None = None,
    sandbox: object | None = None,
    hooks: object | None = None,
    mcp: object | None = None,
    parent: AgentHandle | None = None,
) -> SessionStartup:
    """从 ``base`` 分叉出一条新会话（``--fork-at <N>``）。

    预算上限的优先级：本次显式指定 > ``base`` 会话里记录的 > ``fallback_budget``。
    新会话继承 ``base`` 的预算记录（分叉复制了前缀，累计用量也包含前缀的那部分）。
    父链装配参数（M7-9）原样交给 ``fork_agent``：新分支按前缀血缘重建整棵句柄树。
    """
    budget, pins = _merge_budget(
        base.budget,
        spec,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
        fallback=fallback_budget,
    )
    resolved = _resolve_spec(
        base,
        spec,
        agent_id,
        model_override=model_override,
        workspace_override=workspace_override,
        budget=budget,
    )
    recover_orphan_worktrees(resolved.boundary.workspace)
    forked: ForkedAgent = fork_agent(
        base,
        point,
        model=provider,
        tools=tools,
        spec=resolved if (spec is not None or agent_id == "root") else None,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        prices=pricing,
        state_dir=state_dir,
        session_id=session_id,
        session_budget=pins,
        budget=budget,
        engine=engine,
        approver=approver,
        sandbox=sandbox,
        hooks=hooks,
        mcp=mcp,
        parent=parent,
    )
    assert forked.session is not None  # new_session=True 时必然有
    _bind_provider(provider, forked.agent)
    return SessionStartup(
        agent=forked.agent,
        info=forked.session,
        kind="forked",
        restored_events=forked.copied_events,
        fork_point=point.describe(),
        base_session_id=forked.base_session_id,
        warnings=forked.warnings,
        log_owner=forked,
        budget_note=_budget_note("forked", base.budget, pins),
    )


def describe_sessions(*, state_dir: Path | None = None, workspace: Path | None = None) -> str:
    """把会话列表渲染成**可解析**的文本（``--list-sessions``）。

    每行一个会话，制表符分隔：``<created>\t<session_id>\t<model>\t<events>\t<budget>``。
    按创建时间倒序（最近的在前）。输出可被 ``cut`` / ``awk`` 直接处理。
    ``budget`` 是会话里记录的预算上限（恢复 / 分叉时不带参数也会沿用的那些），
    形如 ``max_tokens=500,max_cost=2.5``；没有记录时为 ``-``。
    """
    sessions = list_sessions(state_dir=state_dir, workspace=workspace)
    if not sessions:
        return "（没有会话）\n"
    lines = ["# created\tsession_id\tmodel\tevents\tbudget"]
    for info in sessions:
        budget = ",".join(_budget_parts(info.budget)) or "-"
        lines.append(
            f"{info.created}\t{info.session_id}\t{info.model}\t{_count_events(info)}"
            + f"\t{budget}"
        )
    return "\n".join(lines) + "\n"


def undo_session(
    info: SessionInfo,
    *,
    until_seq: int | None = None,
    last_n: int | None = None,
    reason: str | None = None,
    agent_id: str = "root",
) -> UndoOutcome:
    """离线撤销指定会话的写副作用（CLI ``--undo-last`` / ``--undo-to``，M5-10）。

    源日志**只走 ``read_events_readonly``**：不打开 ``FileSessionLog``（它会修尾部
    半行、改文件）。日志不干净（有尾部半行或校验问题）时拒绝执行并保持文件原样；
    撤销完成后只追加 ``UndoEvent``（确有文件被还原时，再追加一条 ``HarnessMessageEvent``
    告诉模型磁盘内容变了），原前缀逐字节不变。

    Raises:
        SessionWiringError: 日志缺失、尾部不完整/校验失败，或撤销参数非法。
    """
    try:
        events, warnings = read_events_readonly(info.events_path)
    except (FileNotFoundError, ValueError) as exc:
        raise SessionWiringError(f"无法读取会话日志：{exc}") from exc
    if warnings:
        raise SessionWiringError(
            f"会话 {info.session_id!r} 的日志尾部不完整（{warnings[0]}）；"
            + "为避免修改源日志，未执行撤销。请先恢复/修复日志后再试。"
        )
    problems = validate_log(events)
    if problems:
        raise SessionWiringError(
            f"会话 {info.session_id!r} 的日志校验发现 {len(problems)} 个问题，未执行撤销：\n"
            + "\n".join(f"  - {item}" for item in problems)
        )
    max_seq = events[-1].seq if events else 0
    if until_seq is not None and until_seq > max_seq:
        raise SessionWiringError(
            f"until_seq={until_seq} 超过会话日志最大 seq={max_seq}"
        )
    scoped = tuple(event for event in events if event.agent_id == agent_id)
    #: 非根智能体追加的事件必须带父指针（否则违反"非根智能体必须带 parent_id"不变量）。
    scope_parent = read_lineage(events).parent_of(agent_id)
    if events and not scoped:
        raise SessionWiringError(
            f"会话 {info.session_id!r} 的日志里没有智能体 {agent_id!r} 的事件，无法撤销。"
        )
    try:
        plan = plan_undo(scoped, until_seq=until_seq, last_n=last_n)
    except ValueError as exc:
        raise SessionWiringError(str(exc)) from exc
    store = SnapshotStore(info.snapshot_dir)
    outcome = apply_undo(store, plan, ran_by="cli")
    why = reason if reason is not None else outcome.reason
    next_seq = (events[-1].seq if events else 0) + 1
    event = UndoEvent(
        agent_id=agent_id,
        parent_id=scope_parent,
        seq=next_seq,
        restored=outcome.restored_seqs,
        skipped=outcome.skipped_seqs,
        paths=outcome.paths,
        reason=why,
        skip_reasons=outcome.skip_reasons,
    )
    notice = undo_notice(outcome)
    if notice is None:
        _append_event_lines(info.events_path, (event,))
    else:
        harness = HarnessMessageEvent(
            agent_id=agent_id,
            parent_id=scope_parent,
            seq=next_seq + 1,
            message=Message.harness(notice),
        )
        _append_event_lines(info.events_path, (event, harness))
    return UndoOutcome(
        plan=outcome.plan,
        restored=outcome.restored,
        skipped=outcome.skipped,
        failed=outcome.failed,
        conflicted=outcome.conflicted,
        paths=outcome.paths,
        ran_by=outcome.ran_by,
        reason=why,
        event=event,
    )


def _append_event_lines(path: Path, events: tuple[UndoEvent | HarnessMessageEvent, ...]) -> None:
    """向已有日志**只追加**若干行事件（一次写入，不改动已有前缀字节）。"""
    raw = path.read_bytes()
    prefix = b"\n" if raw and not raw.endswith(b"\n") else b""
    lines = "".join(
        json.dumps(event.to_dict(), ensure_ascii=False) + "\n" for event in events
    )
    with path.open("ab") as fh:
        fh.write(prefix + lines.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def _count_events(info: SessionInfo) -> int:
    """只读数一下会话有多少条事件（不打开可写日志）。"""
    try:
        events, _ = read_events_readonly(info.events_path)
    except (FileNotFoundError, ValueError):
        return 0
    return len(events)
