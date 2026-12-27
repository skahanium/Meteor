"""沙箱状态：探测结论 + **实际生效**的提供者（M6-2 骨架 / M6-3 接线）。

**横幅与日志报告的是 ``level``，不是探测结果**——这是 ADR-0007 代价第三条的核心：
"以为有沙箱其实没有"比"明确知道没有"危险得多。

M6-3 起 ``resolve_sandbox`` 真的按探测结论选提供者：探测通过就用
``SeatbeltProvider``（第 2 级），否则退回 ``NullSandboxProvider``（第 1 级）。
**降级不是错误**——会话照常进行，只是横幅与 ``SandboxDegradedEvent`` 要如实说明。
"""

from __future__ import annotations

from dataclasses import dataclass

from meteor.sandbox.base import NullSandboxProvider, SandboxLevel, SandboxProvider
from meteor.sandbox.detect import SandboxProbe, probe_sandbox
from meteor.sandbox.seatbelt import SeatbeltProvider

__all__ = ["SandboxStatus", "resolve_sandbox"]

#: 防御性文案：``resolve_sandbox`` 不会造出"探测可用却第 1 级"的状态，
#: 但 ``SandboxStatus`` 是公开构造的——有人显式塞一个降级提供者进来时，
#: ``reason`` 仍然不能把探测结论当成生效级别来说。
_PROBE_AVAILABLE_BUT_DOWNGRADED = (
    "探测到 Seatbelt 可用，但本次会话显式指定了第 1 级提供者（未启用操作系统沙箱）"
)


@dataclass(frozen=True)
class SandboxStatus:
    """一次会话生效的沙箱状态。

    ``provider`` 决定**实际生效**的级别；``probe`` 只解释"为什么是这个级别"。
    两者分开是因为探测结论与生效级别可以不一致（探测可用但显式降级）。
    """

    provider: SandboxProvider
    probe: SandboxProbe

    @property
    def level(self) -> SandboxLevel:
        return self.provider.level

    @property
    def reason(self) -> str:
        """为什么是当前级别（人可读，进横幅与 ``SandboxDegradedEvent``）。"""
        if self.provider.level == 2:
            return self.provider.describe()
        if not self.probe.available:
            return self.probe.reason
        return _PROBE_AVAILABLE_BUT_DOWNGRADED


def resolve_sandbox(*, probe: SandboxProbe | None = None) -> SandboxStatus:
    """探测本机能力并选出**实际生效**的提供者。

    探测通过 → ``SeatbeltProvider``（第 2 级）；任何不可用 → ``NullSandboxProvider``
    （第 1 级）。探测自己抛异常也只会得到"不可用"，不会掀翻启动（见 ``detect.py``）。

    Args:
        probe: 注入探测结论（测试用）；``None`` 时真的探测一次。
    """
    result = probe_sandbox() if probe is None else probe
    provider: SandboxProvider = (
        SeatbeltProvider(result.executable) if result.available else NullSandboxProvider()
    )
    return SandboxStatus(provider=provider, probe=result)
