"""第 3 级：隔离环境的**接口**（M7-14 / ADR-0007）。

ADR-0007 的第 3 级是"留出隔离环境的接口"——容器 / 微虚拟机隔离：
**留接口，不自己实现**（成本是另一个量级）。本模块只做三件事：

1. **provider 协议**（:class:`IsolationProvider`）：与 ``SandboxProvider`` **同形**，
   ``level`` 恒为 3——将来实装任何一个后端，``tools/shell.py::apply_sandbox`` 与
   ``tools/bash.py`` 一行都不用改（它们只认 ``wrap(argv, policy=…)``）；
2. **能力探测**（:func:`probe_isolation`）：看本机有没有候选后端（docker / podman / …），
   **永不抛异常**——与 ``probe_sandbox`` 同一纪律：探测自己坏了不能掀翻启动；
3. **如实报告**（:class:`IsolationProbe`）：候选后端**只报告、不启用**——本阶段没有
   实装，报告里必须写清"第 3 级尚未实装"，不能让横幅暗示存在隔离环境。

**降级链 3 → 2 → 1** 由 ``sandbox/status.py`` 的 ``resolve_sandbox`` 负责：
要求第 3 级而拿不到 → 第 2 级（Seatbelt）→ 第 1 级（收窄 + 判定），每一级都如实报告
当前级别与原因；**降级绝不放宽判定**（``readonly_enforced`` 只在 ≥ 2 时为真）。

**这一层换来了什么**（原则 9：加一层间接必须说清）：换来"隔离环境可插"——
后端是**已经确定会变**的维度（容器 / 微虚拟机 / 远程执行），接口先立住，
实装时不动 ``bash``、判定与横幅的任何一个字。
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from meteor.sandbox.base import SandboxLevel
from meteor.types import SandboxPolicy

__all__ = [
    "ISOLATION_CANDIDATES",
    "IsolationProbe",
    "IsolationProvider",
    "probe_isolation",
]

#: 第 3 级的候选后端——**只用于探测与如实报告**，本阶段一个都不实装。
ISOLATION_CANDIDATES: tuple[str, ...] = (
    "docker",
    "podman",
    "nerdctl",
    "firecracker",
    "lima",
)


@runtime_checkable
class IsolationProvider(Protocol):
    """第 3 级提供者：把 argv 包进隔离环境（容器 / 微虚拟机）。

    与 ``SandboxProvider`` **同形**，差别只有 ``level`` 恒为 3。
    实装任何一个后端时，``apply_sandbox`` / ``bash`` 都不需要改。
    """

    @property
    def name(self) -> str:
        """提供者名字（给人看，也进横幅）。"""
        ...

    @property
    def level(self) -> SandboxLevel:
        """实际生效的拦截级别——第 3 级提供者恒为 3。"""
        ...

    def available(self) -> bool:
        """这个后端现在能不能用（探测结论；调用方不得假设它不会抛异常）。"""
        ...

    def wrap(self, argv: Sequence[str], *, policy: SandboxPolicy) -> tuple[str, ...]:
        """返回真正交给 ``create_subprocess_exec`` 的参数序列（隔离环境的启动命令 + argv）。"""
        ...

    def describe(self) -> str:
        """一句话说明当前生效的是什么（进横幅，必须诚实）。"""
        ...


@dataclass(frozen=True)
class IsolationProbe:
    """一次第 3 级能力探测的结论（纯数据）。

    ``detected`` 是找到的候选后端（``None`` = 一个都没找到）；``implemented``
    **本阶段恒为 False**——接口在、实装不在。``reason`` 是人可读的一句话，
    进横幅与 ``SandboxDegradedEvent``。
    """

    detected: str | None
    platform: str
    reason: str
    implemented: bool = False

    @property
    def available(self) -> bool:
        """第 3 级现在能不能用——**没有实装就永远 False**（不谎称有隔离环境）。"""
        return self.implemented and self.detected is not None


def _default_which(name: str) -> str | None:
    return shutil.which(name)


def probe_isolation(
    *,
    platform: str | None = None,
    candidates: Sequence[str] = ISOLATION_CANDIDATES,
    which: Callable[[str], str | None] | None = None,
) -> IsolationProbe:
    """探测本机有没有第 3 级候选后端——**永不抛异常**。

    三个参数都是为可测性留的注入点（与 ``probe_sandbox`` 同款）：测试传构造好的
    平台 / 候选表 / 查找函数，不必真的动文件系统。

    只捕 ``Exception``——``KeyboardInterrupt`` 与 ``asyncio.CancelledError`` 必须照常透传。
    """
    target = sys.platform if platform is None else platform
    lookup = _default_which if which is None else which
    try:
        for name in candidates:
            if lookup(name):
                return IsolationProbe(
                    detected=name,
                    platform=target,
                    reason=f"检测到候选后端 {name}（接口已留、尚未实装，本次会话不启用）",
                )
        listed = " / ".join(str(name) for name in candidates) or "无候选"
    except Exception as exc:  # noqa: BLE001 —— 探测自己坏了也不能掀翻启动
        return IsolationProbe(
            detected=None,
            platform=target,
            reason=f"探测抛异常：{type(exc).__name__}: {exc}（按未实装处理）",
        )
    return IsolationProbe(
        detected=None,
        platform=target,
        reason=f"没有找到候选后端（{listed}）",
    )
