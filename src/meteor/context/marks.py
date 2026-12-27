"""确定性标记器：识别四类死内容（ADR-0014 决定 1 的第一层）。

**零成本、零额外模型调用**——它只读日志，不碰文件系统、不调模型。
依托 M3 的结构化原语：`read_file` / `write_file` / `edit_file` 的
``metadata["path"]`` 是精确的 ``Path``，不是猜出来的。

四类死内容：

| 种类 | 什么情况 | 标谁 |
|---|---|---|
| ``superseded`` | 同一路径被 ``read_file`` 重新读取 | 旧读 |
| ``superseded`` | 相同命令再次执行 | 旧输出 |
| ``stale`` | 文件被 ``edit_file`` / ``write_file`` 改过 | 该文件的旧读 |
| ``duplicate`` | 工具输出的规范化签名完全重复 | 旧条 |
| ``similar`` | 输出前 N 个字符相同（易混淆） | 旧条 |

**标记只追加事件，不改写历史**（ADR-0014 "标记廉价"的定义）——
真正跳过内容的是清扫（M4-4），它才是昂贵的动作。

两条诚实界定：

* ``read_file`` 的路径 100% 精确（结构化参数）；
* ``bash`` 绕道读文件（``sed`` / ``python -c``）**无法追踪**——
  只能按输出签名判重复，不假装能判路径（ADR-0016 的立场）。

本模块**不导入 ``tools/``**：它通过事件里的 ``metadata`` 拿路径，
不直接依赖任何工具实现（架构守卫守着这条）。

## 畸形 metadata：跳过并**记警告**（M4-8）

``metadata["path"]`` 不是 ``Path``、``metadata["command"]`` 不是非空 ``str`` 时，
该条**不做路径/命令维度的标记**（其余维度照常），并把问题交给
``find_marks(..., warnings=out)`` 的调用方。

**不崩、不猜**：日志来自外部数据，``metadata`` 可能被手工改过、被旧版本写过、
或来自一个没按约定返回路径的工具。猜一个路径等于让标记指向错的东西——
清扫会清掉模型还需要的内容。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from meteor.context.log import EventLog
from meteor.types import (
    ContextMarkedEvent,
    LogEvent,
    MarkKind,
    ToolResultEvent,
)

__all__ = [
    "SIMILAR_PREFIX_CHARS",
    "normalize_signature",
    "find_marks",
    "mark_context",
]

#: ``similar`` 的前缀比较长度。ADR-0014 明说"只能用简单启发式，不能太复杂"；
#: 保守取值——太短会把不同内容判成相似，太长则失去意义。
SIMILAR_PREFIX_CHARS = 200


@dataclass(frozen=True)
class _Candidate:
    """一条可能被标记的工具结果（内部使用）。"""

    seq: int
    tool_name: str
    path: Path | None
    command: str | None
    signature: str
    content: str


def normalize_signature(text: str) -> str:
    """把工具输出规范化成可比较的签名。

    只去**易变部分**：首尾空白、连续空白、行尾空白。
    **不改实质内容**——把不同内容判成重复比漏判更危险。

    **不用哈希**：哈希看不出"相似"，而 ``similar`` 这类需要前缀比较。
    """
    lines = [line.strip() for line in text.splitlines()]
    collapsed = " ".join(part for part in lines if part)
    return " ".join(collapsed.split())


def _candidates(
    events: tuple[LogEvent, ...], warnings: list[str] | None = None
) -> list[_Candidate]:
    """从事件里取出所有**成功**的工具结果作为标记候选。

    失败的工具结果不标——错误信息往往是模型下一步的依据
    （它要看到"上次为什么失败"才能改对）。

    Args:
        warnings: 传入列表时，畸形的 ``metadata`` 会往里追加一条可读警告。
            缺省 ``None`` 表示调用方不关心（静默跳过）。
    """
    result: list[_Candidate] = []
    for event in events:
        if not isinstance(event, ToolResultEvent):
            continue
        block = event.result
        if block.is_error:
            continue
        metadata = block.metadata or {}

        raw_path = metadata.get("path")
        path = raw_path if isinstance(raw_path, Path) else None
        if raw_path is not None and path is None and warnings is not None:
            warnings.append(
                f"seq={event.seq} 的 metadata['path'] 不是 Path"
                + f"（实际为 {type(raw_path).__name__}），该条不做路径维度的标记"
            )

        raw_command = metadata.get("command")
        command = raw_command if isinstance(raw_command, str) and raw_command else None
        if (
            raw_command is not None
            and command is None
            and warnings is not None
        ):
            warnings.append(
                f"seq={event.seq} 的 metadata['command'] 不是非空 str"
                + f"（实际为 {type(raw_command).__name__}），该条不做命令维度的标记"
            )

        result.append(
            _Candidate(
                seq=event.seq,
                tool_name=event.name,
                path=path,
                command=command,
                signature=normalize_signature(block.content),
                content=block.content,
            )
        )
    return result


def _mark(
    candidate: _Candidate, kind: MarkKind, reason: str, paths: tuple[Path, ...] = ()
) -> ContextMarkedEvent:
    """造一条标记事件（``agent_id`` 由调用方在追加时统一填）。"""
    return ContextMarkedEvent(
        agent_id="",  # 由 mark_context 统一覆盖
        target_seq=candidate.seq,
        kind=kind,
        reason=reason,
        paths=paths if paths else ((candidate.path,) if candidate.path else ()),
        source="rule",
    )


def find_marks(
    events: tuple[LogEvent, ...], *, warnings: list[str] | None = None
) -> tuple[ContextMarkedEvent, ...]:
    """从事件序列算出全部标记（**不写日志**，纯函数）。

    返回的标记按 ``target_seq`` 升序，且**同一目标只标一次**——
    一个目标既被 superseded 又被 duplicate 时，只保留优先级最高的那条
    （优先级见 ADR-0014 决定 3：已被取代 > 重复 > 相似 > 旧的）。
    """
    candidates = _candidates(events, warnings)
    marks: dict[int, ContextMarkedEvent] = {}
    # 同一目标可能被多类规则命中：按优先级保留最高的那条。
    priority = {"superseded": 0, "stale": 1, "duplicate": 2, "similar": 3}

    def offer(mark: ContextMarkedEvent) -> None:
        existing = marks.get(mark.target_seq)
        if existing is None or priority[mark.kind] < priority[existing.kind]:
            marks[mark.target_seq] = mark

    # ① 同一路径被 read_file 重新读取 → 旧读 superseded
    # ② 相同命令再次执行 → 旧输出 superseded
    seen_paths: dict[Path, _Candidate] = {}
    seen_commands: dict[str, _Candidate] = {}
    # ③ 文件被写原语改过 → 该文件的旧读 stale（先收集写操作的时间线）
    write_seqs: dict[Path, int] = {}
    for candidate in candidates:
        if candidate.tool_name in ("write_file", "edit_file") and candidate.path is not None:
            write_seqs[candidate.path] = candidate.seq

    for candidate in candidates:
        if candidate.tool_name == "read_file" and candidate.path is not None:
            previous = seen_paths.get(candidate.path)
            if previous is not None:
                offer(
                    _mark(
                        previous,
                        "superseded",
                        f"路径 {candidate.path} 被重新读取（seq={candidate.seq}），旧读已无价值",
                    )
                )
            seen_paths[candidate.path] = candidate
        elif candidate.command is not None:
            previous = seen_commands.get(candidate.command)
            if previous is not None:
                offer(
                    _mark(
                        previous,
                        "superseded",
                        f"命令 {candidate.command!r} 再次执行（seq={candidate.seq}），旧输出已无价值",
                    )
                )
            seen_commands[candidate.command] = candidate

    # ③ stale：读发生在该文件的最后一次写入**之后**才算过期
    for candidate in candidates:
        if candidate.tool_name != "read_file" or candidate.path is None:
            continue
        written_at = write_seqs.get(candidate.path)
        if written_at is not None and candidate.seq < written_at:
            offer(
                _mark(
                    candidate,
                    "stale",
                    f"文件 {candidate.path} 在 seq={written_at} 被修改，此前的读取内容已过期",
                )
            )

    # ④ duplicate：规范化签名完全重复
    seen_signatures: dict[str, _Candidate] = {}
    for candidate in candidates:
        if not candidate.signature:
            continue
        previous = seen_signatures.get(candidate.signature)
        if previous is not None:
            offer(
                _mark(
                    previous,
                    "duplicate",
                    f"工具输出与 seq={candidate.seq} 的输出完全重复",
                )
            )
        # **始终更新为最新一条**：三条相同输出 A/B/C 时，A 与 B 都该被标
        # （只有 C 是最新需要保留的）；只记第一条会把 B 漏成"看起来还在用"。
        seen_signatures[candidate.signature] = candidate

    # ⑤ similar：前 N 个字符相同（易混淆）
    seen_prefixes: dict[str, _Candidate] = {}
    for candidate in candidates:
        prefix = candidate.signature[:SIMILAR_PREFIX_CHARS]
        if len(prefix) < SIMILAR_PREFIX_CHARS:
            continue  # 太短的输出不判相似，避免把"OK"之类的判成相似
        previous = seen_prefixes.get(prefix)
        if previous is not None and previous.signature != candidate.signature:
            offer(
                _mark(
                    previous,
                    "similar",
                    f"输出前 {SIMILAR_PREFIX_CHARS} 字符与 seq={candidate.seq} 相同，容易混淆",
                )
            )
        seen_prefixes[prefix] = candidate

    return tuple(marks[seq] for seq in sorted(marks))


def mark_context(
    log: EventLog,
    agent_id: str,
    *,
    warnings: list[str] | None = None,
    parent_id: str | None = None,
) -> tuple[ContextMarkedEvent, ...]:
    """算出标记并**追加**到日志（幂等：已标记过的目标不重复标）。

    Args:
        log: 事件日志（只追加）。
        agent_id: 标记属于哪个智能体。
        warnings: 传入列表时，畸形的 ``metadata`` 会往里追加一条可读警告
            （不崩、不猜——见模块文档）。
        parent_id: 该智能体的父节点（M7-6 血缘补齐；根为 ``None``）。旧调用
            不传时保持 ``None``，与既有日志兼容。

    Returns:
        本次**新追加**的标记事件（已存在的不重复追加）。
    """
    events = log.events_for(agent_id)
    # 同一目标只记一条标记（不论规则还是模型显式）：重复事件只让日志变脏，
    # 不会让清扫更准确。``find_marks`` 自身也已按目标去重。
    existing_targets = {
        event.target_seq
        for event in events
        if isinstance(event, ContextMarkedEvent)
    }
    appended: list[ContextMarkedEvent] = []
    for mark in find_marks(events, warnings=warnings):
        if mark.target_seq in existing_targets:
            continue
        stamped = log.append(
            ContextMarkedEvent(
                agent_id=agent_id,
                parent_id=parent_id,
                target_seq=mark.target_seq,
                kind=mark.kind,
                reason=mark.reason,
                paths=mark.paths,
                source="rule",
            )
        )
        existing_targets.add(mark.target_seq)
        appended.append(stamped)
    return tuple(appended)
