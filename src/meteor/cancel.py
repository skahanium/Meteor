"""树形协作取消原语（CancelToken）。

取消不是一个布尔标志，而是一棵随智能体树与工具任务向下传播的树（ADR-0004）：

* **父取消 → 自动级联到所有后代**：按一次 Ctrl-C 取消根智能体，正在运行的模型流、
  bash 子进程、以及（M7）所有子智能体都会同时收到取消信号；
* **子取消 → 不影响父节点**：单个工具超时或某个子智能体被取消，不会波及父智能体；
* **幂等**：重复调用 ``cancel()`` 保留最初的取消原因，不会重复触发回调；
* **跨线程唤醒**：即使 ``cancel()`` 在工作线程中调用，也能安全唤醒事件循环里的 ``wait()``；
* **无内存泄漏**：父节点通过 ``WeakSet`` 追踪子节点，短命的子令牌结束即自动回收。

这里使用专用的 ``CancelError(Exception)``，而不是直接抛 ``asyncio.CancelledError``，
避免把业务层的协作取消和 ``asyncio.Task`` 内部的协程取消状态混为一谈。
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Callable

__all__ = ["CancelError", "CancelToken"]


class CancelError(Exception):
    """操作已被 CancelToken 取消。"""

    def __init__(self, reason: str = "cancelled") -> None:
        super().__init__(reason)
        self.reason = reason


class CancelToken:
    """可向下级联、可异步等待的协作取消令牌。"""

    def __init__(self) -> None:
        self._cancelled = False
        self._reason: str | None = None
        self._event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._children: weakref.WeakSet[CancelToken] = weakref.WeakSet()
        self._callbacks: list[Callable[[str], None]] = []

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def _signal_event(self) -> None:
        if self._event is None:
            return
        if self._loop is not None and not self._loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                self._event.set()
            else:
                self._loop.call_soon_threadsafe(self._event.set)
        else:
            self._event.set()

    def cancel(self, reason: str = "cancelled") -> bool:
        """触发取消并级联到所有子节点。

        Returns:
            ``True`` 表示本次调用实际触发了取消；若此前已取消则返回 ``False``。
        """
        if self._cancelled:
            return False

        normalized = reason or "cancelled"
        self._cancelled = True
        self._reason = normalized
        self._signal_event()

        # 先把取消信号级联到所有活着的子节点，再执行本节点的回调；
        # 任意子节点或回调抛异常都不能阻断其余节点和回调收到取消信号。
        first_error: Exception | None = None
        children = list(self._children)
        self._children.clear()
        for child in children:
            try:
                child.cancel(normalized)
            except Exception as exc:
                if first_error is None:
                    first_error = exc

        callbacks = self._callbacks
        self._callbacks = []
        for callback in callbacks:
            try:
                callback(normalized)
            except Exception as exc:
                if first_error is None:
                    first_error = exc

        if first_error is not None:
            raise first_error
        return True

    def escalate(self, reason: str) -> bool:
        """在已取消后更新取消原因（供二次 Ctrl-C 强制中断等升级场景使用）。

        **不重新触发回调**：回调已在第一次取消时收到通知；这里只替换原因，让
        随后捕获到 ``asyncio.CancelledError`` 的循环把更明确的原因写进事件。
        未取消时返回 ``False``（升级之前必须先正常取消）。
        """
        if not self._cancelled:
            return False
        if reason:
            self._reason = reason
        return True

    def child(self) -> CancelToken:
        """派生一个子令牌：父取消时子自动取消；子取消不影响父。"""
        token = CancelToken()
        if self._cancelled:
            token.cancel(self._reason or "cancelled")
        else:
            self._children.add(token)
        return token

    def on_cancel(self, callback: Callable[[str], None]) -> Callable[[], None]:
        """注册取消回调；返回一个用于反注册的无参函数。

        若令牌已经处于取消状态，回调会立即被同步调用一次。
        """
        if self._cancelled:
            callback(self._reason or "cancelled")
            return _noop

        self._callbacks.append(callback)

        def unsubscribe() -> None:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    async def wait(self) -> str:
        """异步等待直到令牌被取消，返回取消原因。"""
        if self._cancelled:
            return self._reason or "cancelled"
        if self._event is None:
            self._loop = asyncio.get_running_loop()
            self._event = asyncio.Event()
        await self._event.wait()
        return self._reason or "cancelled"

    def raise_if_cancelled(self) -> None:
        """若已取消则抛出 ``CancelError``。"""
        if self._cancelled:
            raise CancelError(self._reason or "cancelled")


def _noop() -> None:
    return None
