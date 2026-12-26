"""撤销：按写前快照逆序还原，只追加 ``UndoEvent``（M5-10 / ADR-0020）。

四条纪律：

* **规划纯函数、确定性**：``plan_undo(events, ...)`` 只看日志内容（不看时间、
  随机数），从 ``SideEffectEvent`` 与 ``SnapshotEvent`` 算出逆序的还原目标；
* **还原如实**：``apply_undo`` 逐项把前像写回（新建的文件删除），不可逆项、
  快照缺失或单项失败都跳过并报告，**不中断其余项**；
* **不静默丢改动**：``until_seq`` 撤销时，如果同一路径上还有更晚的、不在撤销范围内
  的写，还原前像会把那次写覆盖掉——这种目标**跳过并说明**，不替用户做决定；
* **不覆盖之后的改动**：每次写入都在 ``SideEffectEvent.sha256_after`` 里记下写进文件的
  内容指纹。还原之前先比对文件现在的内容——还是这份内容才还原；被改过、被删除、
  变成了符号链接或目录，就**不动它并报告**（进 ``conflicted``）。旧日志没有指纹，
  无从比对，保持原来的行为；
* **历史只追加**：撤销不改写日志前缀，调用方只追加一条 ``UndoEvent``；
  读源日志必须走 ``read_events_readonly``（``FileSessionLog`` 打开会修尾）。

同一文件的多次写：并行工具调用时，副作用的**记账顺序是调用顺序**，而实际的
"捕获 + 替换"顺序可能不同。``apply_undo`` 对同一路径的多个前像按快照清单里的
**捕获链**（``SnapshotStore.predecessor``）逆序还原，保证最后落盘的是最早那张前像；
清单里没有链信息时退回按 ``seq`` 逆序。

撤销粒度：

* ``until_seq``：撤销 ``seq <= until_seq`` 的全部副作用（逆序）；
* ``last_n``：最近 N 条**可逆**副作用（按写入逆序还原；窗口内更晚的不可逆项
  一并进 ``skipped`` 如实报告）；
* 两者都为空：撤销全部尚未处理的副作用；
* 已被既有 ``UndoEvent`` 记录为 ``restored`` / ``skipped`` 的副作用不再重复处理
  ——重复 undo 是幂等的（第二次没有可撤销项）。
"""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
from dataclasses import dataclass, replace
from pathlib import Path

from meteor.tools.snapshot import SnapshotError, SnapshotStore
from meteor.types import (
    LogEvent,
    SideEffectEvent,
    SideEffectKind,
    SnapshotEvent,
    UndoEvent,
)

__all__ = [
    "UndoError",
    "UndoTarget",
    "UndoPlan",
    "UndoFailure",
    "UndoOutcome",
    "plan_undo",
    "apply_undo",
    "default_undo_reason",
    "describe_undo_outcome",
    "undo_notice",
]

#: 撤销提示里最多逐条列出的路径数；更多时只给总数（**拍的**）。
_NOTICE_PATH_LIMIT = 8


class UndoError(ValueError):
    """撤销参数非法，或源日志状态不适合执行撤销（如尾部半行/校验失败）。"""


@dataclass(frozen=True)
class UndoTarget:
    """一个待撤销的副作用目标（还原或跳过）。"""

    seq: int
    """对应的 ``SideEffectEvent`` 序号。"""
    agent_id: str
    tool_call_id: str
    tool_name: str
    kind: SideEffectKind
    target: str
    """原始 ``SideEffectEvent.target``（写操作为路径字符串，bash 为命令文本）。"""
    path: Path | None = None
    snapshot_ref: str | None = None
    existed: bool | None = None
    bytes_before: int | None = None
    reason: str = ""
    """不可逆 / 跳过原因；可还原目标为空串。"""
    sha256_after: str | None = None
    """这次写入写进文件的内容指纹；``None`` 表示日志里没有（旧日志），撤销时不做比对。"""


@dataclass(frozen=True)
class UndoPlan:
    """一次撤销的确定性规划结果（逆序：最新副作用在前）。"""

    restorable: tuple[UndoTarget, ...]
    skipped: tuple[UndoTarget, ...]
    paths: tuple[Path, ...]
    until_seq: int | None = None
    last_n: int | None = None

    @property
    def is_empty(self) -> bool:
        """既没有可还原项、也没有需要报告的跳过项。"""
        return not self.restorable and not self.skipped


@dataclass(frozen=True)
class UndoFailure:
    """一项还原失败（不中断其余项）。"""

    target: UndoTarget
    error: str


@dataclass(frozen=True)
class UndoOutcome:
    """一次撤销的实际结果（供调用方写 ``UndoEvent`` 与展示）。"""

    plan: UndoPlan
    restored: tuple[UndoTarget, ...]
    skipped: tuple[UndoTarget, ...]
    failed: tuple[UndoFailure, ...]
    paths: tuple[Path, ...]
    ran_by: str
    reason: str
    conflicted: tuple[UndoTarget, ...] = ()
    """文件在写入之后被改动过、因此**没有动**的目标（同时列在 ``skipped`` 里）。"""
    event: UndoEvent | None = None
    """已追加的 ``UndoEvent``（``apply_undo`` 单独调用时为 ``None``）。"""

    @property
    def restored_seqs(self) -> tuple[int, ...]:
        return tuple(target.seq for target in self.restored)

    @property
    def skipped_seqs(self) -> tuple[int, ...]:
        return tuple(target.seq for target in self.skipped)

    @property
    def skip_reasons(self) -> tuple[str, ...]:
        """与 ``skipped_seqs`` 一一对应的跳过原因（写进 ``UndoEvent.skip_reasons``）。"""
        return tuple(target.reason or "不可逆" for target in self.skipped)

    def describe(self) -> str:
        """人可读结果摘要。"""
        return describe_undo_outcome(self)


def default_undo_reason(until_seq: int | None, last_n: int | None, *, empty: bool = False) -> str:
    """默认的撤销原因（写进 ``UndoEvent.reason``）。"""
    if empty:
        return "没有可撤销项（或全部已处理）"
    if last_n is not None:
        return f"撤销最近 {last_n} 条可逆副作用"
    if until_seq is not None:
        return f"撤销 seq <= {until_seq} 的副作用"
    return "撤销全部未处理副作用"


def _validate_filters(until_seq: int | None, last_n: int | None) -> None:
    if until_seq is not None and last_n is not None:
        raise UndoError("until_seq 与 last_n 只能二选一")
    if until_seq is not None:
        if not isinstance(until_seq, int) or isinstance(until_seq, bool) or until_seq < 0:
            raise UndoError(f"until_seq 必须是非负整数，实际为 {until_seq!r}")
    if last_n is not None:
        if not isinstance(last_n, int) or isinstance(last_n, bool) or last_n < 1:
            raise UndoError(f"last_n 必须是大于 0 的整数，实际为 {last_n!r}")


def _is_restorable(target: UndoTarget) -> bool:
    """可还原目标必须路径、快照引用与快照元信息齐全，且没有跳过原因。"""
    return (
        target.reason == ""
        and target.path is not None
        and target.snapshot_ref is not None
        and target.existed is not None
        and target.bytes_before is not None
    )


def _path_for_skipped(effect: SideEffectEvent) -> Path | None:
    """无快照写操作尽量给出目标路径（bash 的 process_spawn 没有路径）。"""
    if effect.kind == "process_spawn":
        return None
    if effect.target:
        return Path(effect.target)
    return None


def _target_from_effect(
    effect: SideEffectEvent,
    *,
    path: Path | None = None,
    snapshot_ref: str | None = None,
    existed: bool | None = None,
    bytes_before: int | None = None,
    reason: str = "",
) -> UndoTarget:
    return UndoTarget(
        seq=effect.seq,
        agent_id=effect.agent_id,
        tool_call_id=effect.tool_call_id,
        tool_name=effect.tool_name,
        kind=effect.kind,
        target=effect.target,
        path=path,
        snapshot_ref=snapshot_ref,
        existed=existed,
        bytes_before=bytes_before,
        reason=reason,
        sha256_after=effect.sha256_after or None,
    )


def _classify(
    effect: SideEffectEvent,
    snapshot: SnapshotEvent | None,
) -> UndoTarget:
    """把一个 ``SideEffectEvent`` 分类为可还原或跳过目标。

    ``snapshot`` 是同一 ``(agent_id, tool_call_id)`` 在该副作用**之前**最近的一条
    ``SnapshotEvent``（由 ``plan_undo`` 顺序配对），重复使用同一 id 时不会配错。
    """
    if effect.kind == "process_spawn":
        return _target_from_effect(
            effect, reason="不可逆：进程执行没有可快照的文件路径"
        )
    if not effect.reversible or not effect.snapshot_ref:
        reason = (
            "不可逆：该写操作没有写前快照"
            if not effect.snapshot_ref
            else "不可逆：SideEffectEvent 未标记可逆"
        )
        return _target_from_effect(
            effect, path=_path_for_skipped(effect), reason=reason
        )
    if snapshot is None:
        return _target_from_effect(
            effect,
            path=_path_for_skipped(effect),
            snapshot_ref=effect.snapshot_ref,
            reason="快照元数据缺失：日志里没有匹配的 SnapshotEvent",
        )
    if snapshot.ref != effect.snapshot_ref:
        return _target_from_effect(
            effect,
            path=snapshot.path,
            snapshot_ref=effect.snapshot_ref,
            reason="快照元数据不一致：snapshot_ref 与 SnapshotEvent.ref 不匹配",
        )
    return _target_from_effect(
        effect,
        path=snapshot.path,
        snapshot_ref=effect.snapshot_ref,
        existed=snapshot.existed,
        bytes_before=snapshot.bytes_before,
    )


def plan_undo(
    events: Iterable[LogEvent],
    *,
    until_seq: int | None = None,
    last_n: int | None = None,
) -> UndoPlan:
    """从日志算出**逆序**要撤销的目标（纯函数、确定性、只看日志内容）。

    Args:
        events: 日志事件（可含多个智能体；按 ``seq`` 排序后处理）。
        until_seq: 只撤销 ``seq <= until_seq`` 的副作用（含边界）。
        last_n: 只撤销最近 N 条**可逆**副作用（不含已被既有 ``UndoEvent``
            处理过的）；窗口内更晚的不可逆项会进 ``skipped``。

    Returns:
        ``UndoPlan``：``restorable`` / ``skipped`` 均为逆序（最新在前），
        ``paths`` 为涉及的实际文件路径（去重、按处理顺序）。

    Raises:
        UndoError: 两个过滤器同时给出，或取值非法。
    """
    _validate_filters(until_seq, last_n)
    ordered = sorted(events, key=lambda event: event.seq)

    accounted: set[int] = set()
    for event in ordered:
        if isinstance(event, UndoEvent):
            accounted.update(event.restored)
            accounted.update(event.skipped)

    # 按时间顺序把每个副作用与它**之前**最近的 SnapshotEvent 配对：
    # 同一 tool_call_id 被复用时不会误配到更晚的快照。
    pending: list[tuple[SideEffectEvent, SnapshotEvent | None]] = []
    snapshots_by_call: dict[tuple[str, str], SnapshotEvent] = {}
    # until_seq 模式下，范围之外（更晚）仍留在磁盘上的写：路径 → 最新序号。
    later_writes: dict[Path, int] = {}
    for event in ordered:
        if isinstance(event, SnapshotEvent):
            snapshots_by_call[(event.agent_id, event.tool_call_id)] = event
        elif isinstance(event, SideEffectEvent) and event.seq not in accounted:
            snapshot = snapshots_by_call.get((event.agent_id, event.tool_call_id))
            if until_seq is not None and event.seq > until_seq:
                later_path = snapshot.path if snapshot is not None else _path_for_skipped(event)
                if later_path is not None:
                    later_writes[later_path] = event.seq
                continue
            pending.append((event, snapshot))

    selected: list[UndoTarget] = []
    restorable_seen = 0
    for effect, snapshot in reversed(pending):
        target = _classify(effect, snapshot)
        if _is_restorable(target) and target.path in later_writes:
            # 还原这张前像会把更晚的那次写覆盖掉：如实报告，不替用户决定。
            target = replace(
                target,
                reason=(
                    f"同一路径在 seq {later_writes[target.path]} 还有未撤销的更晚写入，"
                    "现在还原会丢掉那次改动（请把撤销范围扩大到它，或改用 /undo N）"
                ),
            )
        selected.append(target)
        if _is_restorable(target):
            restorable_seen += 1
            if last_n is not None and restorable_seen >= last_n:
                break

    restorable = tuple(target for target in selected if _is_restorable(target))
    skipped = tuple(target for target in selected if not _is_restorable(target))
    paths = tuple(
        dict.fromkeys(
            target.path
            for target in (*restorable, *skipped)
            if target.path is not None
        )
    )
    return UndoPlan(
        restorable=restorable,
        skipped=skipped,
        paths=paths,
        until_seq=until_seq,
        last_n=last_n,
    )


def _delete_restored_absent(path: Path) -> None:
    """撤销"新建文件"的副作用：把目标文件删掉（不存在视为已达成）。"""
    if path.is_symlink():
        path.unlink()
        return
    if path.is_dir():
        raise IsADirectoryError(f"目标路径是目录，拒绝删除：{path}")
    if path.exists():
        path.unlink()


@dataclass(frozen=True)
class _RestoreProblem:
    """一项没还原成的原因：``conflict`` 为真是"文件在写入之后变过，故意不动"，否则是失败。"""

    conflict: bool
    message: str


def _sha256_of_file(path: Path) -> str:
    """流式计算文件内容的 SHA-256（文件可能很大，不整个读进内存）。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _conflict(target: UndoTarget, path: Path) -> _RestoreProblem | None:
    """文件还是这次写入留下的样子吗？不是就不能动它。

    撤销会把前像写回去——如果用户（或别的程序）在写入之后改过这个文件，还原等于
    悄悄抹掉后来的改动。所以先比对内容指纹；读文件失败按失败处理（不是冲突）。
    """
    if target.sha256_after is None:
        return None  # 旧日志没有内容指纹：无从比对，保持原来的行为
    if path.is_symlink():
        return _RestoreProblem(True, "路径在写入之后被替换成了符号链接，未还原以免写到别处")
    if path.is_dir():
        return _RestoreProblem(True, "路径在写入之后变成了目录，未还原")
    if not path.exists():
        if target.existed is False:
            return None  # 这次写入新建的文件已经被删掉：正是撤销要达到的状态
        return _RestoreProblem(True, "文件在写入之后已被删除，未还原以免抹掉这一变化")
    try:
        current = _sha256_of_file(path)
    except OSError as exc:
        return _RestoreProblem(False, f"{type(exc).__name__}: {exc}")
    if current != target.sha256_after:
        return _RestoreProblem(
            True, "文件在写入之后被改动过（当前内容与这次写入的结果不一致），未还原以免覆盖新的改动"
        )
    return None


def _restore_one(store: SnapshotStore | None, target: UndoTarget) -> _RestoreProblem | None:
    """还原一项；成功返回 ``None``，否则返回原因（区分冲突与失败）。"""
    if store is None:
        return _RestoreProblem(False, "没有可用的快照存储")
    ref = target.snapshot_ref
    if not ref:
        return _RestoreProblem(False, "缺少 snapshot_ref")
    if not store.exists(ref):
        return _RestoreProblem(False, "快照缺失或已被清理")
    try:
        original = store.original_path(ref)
    except SnapshotError as exc:
        return _RestoreProblem(False, str(exc))
    if target.path is not None and original != target.path:
        return _RestoreProblem(
            False, f"快照目标路径与日志不一致（清单：{original}，日志：{target.path}）"
        )
    problem = _conflict(target, original)
    if problem is not None:
        return problem
    try:
        info = store.restore(ref)
        if not info.existed:
            _delete_restored_absent(original)
    except (SnapshotError, OSError) as exc:
        return _RestoreProblem(False, f"{type(exc).__name__}: {exc}")
    return None


def apply_undo(
    store: SnapshotStore | None,
    plan: UndoPlan,
    *,
    ran_by: str,
) -> UndoOutcome:
    """按 ``plan`` 逆序还原（逐项独立，失败不中断其余项）。

    Args:
        store: 写前快照存储（会话的快照目录）；``None`` 时所有可还原项记为失败。
        plan: ``plan_undo`` 的结果。
        ran_by: 谁发起撤销（写进 ``UndoOutcome.ran_by`` 供展示/审计）。

    Returns:
        ``UndoOutcome``：成功项、跳过项（规划跳过 + 冲突 + 还原失败）、冲突明细、
        失败明细与路径。
    """
    restored: list[UndoTarget] = []
    failed: list[UndoFailure] = []
    conflicted: list[UndoTarget] = []
    skipped: list[UndoTarget] = list(plan.skipped)

    for target in _ordered_for_restore(store, plan.restorable):
        problem = _restore_one(store, target)
        if problem is None:
            restored.append(target)
        elif problem.conflict:
            # 文件在写入之后被改动过：不动它，如实报告。这不是"还原失败"。
            kept = replace(target, reason=problem.message)
            conflicted.append(kept)
            skipped.append(kept)
        else:
            failed.append(UndoFailure(target=target, error=problem.message))
            skipped.append(replace(target, reason=f"还原失败：{problem.message}"))

    # 跳过项按序号逆序给出（最新在前），去重且确定性。
    deduped_skipped: dict[int, UndoTarget] = {}
    for target in sorted(skipped, key=lambda item: item.seq, reverse=True):
        deduped_skipped.setdefault(target.seq, target)
    skipped_tuple = tuple(deduped_skipped.values())

    return UndoOutcome(
        plan=plan,
        restored=tuple(restored),
        skipped=skipped_tuple,
        failed=tuple(failed),
        conflicted=tuple(conflicted),
        paths=plan.paths,
        ran_by=ran_by,
        reason=default_undo_reason(
            plan.until_seq, plan.last_n, empty=plan.is_empty
        ),
    )


def _ordered_for_restore(
    store: SnapshotStore | None, restorable: tuple[UndoTarget, ...]
) -> list[UndoTarget]:
    """保持计划的逆序；同一路径的多个前像改按**捕获链**逆序（最新捕获先还原）。

    并行写同一文件时，记账顺序可能与实际写入顺序不同。快照清单为每次捕获记下同
    路径的上一个 ref（``SnapshotStore.predecessor``）；同组里链最深的是最新捕获，
    先还原它，最早捕获的前像最后落盘。拿不到链信息（旧清单 / 无存储）时组内
    保持 ``seq`` 逆序。
    """
    if store is None:
        return list(restorable)
    groups: dict[Path, list[UndoTarget]] = {}
    for target in restorable:
        if target.path is not None:
            groups.setdefault(target.path, []).append(target)
    multi = {path: members for path, members in groups.items() if len(members) > 1}
    if not multi:
        return list(restorable)

    def chain_depth(target: UndoTarget, members: list[UndoTarget]) -> int:
        refs = {member.snapshot_ref for member in members}
        steps = 0
        current = target.snapshot_ref
        seen: set[str | None] = set()
        while current in refs and current not in seen:
            seen.add(current)
            current = store.predecessor(current) if current else None
            steps += 1
        return steps

    ordered: dict[Path, list[UndoTarget]] = {
        path: sorted(
            members,
            key=lambda member: (-chain_depth(member, members), -member.seq),
        )
        for path, members in multi.items()
    }
    result: list[UndoTarget] = []
    emitted: set[Path] = set()
    for target in restorable:
        if target.path is None or target.path not in ordered:
            result.append(target)
        elif target.path not in emitted:
            emitted.add(target.path)
            result.extend(ordered[target.path])
    return result


def undo_notice(outcome: UndoOutcome) -> str | None:
    """撤销之后给模型看的提示文本；没有任何可撤销的目标时返回 ``None``。

    撤销改的是磁盘，而模型的上下文里还留着"我写过这个文件"的工具结果。不告诉
    它，它就会基于已经不存在的文件内容继续工作。有目标因为"文件在写入之后被改动过"
    而没有还原时同样要告诉它：用户想撤销这次写入，而文件已经不是模型写的那份了。
    提示走 ``HarnessMessageEvent`` 追加在末尾（与活锁提示同款，不打掉前缀缓存），
    由调用方负责落日志。
    """
    if not outcome.restored and not outcome.conflicted:
        return None
    lines: list[str] = []
    if outcome.restored:
        lines.append(
            f"[harness] 刚执行了撤销：{len(outcome.restored)} 项文件写入已被还原，"
            + "磁盘内容已改变。"
        )
        for target in outcome.restored[:_NOTICE_PATH_LIMIT]:
            if target.path is None:
                continue
            if target.existed:
                lines.append(f"- {target.path} 已还原为那次写入之前的内容")
            else:
                lines.append(f"- {target.path} 是被撤销的那次写入新建的文件，现已删除")
        if len(outcome.restored) > _NOTICE_PATH_LIMIT:
            lines.append(f"- ……另有 {len(outcome.restored) - _NOTICE_PATH_LIMIT} 项，见撤销记录")
    else:
        lines.append("[harness] 刚执行了撤销，但没有文件被还原。")
    kept = [target.path for target in outcome.conflicted if target.path is not None]
    if kept:
        lines.append(
            f"- {len(kept)} 项没有还原（文件在写入之后被改动过，保持现状）："
            + "、".join(str(path) for path in kept[:_NOTICE_PATH_LIMIT])
        )
    if kept:
        lines.append(
            "请以磁盘上的当前内容为准；需要时重新读取文件。"
            + "没有还原的那些路径仍是写入后的内容（可能还叠加了之后的改动）。"
        )
    else:
        lines.append("请以磁盘上的当前内容为准；需要时重新读取文件，不要假设此前的写入仍然有效。")
    return "\n".join(lines)


def describe_undo_outcome(outcome: UndoOutcome) -> str:
    """把撤销结果渲染成可读文本（CLI / REPL 共用；纯文本，不含富文本标记）。"""
    if not outcome.restored and not outcome.skipped and not outcome.failed:
        return "没有可撤销的副作用。"
    head = f"已还原 {len(outcome.restored)} 项，跳过 {len(outcome.skipped)} 项"
    if outcome.failed:
        head += f"（其中失败 {len(outcome.failed)} 项）"
    lines = [head]
    for target in outcome.restored:
        display = target.path if target.path is not None else target.target
        lines.append(f"  还原 seq={target.seq} {target.tool_name} {display}")
    for target in (*outcome.plan.skipped, *outcome.conflicted):
        display = ""
        if target.path is not None:
            display = f" {target.path}"
        elif target.target:
            display = f" {target.target}"
        lines.append(
            f"  跳过 seq={target.seq} {target.tool_name}{display}：{target.reason or '不可逆'}"
        )
    for failure in outcome.failed:
        display = (
            failure.target.path
            if failure.target.path is not None
            else failure.target.target
        )
        lines.append(
            f"  失败 seq={failure.target.seq} {failure.target.tool_name} {display}：{failure.error}"
        )
    return "\n".join(lines)
