"""审批接缝：``ask`` → 人 → 一次性具体值（ADR-0018 决定四）。

**审批的"回答者"可以在外部（那是人），但判断本身必须在进程内**（ADR-0006）。
所以本模块只定义协议与一个"永不等待"的默认实现；真正问人的实现放在 ``app/``
（``TerminalApprover``）——``permission/`` 不认识终端。

三条硬纪律：

* **批准的是具体值，不是规则**：批准 ``~/.config/app/foo.json`` 不等于批准整个
  ``~/.config/``。用户可以只批准其中一部分，``ApprovalResponse.targets``
  就是**用户实际批准的那几个值**；
* **只对这一次有效**：授权只进本次调用的 ``ToolContext.grants``，
  **不写回规则集、不落盘**。协议里根本没有"记住这个选择"这个选项；
* **没有回答者、回答者出错、用户取消——一律拒绝**（失败即关闭）。

**超时语义与判定分开**：判定是毫秒级计算，5 秒是给它的；人回答需要时间，
套上同一个超时会让 ``ask`` 永远走不通。所以审批**不设管道级超时**——
``Approver`` 实现可以自带超时，默认实现永不等待。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from meteor.types import AccessAction

__all__ = [
    "ApprovalRequest",
    "ApprovalResponse",
    "Approver",
    "DenyAllApprover",
]


@dataclass(frozen=True)
class ApprovalRequest:
    """一次审批请求：把"这次要碰什么"摆给人看。

    ``targets`` 必须是**规范化后的具体值**——人批的是这几个值，不是目录、
    不是规则。``reason`` 是判定器给的可读说明。
    """

    tool_name: str
    action: AccessAction
    targets: tuple[str, ...]
    reason: str
    #: 完整命令文本（``read-only`` 档位下的 ``bash`` 用）：D1 要求展示全貌，
    #: 摘要会让人无法判断这条命令是否只读。其它情况为 ``None``。
    command: str | None = None
    #: 当前档位，让审批提示能写明"只读模式下批准这个值不等于批准写"。
    mode: str | None = None


@dataclass(frozen=True)
class ApprovalResponse:
    """一次审批回答。

    ``targets`` 是**用户实际批准的具体值**——可以是请求的全部、也可以只是其中一部分。
    实现必须保证它**是请求 ``targets`` 的子集**（管道会校验，不满足即按拒绝处理）。
    """

    approved: bool
    targets: tuple[str, ...] = ()
    #: 谁答的（写进判定事件的 ``approver`` 字段，供审计）。
    approver: str | None = None


@runtime_checkable
class Approver(Protocol):
    """审批回答者接口（解耦地图 #7）。

    第二个实现已经存在（终端提问 vs 无人值守规则），所以这个接缝值得存在。
    """

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        """向回答者请求一次性批准。

        实现可以自带超时；**不得**抛出异常来表达"拒绝"——返回
        ``ApprovalResponse(approved=False)`` 即可。管道会把异常按拒绝处理，
        但那是兜底，不是约定。
        """
        ...


class DenyAllApprover:
    """默认回答者：**永不等待，一律拒绝**（失败即关闭）。

    无 TTY、``--json`` 模式、CI 一律用它——与其对着管道空转等待输入，
    不如立刻拒绝并让模型换一种做法。
    """

    name = "deny-all"

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(approved=False, targets=(), approver=self.name)
