"""终端审批实现（ADR-0018 决定四）。

**放在 ``app/`` 而不是 ``permission/``**：``permission/`` 只定义协议、不认识终端；
架构守卫会拦住反向依赖。

三条纪律：

* **只展示规范化后的具体值**与工具名——不展示模型给的理由全文。
  提示注入最爱把"批准"伪装成模型输出，人要判断的是"这几个路径/主机能不能碰"；
* **选项只有"批准这一次 / 拒绝"，没有"记住"**。一次误点不该永久开一个口子；
* **等待必须监听取消**：Ctrl-C 走 ``ctx.cancel``，审批等待不能自己 ``await input()``
  挡在外面——否则取消传不进来，循环会留下悬空 ``tool_call_id``。

所有动态文本经 ``rich.markup.escape``（既有约定）。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from rich.console import Console
from rich.markup import escape as escape_markup

from meteor.cancel import CancelError, CancelToken
from meteor.permission.approval import ApprovalRequest, ApprovalResponse

__all__ = ["TerminalApprover"]

#: 只读档位下必须写明的提醒（D1）：批准一个值不等于批准写。
_READ_ONLY_NOTE = "只读模式下批准这个值不等于批准写——写原语仍会被拒绝。"
#: 没有具体值、但有完整命令时（read-only 下的 bash）：批准的是**这条命令**。
_COMMAND_NOTE = "批准的是上面这条命令本身——请确认它确实只读。"


class TerminalApprover:
    """在终端里问人，一次批准只对这一次有效。"""

    name = "terminal"

    def __init__(
        self,
        *,
        console: Console | None = None,
        cancel: CancelToken | None = None,
        session: Any | None = None,
    ) -> None:
        self._console = console if console is not None else Console()
        self._cancel = cancel
        self._session = session

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        """向人请求一次性批准；被取消则抛 ``CancelError``（由管道按拒绝收尾）。"""
        self._render(request)
        answer = await self._read_answer()
        if answer in ("y", "yes", "是", "批准"):
            return ApprovalResponse(
                approved=True, targets=request.targets, approver=self.name
            )
        return ApprovalResponse(approved=False, targets=(), approver=self.name)

    # -- 内部 -------------------------------------------------------------- #

    def _render(self, request: ApprovalRequest) -> None:
        """把请求摆给人看：工具名、动作、**具体值**、档位提醒。"""
        c = self._console
        c.print()
        c.print("[bold yellow]需要一次性批准[/bold yellow]（仅本次有效，不会记住）")
        tool_label = escape_markup(request.tool_name)
        action_label = escape_markup(request.action)
        c.print(f"  工具：[cyan]{tool_label}[/cyan]　动作：[cyan]{action_label}[/cyan]")
        if request.command:
            # D1：只读档位下必须展示完整命令——摘要会让人无法判断它是否只读。
            c.print(f"  完整命令：[dim]{escape_markup(request.command)}[/dim]")
        for target in request.targets:
            c.print(f"  具体值：[bold]{escape_markup(target)}[/bold]")
        if not request.targets:
            if request.command:
                # 有命令但没有具体值：批准的是这条命令，不是某个路径。
                c.print("  具体值：[dim]（未申请任何越界路径或主机）[/dim]")
                c.print(f"  [bold yellow]{_COMMAND_NOTE}[/bold yellow]")
            else:
                c.print("  具体值：[dim]（无——这次操作不碰具体路径或主机）[/dim]")
        if request.mode == "read-only" and request.targets:
            c.print(f"  [dim]{_READ_ONLY_NOTE}[/dim]")
        c.print("[dim]  输入 y 批准这一次，其它任何输入都是拒绝。[/dim]")

    async def _read_answer(self) -> str:
        """读一行回答，同时监听取消——取消优先，立刻抛 ``CancelError``。"""
        if self._cancel is not None and self._cancel.is_cancelled:
            raise CancelError(self._cancel.reason or "cancelled")

        prompt_task = asyncio.ensure_future(self._prompt())
        if self._cancel is None:
            return (await prompt_task).strip().lower()

        cancel_task = asyncio.ensure_future(self._cancel.wait())
        try:
            done, _pending = await asyncio.wait(
                {prompt_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task in done:
                prompt_task.cancel()
                await _silence(prompt_task)
                raise CancelError(cancel_task.result() or "cancelled")
            return (await prompt_task).strip().lower()
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
                await _silence(cancel_task)
            if not prompt_task.done():
                # 等待者被取消（例如二次 Ctrl-C 打穿 _ask_approver）时，不能把输入任务
                # 留在后台继续等人回答——否则下一轮会冒出上一个提示。
                prompt_task.cancel()
                await _silence(prompt_task)

    async def _prompt(self) -> str:
        if self._session is not None:
            return await self._session.prompt_async("批准这一次？[y/N] ")
        # ``input()`` 跑在**独立的守护线程**上，而不是默认执行器：取消之后那个线程仍会
        # 阻塞在 ``input()`` 里等人回车，而 ``asyncio.run`` 退出时会等默认执行器的线程
        # 全部结束——``meteor -p`` 在审批提示上按 Ctrl-C 就会"已取消"却一直不退出，
        # 直到人再按一次回车。守护线程不参与退出等待，进程可以立刻结束。
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()

        def _read() -> None:
            try:
                answer = input("批准这一次？[y/N] ")
            except BaseException as exc:  # noqa: BLE001 - EOF / 流关闭都当作"没有回答"
                if not future.done():
                    loop.call_soon_threadsafe(_fail, exc)
                return
            if not future.done():
                loop.call_soon_threadsafe(_resolve, answer)

        def _resolve(answer: str) -> None:
            if not future.done():
                future.set_result(answer)

        def _fail(exc: BaseException) -> None:
            if not future.done():
                future.set_exception(exc)

        threading.Thread(target=_read, name="meteor-approval-prompt", daemon=True).start()
        return await future


async def _silence(task: asyncio.Task[Any]) -> None:
    """回收一个已取消的任务，不让它的异常冒出来。"""
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
