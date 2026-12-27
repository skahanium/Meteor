"""钩子契约与注册表（M6-6 / ADR-0021）。

三个点（``before_request`` / ``permission`` / ``after_turn``）、两种类型（观察型 / 闸门型）、
一条能力（拒绝）。契约只依赖 ``types`` / ``cancel``，被 ``agent/`` 与 ``tools/`` 依赖。
"""

from meteor.hooks.base import (
    DEFAULT_HOOK_TIMEOUT,
    Hook,
    HookOutcome,
    HookRegistry,
    HookResult,
    fire_and_record,
)
from meteor.types import HookEvent, HookKind, HookPayload, HookPoint

__all__ = [
    "DEFAULT_HOOK_TIMEOUT",
    "Hook",
    "HookEvent",
    "HookKind",
    "HookOutcome",
    "HookPayload",
    "HookPoint",
    "HookRegistry",
    "HookResult",
    "fire_and_record",
]
