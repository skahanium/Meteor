"""上下文层：事件日志接缝与确定性上下文投影（ADR-0008 / 原则 2 / 原则 4）。

这一层回答三个问题：
1. 发生了什么？——由 append-only 的 ``EventLog`` 记录（内存实现或落盘 JSONL 实现）；
2. 模型这一轮该看到什么？——由 ``ContextAssembler`` 从日志确定性投影出 ``ModelRequest``；
3. 权限到底做了什么？——由 ``project_audit`` 从日志投影出审计摘要（给人看，不进模型）。
"""

from meteor.context.assembler import (
    DEFAULT_IDENTITY_PROMPT,
    CompactingAssembler,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.livelock import (
    DEFAULT_WITHIN_TURNS,
    LivelockHit,
    active_pauses,
    check_livelock,
    detect_livelock,
    is_paused,
)
from meteor.context.audit import AuditSummary, project_audit
from meteor.context.marks import find_marks, mark_context, normalize_signature
from meteor.context.fork import ForkError, ForkPoint, ForkView
from meteor.context.log import (
    LOG_HEADER_MARKER,
    EventLog,
    FileSessionLog,
    InMemoryLog,
    LogCorruptedError,
    LogFormatError,
    SessionLogError,
    read_events_readonly,
)
from meteor.context.recovery import validate_log
from meteor.context.sweep import (
    DEFAULT_CACHE_READ_RATIO,
    RentEntry,
    RentLedger,
    SweepDecision,
    SweepTrigger,
    pending_model_requests,
    plan_sweep,
    project_rent,
    should_sweep,
    sweep_context,
    sweepable_seqs,
    swept_seqs_from,
)

__all__ = [
    "EventLog",
    "InMemoryLog",
    "FileSessionLog",
    "SessionLogError",
    "LogFormatError",
    "LogCorruptedError",
    "read_events_readonly",
    "LOG_HEADER_MARKER",
    "validate_log",
    "ForkPoint",
    "ForkView",
    "ForkError",
    "DEFAULT_IDENTITY_PROMPT",
    "ContextAssembler",
    "DefaultContextAssembler",
    "CompactingAssembler",
    "AuditSummary",
    "project_audit",
    "find_marks",
    "mark_context",
    "normalize_signature",
    "RentEntry",
    "RentLedger",
    "SweepDecision",
    "SweepTrigger",
    "DEFAULT_CACHE_READ_RATIO",
    "project_rent",
    "should_sweep",
    "swept_seqs_from",
    "sweepable_seqs",
    "pending_model_requests",
    "plan_sweep",
    "sweep_context",
    "LivelockHit",
    "DEFAULT_WITHIN_TURNS",
    "detect_livelock",
    "is_paused",
    "active_pauses",
    "check_livelock",
]
