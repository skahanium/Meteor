"""沙箱提供者接缝（ADR-0007 第 2 级 / ADR-0022）。

这一层只回答两件事：**有没有沙箱**（能力探测）与**怎么把 argv 包起来**
（``SandboxProvider.wrap``）。它**不回答"规则从哪来"**——那是 ``policy.py``（M6-3），
由判定结论 + ``Boundary`` 生成；也**不回答"profile 怎么渲染"**——那是 ``seatbelt.py``（M6-3）。

**为什么现在就加接口**（解耦地图的判断标准是"我加的这层间接，换来了什么"）：
沙箱后端是**已经确定会变的维度**——ADR-0007 已定"macOS Seatbelt 先行，
Linux Landlock / bubblewrap 与 Windows 受限令牌留作后续扩展"。
所以接口不是为"以后可能会用到"预留的空壳。

**依赖方向**：本包只依赖 ``types`` / ``cancel`` / ``permission``
（``permission`` 本身只依赖 ``types``，方向仍然向下），不导入 ``agent`` / ``tools`` /
``model`` / ``context`` / ``app``——架构守卫会抓。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol, runtime_checkable

from meteor.types import SandboxPolicy

__all__ = ["NullSandboxProvider", "SandboxLevel", "SandboxProvider"]

#: 拦截级别（ADR-0007 的"谁来强制"）。
#: 1 = 收窄 + 判定，没有操作系统强制；2 = 操作系统沙箱生效；
#: 3 = **隔离环境**（容器 / 微虚拟机）——接口已留（``sandbox/isolation.py``），
#:     本阶段**未实装**：探测到候选后端也只如实报告、不启用（ADR-0007 的"留接口，不自己实现"）。
SandboxLevel = Literal[1, 2, 3]


@runtime_checkable
class SandboxProvider(Protocol):
    """把一条命令包进（或不包进）操作系统沙箱的接缝。

    ``level`` 说的是**实际生效**的级别，不是"想要"的级别——
    降级路径返回的就是 ``level == 1`` 的提供者。
    """

    @property
    def name(self) -> str:
        """提供者名字（给人看，也进横幅）。"""
        ...

    @property
    def level(self) -> SandboxLevel:
        """实际生效的拦截级别。"""
        ...

    def available(self) -> bool:
        """这个提供者现在能不能用。

        ``NullSandboxProvider`` 恒为 ``True``（它没有"不可用"这回事，
        它**就是**降级路径）；Seatbelt 提供者按探测结论回答。
        """
        ...

    def wrap(self, argv: Sequence[str], *, policy: SandboxPolicy) -> tuple[str, ...]:
        """返回真正交给 ``create_subprocess_exec`` 的参数序列。

        第 1 级原样返回；第 2 级在前面套一层沙箱可执行文件与 profile。
        **调用方不需要知道是哪种**——它只管把拿到的序列交出去。
        """
        ...

    def describe(self) -> str:
        """一句话说明当前生效的是什么（进横幅，必须诚实）。"""
        ...


class NullSandboxProvider:
    """第 1 级：不做任何操作系统限制，原样返回 argv。

    **它不是"什么都没做"的占位符，而是降级路径的正式实现**——
    非 macOS、找不到 ``sandbox-exec``、探测自检失败时用的就是它。
    ADR-0007 的代价第三条点名的失败模式是"以为有沙箱其实没有"，
    所以它的 ``describe()`` 必须把这件事说清楚。
    """

    @property
    def name(self) -> str:
        return "none"

    @property
    def level(self) -> SandboxLevel:
        return 1

    def available(self) -> bool:
        return True

    def wrap(self, argv: Sequence[str], *, policy: SandboxPolicy) -> tuple[str, ...]:
        # policy 在第 1 级不生效——收窄（child_env 白名单）与判定仍然照常工作，
        # 沙箱只是"没有这一层"。刻意不在这里校验 policy：它属于第 2 级的契约。
        del policy
        return tuple(argv)

    def describe(self) -> str:
        return (
            "第 1 级（收窄 + 判定）——没有操作系统沙箱："
            "子进程仍以你的身份运行，能读 ~/.ssh 等文件"
        )
