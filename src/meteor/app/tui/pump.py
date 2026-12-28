"""事件泵：核心事件流 → Textual 消息循环（M7-10 / ADR-0025）。

核心只通过 ``EventStream`` 对外说话，TUI 不能反过来去读核心内部状态。
探路实测（M7-1 U1 / U2 / U7）定下三件事：

* 用 ``EventStream.add_listener``（同步回调），**不用** ``subscribe()`` 的 ``asyncio.Queue``
  ——后者只在事件循环线程里被安全唤醒，没有跨线程保证；
* **攒批**再 ``post_message``：1000 条 ``TextDelta`` 逐条 post 14.0 ms、攒批 1.7 ms（8.4×）；
* ``app.post_message`` 是 Textual 声明线程安全的入口：监听器可能在任何线程被调
  （模型的流式输出在工作线程里 emit），攒批后的投递必须线程安全。

**顺序与不丢**：所有事件进同一个缓冲区（FIFO），每次投递把缓冲区整体取走成一批——
每条事件恰好属于一批，批内保持原顺序，批与批之间也保持原顺序。
缓冲区满了（``max_batch`` 条）立即投递；不满的在事件循环的下一拍投递（按帧）。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable

from meteor.agent.events import EventStream
from meteor.types import AgentEvent
from textual.message import Message

__all__ = ["DEFAULT_BATCH_SIZE", "EventBatch", "EventPump"]

#: 攒批上限：流式增量按 16 条一批（探路实测的性价比拐点附近）。
DEFAULT_BATCH_SIZE = 16


class EventBatch(Message):
    """一批核心事件（顶层类 → Textual 的处理器名是 ``on_event_batch``）。

    ``epoch`` 是投递方盖的分支代数：切分支后旧泵已入队的批次据此被前端丢弃。
    """

    def __init__(self, events: tuple[AgentEvent, ...], epoch: int = 0) -> None:
        super().__init__()
        self.events = events
        self.epoch = epoch


class EventPump:
    """把 ``EventStream`` 的事件攒批后投递到 ``post``（通常是 ``app.post_message``）。

    线程安全：``_on_event`` 可能在任意线程被调；缓冲区的取放都在锁内完成，
    "调度一次投递"用 ``call_soon_threadsafe``（在事件循环线程里调它同样安全）。
    """

    def __init__(
        self,
        stream: EventStream,
        *,
        post: Callable[[EventBatch], None],
        max_batch: int = DEFAULT_BATCH_SIZE,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        if max_batch < 1:
            raise ValueError(f"max_batch 至少为 1，不能是 {max_batch}")
        self._stream = stream
        self._post = post
        self._max_batch = max_batch
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._buffer: list[AgentEvent] = []
        #: 已满但还没投递的批（跨线程 emit 时不能就地投递，见 ``_on_event`` 的顺序纪律）。
        self._queued: list[tuple[AgentEvent, ...]] = []
        self._flush_scheduled = False
        self._unsubscribe: Callable[[], None] | None = None
        #: 已投递的批次数 / 事件条数（诊断与测试用）。
        self.batches = 0
        self.events = 0

    def start(self) -> None:
        """开始订阅事件流（重复调用安全）。"""
        if self._unsubscribe is not None:
            return
        self._unsubscribe = self._stream.add_listener(self._on_event)

    def stop(self) -> None:
        """取消订阅，并把缓冲区里剩下的事件投递干净（不丢尾巴）。"""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._flush()

    def _on_event(self, event: AgentEvent) -> None:
        try:
            in_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            in_loop = False
        with self._lock:
            schedule = not self._flush_scheduled
            self._flush_scheduled = True
            self._buffer.append(event)
            batch: tuple[AgentEvent, ...] | None = None
            if len(self._buffer) >= self._max_batch:
                batch = tuple(self._buffer)
                self._buffer.clear()
                if not in_loop or self._queued:
                    # 跨线程的满批**不能就地投递**：``post_message`` 在循环线程外是"延迟入队"
                    # （call_soon_threadsafe），而先前排好的 ``_flush`` 会先跑——它投递的尾巴
                    # 反而排到前面（实测 32..39, 0..15, 16..31）。排进有序队列交给事件循环按序
                    # 送出；循环线程里有排队批次时同样排队，保证先到先送。
                    self._queued.append(batch)
                    batch = None
        if schedule:
            try:
                self._loop.call_soon_threadsafe(self._flush)
            except RuntimeError:
                # 事件循环已经关闭：stop() 会把剩余事件投递干净。
                pass
        if batch is not None:
            self._deliver(batch)

    def _flush(self) -> None:
        with self._lock:
            self._flush_scheduled = False
            queued = self._queued
            self._queued = []
            tail = tuple(self._buffer)
            self._buffer.clear()
        for batch in queued:
            self._deliver(batch)
        if tail:
            self._deliver(tail)

    def _deliver(self, batch: tuple[AgentEvent, ...]) -> None:
        self.batches += 1
        self.events += len(batch)
        self._post(EventBatch(batch))
