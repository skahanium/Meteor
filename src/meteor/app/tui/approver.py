"""队列式审批器：审批是异步的、非阻塞的（M7-10 / ADR-0025）。

``Approver.ask`` 协议不变；这是 ``DenyAllApprover`` / ``TerminalApprover`` 之外的第三个实现，
给需要"等回答时界面不卡住"的前端用。探路实测（M7-1 U4–U6）定下三件事，这里全部落地：

* **FIFO 排队**：并发两条 ``ask`` 时队头先答，第二条仍在等——队列天然串行，
  不依赖 ``loop.py`` 每批工具一把的审批锁；
* **等待者被取消时从队列摘掉**：``task.cancel()`` 后队列里不留僵尸请求；
* **退出时必须 ``deny_all()``**：否则等待中的 ``ask`` 永远挂着。

本模块**不依赖 Textual**：队列变化通过 ``set_listener`` 回调通知，由前端决定怎么投递
（Textual 侧用线程安全的 ``post_message``）。``approval_requested`` / ``approval_resolved``
事件与 ``waiting_approval`` 语义在 M7-11 补上。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from meteor.permission.approval import ApprovalRequest, ApprovalResponse

__all__ = ["PendingApproval", "QueueApprover"]


@dataclass
class PendingApproval:
    """一条正在等待人回答的审批请求。"""

    request: ApprovalRequest
    future: asyncio.Future[ApprovalResponse]


class QueueApprover:
    """队列式非阻塞审批器：``ask`` 入队后等待 Future，由前端回答队头或整体拒绝。"""

    def __init__(self, *, who: str = "tui") -> None:
        self._who = who
        self._pending: list[PendingApproval] = []
        self._listener: Callable[[], None] | None = None
        #: 已回答的记录 ``(tool_name, approved)``，供测试与审计查看。
        self.resolved: list[tuple[str, bool]] = []

    # -- 前端侧 -------------------------------------------------------------- #

    def set_listener(self, listener: Callable[[], None] | None) -> None:
        """登记队列变化的回调（入队 / 回答 / 清空时调用；可能从任意线程调）。"""
        self._listener = listener
        self._notify()

    def _notify(self) -> None:
        if self._listener is not None:
            self._listener()

    @property
    def pending(self) -> tuple[PendingApproval, ...]:
        """等待回答的队列（FIFO，队头最先被回答）。

        已取消的等待者不算在内：``task.cancel()`` 会同步取消它的 future，而 ``ask`` 的
        ``except`` 要等协程恢复才摘除——那之前它是"没人能回答"的僵尸。
        """
        return tuple(entry for entry in self._pending if not entry.future.done())

    # -- Approver 协议 ------------------------------------------------------- #

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        entry = PendingApproval(
            request=request, future=asyncio.get_running_loop().create_future()
        )
        self._pending.append(entry)
        self._notify()
        try:
            return await entry.future
        except asyncio.CancelledError:
            # 等的人被取消：从队列摘掉，不留僵尸请求。
            if entry in self._pending:
                self._pending.remove(entry)
                self._notify()
            raise

    # -- 回答 ---------------------------------------------------------------- #

    def resolve(
        self,
        *,
        approved: bool,
        targets: tuple[str, ...] = (),
        who: str | None = None,
    ) -> bool:
        """回答队头那一条；队列为空返回 ``False``。

        ``targets`` 只能是请求里已有目标的子集（缩小范围可以，换目标不行）：传入的目标与
        请求**毫无交集**时按拒绝收尾——绝不能产出"批准了空集"，下游会把空批准当成全量放行
        （fail-open）。队头若已取消（没人能回答），跳到下一条活的。
        """
        skipped = False
        while self._pending and self._pending[0].future.done():
            self._pending.pop(0)
            skipped = True
        if not self._pending:
            if skipped:
                self._notify()
            return False
        entry = self._pending.pop(0)
        answerer = who if who is not None else self._who
        if approved:
            requested = entry.request.targets
            chosen = tuple(item for item in (targets or requested) if item in requested)
            if targets and not chosen:
                entry.future.set_result(ApprovalResponse(approved=False, approver=answerer))
                approved = False
            else:
                entry.future.set_result(
                    ApprovalResponse(approved=True, targets=chosen, approver=answerer)
                )
        else:
            entry.future.set_result(ApprovalResponse(approved=False, approver=answerer))
        self.resolved.append((entry.request.tool_name, approved))
        self._notify()
        return True

    def deny_all(self, who: str | None = None) -> int:
        """把队列里所有等待者一律拒绝（会话关闭 / 退出时**必须**调，否则 ``ask`` 悬挂）。"""
        answerer = who if who is not None else self._who
        count = 0
        while self._pending:
            entry = self._pending.pop(0)
            if entry.future.done():
                continue  # 已取消的等待者：没人可答，不记成"已拒绝"
            entry.future.set_result(ApprovalResponse(approved=False, approver=answerer))
            self.resolved.append((entry.request.tool_name, False))
            count += 1
        if count:
            self._notify()
        return count
