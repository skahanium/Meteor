"""沙箱状态：探测结论 + **实际生效**的提供者（M6-2 骨架 / M6-3 接线 / M7-14 第 3 级接口）。

**横幅与日志报告的是 ``level``，不是探测结果**——这是 ADR-0007 代价第三条的核心：
"以为有沙箱其实没有"比"明确知道没有"危险得多。

M6-3 起 ``resolve_sandbox`` 真的按探测结论选提供者：探测通过就用
``SeatbeltProvider``（第 2 级），否则退回 ``NullSandboxProvider``（第 1 级）。
**降级不是错误**——会话照常进行，只是横幅与 ``SandboxDegradedEvent`` 要如实说明。

M7-14 起多一层**第 3 级（隔离环境）**：接口在 ``sandbox/isolation.py``，本阶段未实装。
降级链是 **3 → 2 → 1**：只有调用方**要求**第 3 级（``require_isolation=True``）而拿不到时
才算降级并留痕；默认会话不要求隔离环境，行为与 M6 完全一致（不凭空多记事件）。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.sandbox.base import NullSandboxProvider, SandboxLevel, SandboxProvider
from meteor.types import SandboxPolicy
from meteor.sandbox.detect import SandboxProbe, probe_sandbox
from meteor.sandbox.isolation import IsolationProbe, IsolationProvider, probe_isolation
from meteor.sandbox.seatbelt import SeatbeltProvider

__all__ = ["SandboxStatus", "coerce_level", "resolve_sandbox"]

#: 防御性文案：``resolve_sandbox`` 不会造出"探测可用却第 1 级"的状态，
#: 但 ``SandboxStatus`` 是公开构造的——有人显式塞一个降级提供者进来时，
#: ``reason`` 仍然不能把探测结论当成生效级别来说。
_PROBE_AVAILABLE_BUT_DOWNGRADED = (
    "探测到 Seatbelt 可用，但本次会话显式指定了第 1 级提供者（未启用操作系统沙箱）"
)


def _describe(provider: SandboxProvider) -> str:
    """提供者的自述——**它自己坏了也不能掀翻启动**（横幅与事件都读这一句）。"""
    try:
        return provider.describe()
    except Exception as exc:  # noqa: BLE001 —— 自述失败只影响文案，不影响会话
        return f"{getattr(provider, 'name', '未知提供者')}（自述失败：{type(exc).__name__}: {exc}）"


def coerce_level(value: Any) -> SandboxLevel:
    """把提供者自报的 ``level`` 规范成 ``1 / 2 / 3``；拿不准的一律按第 1 级。

    横幅、判定（``readonly_enforced``）与降级判断都读这个值——三处各算各的就会出现
    "横幅说第 3 级生效、判定却按第 1 级放行"的分裂；字符串 ``"3"`` 也不该让启动崩掉。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2, 3):
        return 1
    return value


def _passes_self_check(provider: IsolationProvider) -> bool:
    """第 3 级提供者必须**证明**它真的隔离：在它 wrap 出来的进程里写一个文件，必须写不成。

    ``available()`` 与 ``level`` 都是提供者的自述——一个什么都不包、只把 ``level``
    报成 3 的提供者，会让只读档位"由操作系统强制"的判定成立、横幅写"隔离环境生效"，
    而实际上什么都没拦（Seatbelt 在 ``detect.py`` 里有同款启动自检）。提供者可以用
    ``self_check()`` 自己证明；没有这个方法就跑一次通用探测。
    """
    checker = getattr(provider, "self_check", None)
    if callable(checker):
        return bool(checker())
    with tempfile.TemporaryDirectory(prefix="meteor-isolation-check-") as temp_dir:
        probe = Path(temp_dir) / "probe"
        argv = provider.wrap(
            [sys.executable, "-c", f"open({str(probe)!r}, 'w').write('x')"],
            policy=SandboxPolicy(),
        )
        try:
            subprocess.run(list(argv), timeout=5, capture_output=True, check=False)
        except Exception:  # noqa: BLE001 —— 探测失败按"未通过"处理
            return False
        return not probe.exists()


def _isolation_usable(provider: IsolationProvider) -> bool:
    """注入的第 3 级提供者现在能不能用——**它自己坏了也不能掀翻启动**。"""
    try:
        return (
            bool(provider.available())
            and coerce_level(provider.level) == 3
            and _passes_self_check(provider)
        )
    except Exception:  # noqa: BLE001 —— 提供者自检失败按不可用处理（降级不是错误）
        return False


@dataclass(frozen=True)
class SandboxStatus:
    """一次会话生效的沙箱状态。

    ``provider`` 决定**实际生效**的级别；``probe`` 只解释"为什么是这个级别"。
    两者分开是因为探测结论与生效级别可以不一致（探测可用但显式降级）。

    ``isolation`` 是第 3 级的探测结论（``None`` = 没探测过，老调用方直接构造时就是
    这样）；``require_isolation`` 说明本次会话是否**要求**隔离环境——要求而拿不到
    就是降级，要留痕。
    """

    provider: SandboxProvider
    probe: SandboxProbe
    isolation: IsolationProbe | None = None
    require_isolation: bool = False

    @property
    def level(self) -> SandboxLevel:
        """实际生效的级别（规范化过：只会是 1 / 2 / 3）。"""
        return coerce_level(self.provider.level)

    @property
    def reason(self) -> str:
        """为什么是当前级别（人可读，进横幅与 ``SandboxDegradedEvent``）。"""
        if self.provider.level >= 2:
            return _describe(self.provider)
        if not self.probe.available:
            return self.probe.reason
        return _PROBE_AVAILABLE_BUT_DOWNGRADED

    @property
    def isolation_note(self) -> str:
        """第 3 级的如实说明（横幅用）——**没有隔离环境就必须说清楚**。

        级别不到 3 时**一律**写明"尚未实装"，再附上探测原因：即使调用方注入的探测
        结论没提"未实装"，横幅也不能让人以为存在隔离环境。
        """
        if self.provider.level >= 3:
            return f"第 3 级（隔离环境）：{self.reason}"
        reason = "未探测" if self.isolation is None else self.isolation.reason
        return f"第 3 级（隔离环境）：尚未实装——本次会话没有隔离环境（{reason}）"

    @property
    def degraded(self) -> bool:
        """是否降级：没有操作系统强制（第 1 级），或**要求**第 3 级而拿不到。

        默认会话不要求隔离环境，所以"第 3 级未实装"本身不算降级——
        记了就是谎报（M6 的 ``test_no_degraded_event_when_level_two`` 守的就是这条）。
        """
        if self.provider.level < 2:
            return True
        return self.require_isolation and self.provider.level < 3

    @property
    def degradation_reason(self) -> str:
        """降级原因（进 ``SandboxDegradedEvent``）。

        要求第 3 级而拿不到时**两条都要说**：第 3 级为什么没生效 + 实际生效的是什么
        （只报其中一条，审计就看不出"要求过隔离环境"）。
        """
        if self.require_isolation and self.provider.level < 3:
            return f"{self.isolation_note}；实际生效：{self.reason}"
        return self.reason


def resolve_sandbox(
    *,
    probe: SandboxProbe | None = None,
    isolation: IsolationProbe | None = None,
    isolation_provider: IsolationProvider | None = None,
    require_isolation: bool = False,
) -> SandboxStatus:
    """探测本机能力并选出**实际生效**的提供者（降级链 3 → 2 → 1）。

    * 有可用的第 3 级提供者（``isolation_provider``，本阶段没有实装，接口先立住）→ 第 3 级；
    * 否则探测通过 → ``SeatbeltProvider``（第 2 级）；
    * 任何不可用 → ``NullSandboxProvider``（第 1 级）。

    探测自己抛异常也只会得到"不可用"，不会掀翻启动（见 ``detect.py`` / ``isolation.py``）。

    Args:
        probe: 注入第 2 级探测结论（测试用）；``None`` 时真的探测一次。
        isolation: 注入第 3 级探测结论（测试用）；``None`` 时真的探测一次——
            **只用于如实报告**，不影响选谁（没有实装就不会被选中）。
        isolation_provider: 注入一个第 3 级提供者（未来实装 / 测试用）；不可用时照常降级。
        require_isolation: 本次会话是否**要求**隔离环境；要求而拿不到会记降级事件。
    """
    result = probe_sandbox() if probe is None else probe
    if isolation is not None:
        iso = isolation
    elif isolation_provider is not None:
        # 已注入提供者：不必再扫候选后端（级别 ≥ 3 时探测结论也用不上）。
        iso = IsolationProbe(
            detected=None,
            platform=result.platform,
            reason="已注入第 3 级提供者（未探测候选后端）",
        )
    else:
        iso = probe_isolation()
    provider: SandboxProvider
    if isolation_provider is not None and _isolation_usable(isolation_provider):
        provider = isolation_provider
    elif result.available:
        provider = SeatbeltProvider(result.executable)
    else:
        provider = NullSandboxProvider()
    return SandboxStatus(
        provider=provider,
        probe=result,
        isolation=iso,
        require_isolation=require_isolation,
    )
