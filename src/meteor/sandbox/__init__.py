"""沙箱提供者接缝、能力探测与策略生成（ADR-0007 第 2 级 / ADR-0022）。

M6-2 落地**接口 + 探测 + 降级骨架**；M6-3 落地 **Seatbelt 实装、profile 渲染与
策略生成**（``seatbelt.py`` / ``policy.py``）；M7-14 补上**第 3 级（隔离环境）的接口**
（``isolation.py``：provider 协议 + 永不抛异常的探测 + 如实报告，本阶段未实装）。
"""

from meteor.sandbox.base import NullSandboxProvider, SandboxLevel, SandboxProvider
from meteor.sandbox.detect import SANDBOX_EXEC, SandboxProbe, SandboxUnavailable, probe_sandbox
from meteor.sandbox.isolation import (
    ISOLATION_CANDIDATES,
    IsolationProbe,
    IsolationProvider,
    probe_isolation,
)
from meteor.sandbox.policy import USER_TEMP_ROOT, constitutional_roots, policy_for
from meteor.sandbox.seatbelt import SeatbeltProvider, render_profile
from meteor.sandbox.status import SandboxStatus, resolve_sandbox

__all__ = [
    "ISOLATION_CANDIDATES",
    "IsolationProbe",
    "IsolationProvider",
    "NullSandboxProvider",
    "SANDBOX_EXEC",
    "SandboxLevel",
    "SandboxProbe",
    "SandboxProvider",
    "SandboxStatus",
    "SandboxUnavailable",
    "SeatbeltProvider",
    "USER_TEMP_ROOT",
    "constitutional_roots",
    "policy_for",
    "probe_isolation",
    "probe_sandbox",
    "render_profile",
    "resolve_sandbox",
]
