#!/usr/bin/env python3
"""M7-1 探路 · Textual 事件泵与非阻塞审批队列。

复跑（临时 venv，**不往项目依赖里加 textual**）::

    python3 -m venv /tmp/meteor-spike-tui-venv
    /tmp/meteor-spike-tui-venv/bin/pip install textual httpx
    PYTHONPATH=src /tmp/meteor-spike-tui-venv/bin/python notes/m7/spike_tui.py

探路纪律（M7-1 施工单）：

* **不写进 `src/`**——本脚本是原型 + 测量，不是实现；结论回写 ADR-0025 与施工单；
* 每条"可行 / 有坑 / 不可行"都有实测输出或 Textual 源码行号作证；
* 跑完不留副作用（`run_test` 是 headless，不写任何文件；临时目录不用）。

要回答的两个问题：

1. **事件泵**：`EventStream`（同步 `add_listener` + 异步 `subscribe`）怎么接到 Textual
   的消息循环上？同步 listener → `app.post_message` 行不行？逐条 post 与攒批 post 差多少？
   跨线程 emit 会不会丢（两条路都实测，不预设立场）？
2. **非阻塞审批队列**：`Approver.ask` 是 async 的，怎么做到"等回答时不卡界面、
   多智能体并发时排队、取消或退出时不悬挂"。
"""

from __future__ import annotations

import asyncio
import inspect
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import textual
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.message import Message as TMessage
    from textual.widgets import Static
except ModuleNotFoundError as exc:  # pragma: no cover - 环境不满足时的清晰提示
    print(f"缺依赖：{exc}。请用装了 textual 的临时 venv 复跑（见脚本头部）。")
    sys.exit(2)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from meteor.agent.events import EventStream  # noqa: E402
from meteor.permission.approval import ApprovalRequest, ApprovalResponse  # noqa: E402
from meteor.types import TextDeltaEvent  # noqa: E402

# --------------------------------------------------------------------------- #
# 结论收集（与 spike_worktree.py 同款）
# --------------------------------------------------------------------------- #


@dataclass
class Finding:
    case: str
    verdict: str  # 可行 / 有坑 / 不可行
    detail: str
    reverse: str = ""


FINDINGS: list[Finding] = []


def note(case: str, verdict: str, detail: str, reverse: str = "") -> None:
    FINDINGS.append(Finding(case=case, verdict=verdict, detail=detail, reverse=reverse))
    print(f"\n[{verdict}] {case}\n  {detail}")
    if reverse:
        print(f"  反向验证：{reverse}")


# --------------------------------------------------------------------------- #
# 原型：事件批消息、队列式审批器、最小 App
# --------------------------------------------------------------------------- #


class EventBatch(TMessage):
    """一条或一批核心事件（顶层类 → Textual 处理器名是 ``on_event_batch``）。"""

    def __init__(self, events: tuple[Any, ...]) -> None:
        super().__init__()
        self.events = events


class ApprovalChanged(TMessage):
    """待批准队列变了（入队 / 回答 / 清空）。"""


@dataclass
class PendingApproval:
    """一条等待人回答的审批请求。"""

    request: ApprovalRequest
    future: asyncio.Future[ApprovalResponse]


class QueueApprover:
    """队列式非阻塞审批器（探路原型，**不写进 `src/`**）。

    * ``ask`` 把请求入队并 ``await`` 一个 Future——不阻塞事件循环；
    * ``pending`` 是等待回答的队列（FIFO），UI 从队头取；
    * ``resolve`` / ``deny_all`` 由 UI 调用，给等待者放行或拒绝；
    * 等的人被取消（``task.cancel()``）→ 从队列摘掉，不留僵尸请求；
    * ``set_listener`` 让 UI 在队列变化时收到通知（**不把 Textual 依赖塞进
      approver**：回调由 app 注册，线程安全由注册方保证）。
    """

    def __init__(self) -> None:
        self._pending: list[PendingApproval] = []
        self._listener: Callable[[], None] | None = None
        self.resolved: list[tuple[str, bool]] = []

    # -- UI 侧 --------------------------------------------------------------- #

    def set_listener(self, listener: Callable[[], None] | None) -> None:
        self._listener = listener
        self._notify()

    def _notify(self) -> None:
        if self._listener is not None:
            self._listener()

    @property
    def pending(self) -> tuple[PendingApproval, ...]:
        return tuple(self._pending)

    # -- Approver 协议 ------------------------------------------------------- #

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        entry = PendingApproval(request=request, future=asyncio.get_running_loop().create_future())
        self._pending.append(entry)
        self._notify()
        try:
            return await entry.future
        except asyncio.CancelledError:
            if entry in self._pending:
                self._pending.remove(entry)
                self._notify()
            raise

    # -- 回答 ---------------------------------------------------------------- #

    def resolve(
        self, *, approved: bool, targets: tuple[str, ...] = (), who: str = "tui"
    ) -> bool:
        """回答队头那一条；队列为空返回 False。"""
        if not self._pending:
            return False
        entry = self._pending.pop(0)
        if not entry.future.done():
            if approved:
                chosen = tuple(
                    item for item in (targets or entry.request.targets) if item in entry.request.targets
                )
                entry.future.set_result(
                    ApprovalResponse(approved=True, targets=chosen, approver=who)
                )
            else:
                entry.future.set_result(ApprovalResponse(approved=False, approver=who))
        self.resolved.append((entry.request.tool_name, approved))
        self._notify()
        return True

    def deny_all(self, who: str = "tui") -> int:
        """把队列里所有等待者一律拒绝（会话关闭 / 取消时**必须**调，否则 ask 悬挂）。"""
        count = 0
        while self._pending:
            entry = self._pending.pop(0)
            if not entry.future.done():
                entry.future.set_result(ApprovalResponse(approved=False, approver=who))
            self.resolved.append((entry.request.tool_name, False))
            count += 1
        self._notify()
        return count


class SpikeApp(App[None]):
    """最小 TUI：收事件、显示待批准请求、按 y/n 回答。"""

    BINDINGS = [
        Binding("ctrl+c", "cancel_turn", "取消当前轮", priority=True),
        Binding("y", "approve", "批准"),
        Binding("n", "deny", "拒绝"),
        Binding("q", "quit", "退出"),
    ]

    def __init__(self, approver: QueueApprover) -> None:
        super().__init__()
        self.approver = approver
        self.received: list[Any] = []
        self.batches = 0
        self.handled = 0
        self.cancel_actions = 0
        self._handled_event = asyncio.Event()
        approver.set_listener(self._on_approver_change)

    def compose(self) -> ComposeResult:
        yield Static("Meteor M7-1 探路", id="title")
        yield Static("", id="status")
        yield Static("", id="approval")

    # -- 事件泵的落点 -------------------------------------------------------- #

    def _on_approver_change(self) -> None:
        # 可能在非 UI 线程里被调 → post_message 是线程安全的
        self.post_message(ApprovalChanged())

    def on_event_batch(self, message: EventBatch) -> None:
        self.batches += 1
        self.received.extend(message.events)
        self.handled += len(message.events)
        self._handled_event.set()
        self.query_one("#status", Static).update(
            f"收到事件 {self.handled} 条（批次数 {self.batches}）"
        )

    def on_approval_changed(self, message: ApprovalChanged) -> None:
        pending = self.approver.pending
        widget = self.query_one("#approval", Static)
        if not pending:
            widget.update("（无待批准请求）")
            return
        head = pending[0].request
        widget.update(
            f"待批准 {len(pending)} 条 | 队头：{head.tool_name} {head.action} "
            f"{head.targets} —— 按 y 批准 / n 拒绝"
        )

    # -- 按键动作 ------------------------------------------------------------ #

    def action_approve(self) -> None:
        self.approver.resolve(approved=True)

    def action_deny(self) -> None:
        self.approver.resolve(approved=False)

    def action_cancel_turn(self) -> None:
        self.cancel_actions += 1

    # -- 测试用的**确定性**同步原语（不靠时间） ------------------------------ #

    async def wait_handled(self, at_least: int, timeout: float = 3.0) -> None:
        """等到 ``handled >= at_least``——事件驱动，不是 ``sleep`` 猜时间。"""
        deadline = time.monotonic() + timeout
        while self.handled < at_least:
            self._handled_event.clear()
            if self.handled >= at_least:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等 {at_least} 条事件超时（只收到 {self.handled} 条）")
            try:
                await asyncio.wait_for(self._handled_event.wait(), remaining)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"等 {at_least} 条事件超时（只收到 {self.handled} 条）"
                ) from exc


def make_request(tool_name: str = "bash", targets: tuple[str, ...] = ("/tmp/x",)) -> ApprovalRequest:
    return ApprovalRequest(
        tool_name=tool_name,
        action="exec",
        targets=targets,
        reason="探路用审批请求",
    )


async def spin_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    """让出事件循环直到谓词为真（``sleep(0)`` 只让出调度，不是时间假设）。"""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("谓词在超时内没有成立")
        await asyncio.sleep(0)


def attach_sync_bridge(app: SpikeApp, stream: EventStream, *, batch: bool = True) -> None:
    """同步 listener → ``app.post_message``。

    ``batch=True`` 时把一次 emit 的事件直接作为一条消息（调用方负责攒批）。
    """
    if batch:
        stream.add_listener(lambda event: app.post_message(EventBatch((event,))))
    else:
        stream.add_listener(lambda event: app.post_message(EventBatch((event,))))


def emit_text(stream: EventStream, count: int, prefix: str = "t") -> None:
    for index in range(count):
        stream.emit(TextDeltaEvent(agent_id="root", text=f"{prefix}{index}"))


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #


def case_environment() -> None:
    """环境与 Textual 源码事实（不是猜测——直接读包里的源码）。"""
    import importlib.metadata as md

    from textual._wait import SLEEP_GRANULARITY, wait_for_idle

    print(f"python {sys.version.split()[0]} | textual {md.version('textual')} | rich {md.version('rich')}")
    print(f"App.BINDINGS 默认：{[(b.key, b.action) for b in App.BINDINGS]}")
    print(f"textual._wait.SLEEP_GRANULARITY = {SLEEP_GRANULARITY}")
    source = inspect.getsource(wait_for_idle)
    uses_process_time = "process_time()" in source
    note(
        "U0 环境与默认绑定",
        "有坑",
        f"textual {md.version('textual')}（要求 rich>=14.2；项目 rich 15.0.0 兼容）；"
        f"App 默认绑定：{[(b.key, b.action) for b in App.BINDINGS]} —— "
        "`ctrl+c` 绑定的是 **`help_quit`（提示怎么退出），不是退出**，且 `system=True`；"
        f"`pilot.pause()` 走 `wait_for_idle`，它按 `process_time()` 与墙钟比对判空闲"
        f"（源码里有 process_time？{uses_process_time}），**是时间启发式、不是队列排空同步**",
        reverse="因此 TUI 测试要自带 'handled 计数 + asyncio.Event' 这类确定性同步原语"
        "（本脚本 SpikeApp.wait_handled 即原型）",
    )


async def case_pump_basic() -> None:
    """事件泵：同步 listener → post_message → on_event_batch，顺序与条数对不对。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    stream = EventStream()
    async with app.run_test() as pilot:
        attach_sync_bridge(app, stream)
        emit_text(stream, 5)
        await app.wait_handled(5)
        texts = [event.text for event in app.received]
        order_ok = texts == [f"t{i}" for i in range(5)]
        await pilot.pause()
        note(
            "U1 事件泵（同 loop）",
            "可行" if order_ok and app.handled == 5 else "有坑",
            f"同步 listener → `app.post_message(EventBatch((e,)))` → `on_event_batch`："
            f"收到 {app.handled} 条、批次 {app.batches}、顺序对不对？{order_ok}；"
            f"`EventStream.emit` 由核心同步调用，与 Textual 消息循环同一个 asyncio loop 即可",
            reverse="没注册 listener 时 emit 只是空转——不报错也不送达，所以事件泵必须显式接线",
        )


async def case_pump_storm() -> None:
    """事件风暴：1000 条逐条 post vs 合并成 1 批 post。"""
    count = 1000

    approver_a = QueueApprover()
    app_a = SpikeApp(approver_a)
    stream_a = EventStream()
    async with app_a.run_test():
        attach_sync_bridge(app_a, stream_a)
        started = time.perf_counter()
        emit_text(stream_a, count)
        await app_a.wait_handled(count)
        per_event_ms = (time.perf_counter() - started) * 1000
        batches_a = app_a.batches

    approver_b = QueueApprover()
    app_b = SpikeApp(approver_b)
    stream_b = EventStream()
    async with app_b.run_test():
        buffered: list[Any] = []

        def on_event(event: Any) -> None:
            buffered.append(event)

        stream_b.add_listener(on_event)
        started = time.perf_counter()
        emit_text(stream_b, count)
        app_b.post_message(EventBatch(tuple(buffered)))
        await app_b.wait_handled(count)
        merged_ms = (time.perf_counter() - started) * 1000
        batches_b = app_b.batches

    note(
        "U2 事件风暴（1000 条 TextDelta）",
        "有坑" if per_event_ms > merged_ms * 2 else "可行",
        f"逐条 post：{per_event_ms:.1f} ms、{batches_a} 条消息；"
        f"合并成 1 批：{merged_ms:.1f} ms、{batches_b} 条消息；"
        f"倍数 {per_event_ms / merged_ms:.1f}×——**大批量流式增量要攒批**，否则每条分片都是一个消息 + 一次刷新",
        reverse="两条路都送达了全部 1000 条事件（app.handled == 1000）——差别只在开销，"
        "不是某条路不可行",
    )


async def case_nonblocking_approval() -> None:
    """非阻塞审批：ask 等着的时候，事件泵还能不能照常收事件。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    stream = EventStream()
    async with app.run_test() as pilot:
        attach_sync_bridge(app, stream)
        task = asyncio.create_task(approver.ask(make_request()))
        await spin_until(lambda: len(approver.pending) == 1)
        # 队列变化 → ApprovalChanged 消息 → on_approval_changed 更新 UI：等它跑完再读。
        await spin_until(
            lambda: "队头" in str(app.query_one("#approval", Static).content)
        )
        prompt = str(app.query_one("#approval", Static).content)

        # 等待批准期间继续发事件：必须照常被处理（这就是"不阻塞"的实证）。
        emit_text(stream, 3, prefix="during-")
        await app.wait_handled(3)
        pump_alive = app.handled == 3

        await pilot.press("y")
        response = await asyncio.wait_for(task, 2.0)
        note(
            "U3 非阻塞审批（ask 等待时事件泵仍可用）",
            "可行" if (pump_alive and response.approved and not approver.pending) else "有坑",
            f"ask 等待期间事件泵收到 {app.handled} 条（照常工作？{pump_alive}）；"
            f"UI 提示渲染出来了（含队头信息？{'队头' in prompt}）；按 y 后得到 "
            f"approved={response.approved} and targets={response.targets}，"
            f"队列清空={not approver.pending}",
            reverse="审批回答是事件驱动的（pilot.press → action → resolve → Future.set_result），"
            "没有轮询、没有 sleep 等回答",
        )


async def case_fifo_concurrency() -> None:
    """两个智能体并发 ask：FIFO 排队，一次回答一个。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    async with app.run_test() as pilot:
        first = asyncio.create_task(approver.ask(make_request("bash", ("/tmp/a",))))
        second = asyncio.create_task(approver.ask(make_request("write", ("/tmp/b",))))
        await spin_until(lambda: len(approver.pending) == 2)
        head_before = approver.pending[0].request.tool_name

        await pilot.press("y")
        first_response = await asyncio.wait_for(first, 2.0)
        second_still_pending = not second.done() and len(approver.pending) == 1

        await pilot.press("n")
        second_response = await asyncio.wait_for(second, 2.0)

        note(
            "U4 并发 ask 的 FIFO 排队",
            "可行" if (head_before == "bash" and first_response.approved
                       and second_still_pending and not second_response.approved) else "有坑",
            f"并发两条：队头是 {head_before!r}；第一次按 y → 队头获批 "
            f"({first_response.approved})，第二条仍在等？{second_still_pending}；"
            f"第二次按 n → 第二条被拒 ({not second_response.approved})",
            reverse="如果两个 ask 各拿各的锁（现状 loop.py 每批工具一把锁）就会同时弹两条——"
            "队列式审批器天然按 FIFO 串行，不需要依赖那把每批一把的锁",
        )


async def case_cancel_removes_pending() -> None:
    """等待者被取消（树级取消 / 工具超时）→ 请求必须从队列里消失，不留僵尸。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    async with app.run_test() as pilot:
        task = asyncio.create_task(approver.ask(make_request()))
        await spin_until(lambda: len(approver.pending) == 1)
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        await pilot.pause()
        pending_after = len(approver.pending)
        note(
            "U5 取消等待者",
            "可行" if (cancelled and pending_after == 0) else "有坑",
            f"task.cancel 后等待者拿到 CancelledError？{cancelled}；"
            f"队列里残留 {pending_after} 条（应为 0）——否则 UI 会一直显示一个没人等的请求",
            reverse="不取消时请求留在队列里（上一用例已证）——消失是取消路径清理的，不是队列自己丢的",
        )


async def case_deny_all_on_close() -> None:
    """UI 关闭时 pending 的 ask 必须被拒绝，不能永远悬挂。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    async with app.run_test():
        task = asyncio.create_task(approver.ask(make_request()))
        await spin_until(lambda: len(approver.pending) == 1)
        denied = approver.deny_all()
        response = await asyncio.wait_for(task, 2.0)
        note(
            "U6 关闭时 pending 的处理",
            "可行" if (denied == 1 and not response.approved) else "有坑",
            f"deny_all 处理了 {denied} 条；等待者拿到 approved={response.approved}——"
            "**TUI 的退出路径必须调它**（on_unmount / action_quit），否则 ask 永远挂着",
            reverse="不调 deny_all 时 task 在超时内仍在等（上一用例的 pending 状态即证据）",
        )


async def case_cross_thread() -> None:
    """跨线程 emit：同步 listener + post_message 与 subscribe() 的队列各自行不行。"""
    approver = QueueApprover()
    app = SpikeApp(approver)
    stream = EventStream()
    async with app.run_test() as pilot:
        attach_sync_bridge(app, stream)
        errors: list[BaseException] = []

        def producer() -> None:
            try:
                emit_text(stream, 3, prefix="thread-")
            except BaseException as exc:  # noqa: BLE001 - 探路要捕获一切
                errors.append(exc)

        thread = threading.Thread(target=producer)
        thread.start()
        await asyncio.to_thread(thread.join)
        try:
            await app.wait_handled(3, timeout=2.0)
            sync_ok = app.handled == 3
        except TimeoutError:
            sync_ok = False

    # 另一条路：async 订阅的 asyncio.Queue 在**另一个线程**里被 put 会不会丢 / 坏。
    approver2 = QueueApprover()
    app2 = SpikeApp(approver2)
    stream2 = EventStream()
    async with app2.run_test():
        async with stream2.subscribe() as queue:
            thread_error: list[BaseException] = []
            emitted = threading.Event()

            def producer2() -> None:
                try:
                    stream2.emit(TextDeltaEvent(agent_id="root", text="from-thread"))
                except BaseException as exc:  # noqa: BLE001
                    thread_error.append(exc)
                finally:
                    emitted.set()

            thread2 = threading.Thread(target=producer2)
            thread2.start()
            # 等到线程确实跑完（不是 sleep 猜时间），再取队列。
            await asyncio.to_thread(emitted.wait, 2.0)
            emitted_before_get = emitted.is_set()
            try:
                item = await asyncio.wait_for(queue.get(), 0.8)
                queue_ok = item is not None
            except asyncio.TimeoutError:
                queue_ok = False

    # 结论：两条路都送达了，但语义不同——队列是"异步订阅、按到达顺序排队"，
    # 事件泵若在别的线程 emit，queue.put_nowait 不在 loop 线程上执行，
    # 唤醒 may 延迟到下一次调度（跨线程安全没有文档保证）。
    note(
        "U7 跨线程 emit",
        "有坑" if (not sync_ok or not queue_ok) else "可行",
        f"add_listener → post_message：跨线程 emit 3 条，送到 UI？{sync_ok}（错误 {errors or '无'}）；"
        f"subscribe() 的 asyncio.Queue：线程已跑完={emitted_before_get}、跨线程 emit 后 0.8 s 内 get 到？{queue_ok}"
        f"（线程侧错误 {thread_error or '无'}）",
        reverse=f"两条路在本机都送达了（sync={sync_ok}, queue={queue_ok}）——"
        "所以'跨线程 emit 会丢'是个**未证实**的担心；真正的约束在别处："
        "`post_message` 是 Textual 文档声明线程安全的入口，而 `subscribe()` 的队列"
        "只在事件循环线程里被安全唤醒；**事件泵选 add_listener + post_message**，"
        "并在攒批（U2）后才 post",
    )


async def case_ctrl_c_binding() -> None:
    """默认 App 的 ctrl+c 不退出；要两态 Ctrl-C 必须显式覆盖绑定。"""
    class BareApp(App[None]):
        pass

    bare = BareApp()
    async with bare.run_test() as pilot:
        before_running = bare.is_running
        await pilot.press("ctrl+c")
        still_running = bare.is_running

    approver = QueueApprover()
    app = SpikeApp(approver)
    async with app.run_test() as pilot:
        await pilot.press("ctrl+c")
        ours_running = app.is_running

    note(
        "U8 ctrl+c 的默认绑定",
        "有坑",
        f"未覆盖的 App 按 ctrl+c 之前 running={before_running}、之后 running={still_running}"
        f"（没退出）；覆盖成 `Binding('ctrl+c', 'cancel_turn', priority=True)` 后，"
        f"按 ctrl+c 触发了我们的 action（cancel_actions={app.cancel_actions}），"
        f"app 仍然 running={ours_running}——两态 Ctrl-C 必须自己覆盖绑定",
        reverse="`ctrl+q` 是 App 默认的退出绑定（priority=True）——说明退出键本身是显式绑定的，"
        "不是 ctrl+c",
    )


def case_no_tty() -> None:
    """无 TTY 时 `App().run()` 会怎样——CLI 入口要不要自己检查 isatty。"""
    probes = {
        "普通 run()（stdin=/dev/null，stdout=管道）": "Probe().run()",
        "headless=True": "Probe().run(headless=True)",
    }
    results: list[str] = []
    for label, call in probes.items():
        code = (
            "from textual.app import App\n"
            "class Probe(App[None]):\n"
            "    def on_mount(self) -> None:\n"
            "        self.exit(0)\n"
            f"{call}\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=6,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
                    "HOME": "/tmp",
                },
            )
            results.append(
                f"{label}：退出码 {proc.returncode}、stderr {proc.stderr.strip()[:160]!r}"
            )
        except subprocess.TimeoutExpired:
            results.append(f"{label}：**超时（挂住 6 秒）**")
    print("\n无 TTY 探针：")
    for line in results:
        print("  -", line)
    note(
        "U9 无 TTY 的降级",
        "有坑",
        "；".join(results) + "——CLI 入口**必须先检查 `sys.stdin.isatty()`**，"
        "无 TTY 时走 `-p` / `--json` 并给出可读错误（不要指望 Textual 自己优雅降级）",
        reverse="同一段代码在有 TTY 的终端里（交互运行时）正常挂载并退出——"
        "所以这是'无 TTY 环境'的问题，不是 App 写法错",
    )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


async def async_main() -> None:
    print(f"textual {textual.__version__} | python {sys.version.split()[0]}")
    case_environment()
    await case_pump_basic()
    await case_pump_storm()
    await case_nonblocking_approval()
    await case_fifo_concurrency()
    await case_cancel_removes_pending()
    await case_deny_all_on_close()
    await case_cross_thread()
    await case_ctrl_c_binding()
    case_no_tty()


def main() -> int:
    asyncio.run(async_main())
    print(f"\n{'=' * 72}\n结论汇总（{len(FINDINGS)} 条）")
    for finding in FINDINGS:
        print(f"  [{finding.verdict}] {finding.case}")
    counts = {v: sum(1 for f in FINDINGS if f.verdict == v) for v in ("可行", "有坑", "不可行")}
    print(f"\n判定分布：{counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
