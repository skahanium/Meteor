"""会话接线：把"新建 / 恢复 / 分叉"收敛成一个前端可调用的入口（ADR-0011）。

**前端只调这里的公开函数，不读日志内部**——这是 M2-6 的核心纪律。
REPL 的 ``/sessions``、``/fork`` 与 CLI 的 ``--resume`` / ``--fork-at`` 都走这里，
于是"前端为了会话功能去碰 ``FileSessionLog`` 私有结构"这种耦合从结构上就不会发生。

为什么单独一个模块而不是塞进 ``cli.py``：REPL 也要用（``/fork <N>``），
而 ``cli.py`` 是入口、REPL 是前端，两者平级；把共享逻辑放在第三个模块里，
谁都不必导入谁。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import os

from meteor.agent.cleanup import clear_spill_dir
from meteor.agent.fork import ForkedAgent, fork_agent
from meteor.agent.handle import AgentHandle
from meteor.agent.recovery import RestoredAgent, restore_agent
from meteor.agent.undo import (
    UndoOutcome,
    apply_undo,
    plan_undo,
    undo_notice,
)
from meteor.context.fork import ForkPoint
from meteor.context.log import FileSessionLog, read_events_readonly
from meteor.context.recovery import validate_log
from meteor.model.base import ModelProvider
from meteor.session import (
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

    统一三种来源（新建 / 恢复 / 分叉），让 CLI 与 REPL 用同一套代码处理，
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
    _closed: bool = field(default=False, init=False, repr=False, compare=False)

    def close(self) -> None:
        """执行清理并关闭自己打开的日志（重复调用安全）。

        清理顺序（M5-7）：执行句柄登记簿的清理回调 → 清空 spill 目录里的文件
        （不删目录本身，也不碰子目录）→ 关闭日志文件。无 spill 时无副作用。
        """
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        try:
            self.agent.cleanup.run("session_close")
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


def _resolve_spec(
    info: SessionInfo,
    spec: AgentSpec | None,
    agent_id: str,
    *,
    model_override: str | None = None,
    workspace_override: Path | None = None,
    max_steps: int | None = None,
    max_tokens: int | None = None,
    max_cost: float | None = None,
) -> AgentSpec:
    """合并会话元信息与显式覆盖：CLI 参数 > ``session.json`` > 默认值。

    预算三维度随显式参数透传（每次启动/恢复/分叉都从当前配置重建，M5-6）——
    漏传任一维度会让恢复后的会话静默失去预算上限（M4 的 ``max_output_chars`` 教训）。
    """
    if spec is not None:
        return spec
    budget = Budget()
    if (
        max_steps is not None
        or max_tokens is not None
        or max_cost is not None
    ):
        budget = Budget(
            max_steps=budget.max_steps if max_steps is None else max_steps,
            max_tokens=max_tokens,
            max_cost=max_cost,
        )
    return AgentSpec(
        name=agent_id,
        model=model_override if model_override is not None else info.model,
        boundary=Boundary(
            workspace=workspace_override if workspace_override is not None else info.workspace
        ),
        budget=budget,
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
) -> SessionStartup:
    """新建会话并返回可对话的句柄（后续事件落盘）。

    日志用 ``FileSessionLog`` 打开——**从第一轮就落盘**，
    这样"建会话 → 中断 → 恢复"才成立（M2 的验收场景）。
    """
    info = new_session(
        model=model,
        workspace=workspace,
        state_dir=state_dir,
        session_id=session_id,
    )
    resolved = _resolve_spec(
        info,
        spec,
        agent_id,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
    )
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
    return SessionStartup(agent=handle, info=info, kind="new", log_owner=log)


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
) -> SessionStartup:
    """按 ID 恢复会话（``--session <id>``）。"""
    try:
        info = load_session(session_id, state_dir=state_dir)
    except SessionNotFoundError as exc:
        raise SessionWiringError(str(exc)) from exc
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
            max_steps=max_steps,
            max_tokens=max_tokens,
            max_cost=max_cost,
        ),
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        pricing=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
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
) -> SessionStartup:
    """恢复最近一个会话（``--resume``）；没有会话时报清晰错误。"""
    sessions = list_sessions(state_dir=state_dir, workspace=workspace)
    if not sessions:
        raise SessionWiringError(
            "没有可恢复的会话"
            + (f"（工作区 {workspace}）" if workspace is not None else "")
            + "。先用不带 --resume 的方式跑一次，或用 --session <id> 指定。"
        )
    info = sessions[0]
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
            max_steps=max_steps,
            max_tokens=max_tokens,
            max_cost=max_cost,
        ),
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        pricing=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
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
) -> SessionStartup:
    restored: RestoredAgent = restore_agent(
        info,
        model=provider,
        tools=tools,
        spec=spec,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        prices=pricing,
        strict=strict,
        allow_truncated_tail=allow_truncated_tail,
    )
    _bind_provider(provider, restored.agent)
    return SessionStartup(
        agent=restored.agent,
        info=info,
        kind="restored",
        restored_events=len(restored.agent.log.all_events()),
        warnings=restored.warnings,
        problems=restored.problems,
        log_owner=restored,
    )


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
) -> SessionStartup:
    """从 ``base`` 分叉出一条新会话（``--fork-at <N>``）。"""
    resolved = _resolve_spec(
        base,
        spec,
        agent_id,
        model_override=model_override,
        workspace_override=workspace_override,
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_cost=max_cost,
    )
    forked: ForkedAgent = fork_agent(
        base,
        point,
        model=provider,
        tools=tools,
        spec=resolved,
        agent_id=agent_id,
        max_output_chars=max_output_chars,
        prices=pricing,
        state_dir=state_dir,
        session_id=session_id,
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
    )


def describe_sessions(*, state_dir: Path | None = None, workspace: Path | None = None) -> str:
    """把会话列表渲染成**可解析**的文本（``--list-sessions``）。

    每行一个会话，制表符分隔：``<created>\t<session_id>\t<model>\t<events>``。
    按创建时间倒序（最近的在前）。输出可被 ``cut`` / ``awk`` 直接处理。
    """
    sessions = list_sessions(state_dir=state_dir, workspace=workspace)
    if not sessions:
        return "（没有会话）\n"
    lines = ["# created\tsession_id\tmodel\tevents"]
    for info in sessions:
        lines.append(
            f"{info.created}\t{info.session_id}\t{info.model}\t{_count_events(info)}"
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
        parent_id=None,
        seq=next_seq,
        restored=outcome.restored_seqs,
        skipped=outcome.skipped_seqs,
        paths=outcome.paths,
        reason=why,
    )
    notice = undo_notice(outcome)
    if notice is None:
        _append_event_lines(info.events_path, (event,))
    else:
        harness = HarnessMessageEvent(
            agent_id=agent_id,
            parent_id=None,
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
