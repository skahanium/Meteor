"""macOS Seatbelt 提供者与 profile 渲染（M6-3 / ADR-0022）。

profile 的形状**不是设计出来的，是 M6-1 实测出来的**（见
ADR-0022 与 docs/10-concepts/08-os-sandbox.md），三条否定性发现决定了它：

1. **读必须全局放行**——只放行若干 subpath 时连 ``/bin/echo`` 都会 abort（exit -6），
   二分 10 个候选根目录都定位不出缺的是哪个路径。所以读用 ``(allow file-read*)``，
   宪法层用**显式 deny** 覆盖；
2. **subpath 按解析后的真实路径匹配**——``/tmp`` 必须写成 ``/private/tmp``。
   所以每个根在渲染前都 ``normalize()``（``policy_for`` 已经做了）；
3. **必须放行 ``process-fork`` 与 ``/dev/null`` 写**——少了 fork，
   连 ``echo a | tr`` 都失败，"边界内零打扰"就崩了。

**网络**：Seatbelt 的过滤器只认 ``*`` 与 ``localhost``——具体主机名或 IP 会被
profile 解析直接拒绝。所以"批准某个远端主机"只能落成"放行全部出站"，比批准的具体值粗。
``classify_hosts`` 把这件事显式化。``localhost`` 本身比"回环"宽：M6-5 实测它放行
本机**所有网卡**上的地址（回环 + LAN IP），远端主机仍然拒绝。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from meteor.sandbox.base import SandboxLevel
from meteor.sandbox.detect import SANDBOX_EXEC
from meteor.sandbox.policy import classify_hosts
from meteor.types import SandboxPolicy

__all__ = ["SeatbeltProvider", "render_profile"]

#: profile 里固定放行的两样东西（M6-1 实测必需）。
#: ``/dev/null`` 写不是"真的写"——多数命令需要它（``cmd > /dev/null``），
#: 不放行会让边界内的正常命令失败。
_FIXED_ALLOWS = (
    "(allow process-exec)",
    "(allow process-fork)",
    "(allow file-read*)",
    '(allow file-write* (literal "/dev/null"))',
)


def _subpath(path: Path) -> str:
    return f'(subpath "{path}")'


def render_profile(policy: SandboxPolicy) -> str:
    """把策略渲染成 Seatbelt profile 文本（**纯函数**，便于单测与快照比对）。

    形状：``(version 1)`` → ``(deny default)`` → 固定放行 → 可写根 → 宪法层 deny → 网络。

    **顺序是防御性的默认，不是正确性要求**：M6-4 复检时实测过，deny 写在 allow
    之前与之后**都拦得住**（Seatbelt 的 deny 与位置无关）。
    仍然后写 deny，是因为"后写的覆盖先写的"是读 profile 的人最自然的预期，
    也与 M6-1 抄下来的最小 profile 形状一致——但**不要**把它当成"反了就漏"。

    ``policy.readable_roots`` **不参与渲染**——读只能全局放行（见模块文档第 1 条）。
    它留在策略里给能做读白名单的后端用；Seatbelt 渲染器不消费它，
    这意味着**第 2 级不限制读范围，只 deny 宪法层**。
    """
    lines = ["(version 1)", "(deny default)", *_FIXED_ALLOWS]

    # 可写根先写、宪法层 deny 后写：实测两种顺序都拦得住，这是防御性默认。
    for root in policy.writable_roots:
        lines.append(f"(allow file-write* {_subpath(root)})")

    for root in policy.denied_roots:
        lines.append(f"(deny file-read* {_subpath(root)})")
        lines.append(f"(deny file-write* {_subpath(root)})")

    if policy.allow_process_exec is False:
        # 显式关掉执行能力（当前没有档位这么做，留给未来的"只读探查"类策略）。
        lines = [line for line in lines if line != "(allow process-exec)"]
        lines = [line for line in lines if line != "(allow process-fork)"]

    need_local, need_all = classify_hosts(policy.allowed_hosts)
    if need_all:
        # 只能放行全部出站——比批准的具体值粗，describe() 会说明。
        lines.append("(allow network-outbound)")
    elif need_local:
        # ``localhost`` 在 Seatbelt 里指"本机所有网卡上的地址"（M6-5 实测：
        # 回环与本机 LAN IP 都放行，远端主机仍然拒绝），不只是 127.0.0.1。
        lines.append('(allow network-outbound (remote ip "localhost:*"))')

    return "\n".join(lines) + "\n"


class SeatbeltProvider:
    """第 2 级：把 argv 包进 ``sandbox-exec``。

    构造时拿到可执行文件路径（探测已确认它可用）；``wrap()`` 只负责拼参数，
    **不做任何路径判定**——判定在管道里，策略在 ``policy.py``。
    """

    def __init__(self, executable: Path | None = None) -> None:
        self._executable = executable if executable is not None else SANDBOX_EXEC

    @property
    def name(self) -> str:
        return "seatbelt"

    @property
    def level(self) -> SandboxLevel:
        return 2

    def available(self) -> bool:
        return self._executable.exists()

    def wrap(self, argv: Sequence[str], *, policy: SandboxPolicy) -> tuple[str, ...]:
        return (
            str(self._executable),
            "-p",
            render_profile(policy),
            "--",
            *argv,
        )

    def describe(self) -> str:
        return f"macOS Seatbelt（{self._executable}）已生效"
