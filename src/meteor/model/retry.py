"""模型调用的重试与退避包装（M5-3 / ADR-0019）。

这是 ``ModelProvider`` 的同层装饰器：循环一行不改（原则 1），换一个 provider 也能复用。
重试边界故意做得很窄：

* **只在尚未产出任何 ``ModelStreamEvent`` 时重试**——已经流出的 delta 再重试会让
  前端看到重复文本；
* **取消绝不重试**——``CancelError`` 不属于 ``ModelError``，``asyncio.CancelledError``
  也不在捕获范围内，二者原样向上；
* **不可重试错误立刻抛**（401/403/404 等不在 ``retry_on_status`` 的状态码）；
* 退避是指数退避 + 可配抖动，``Retry-After`` 响应头优先。

重试判定 ``should_retry`` 与退避 ``retry_delay`` 都是纯函数，便于单测与表驱动覆盖。
每次尝试的结果通过 ``on_attempt`` 回调上报（``model/`` 不导入 ``agent/`` / ``context/``，
由 app 接线处把它写成 ``ModelAttemptEvent``）。
"""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from meteor.cancel import CancelError, CancelToken
from meteor.model.base import (
    ModelConnectionError,
    ModelError,
    ModelHTTPError,
    ModelProvider,
    ModelStreamError,
    ModelTimeoutError,
)
from meteor.types import ModelRequest, ModelStreamEvent

__all__ = [
    "DEFAULT_RETRY_ON_STATUS",
    "RetryPolicy",
    "RetryAttempt",
    "RetryingProvider",
    "should_retry",
    "retry_delay",
    "parse_retry_after",
]

#: 默认可重试的 HTTP 状态码：408 请求超时、429 限流、**全部** 5xx 服务端错误。
#: 服务端错误一律视为"值得再试"（与主流 SDK 一致）；个别必然失败的码（如 501）
#: 最多多浪费 ``max_attempts - 1`` 次请求，换来的是不必维护一张容易漏项的清单。
DEFAULT_RETRY_ON_STATUS: tuple[int, ...] = (408, 429, *range(500, 600))


@dataclass(frozen=True)
class RetryPolicy:
    """重试策略（全部是**拍出来的缺省值，待实测调整**，ADR-0019）。

    Attributes:
        max_attempts: 最大尝试次数（含第一次）；``1`` 表示关闭重试。
        base_delay: 第一次重试前等待的基础秒数。
        max_delay: 单次等待的上限秒数——指数退避与 ``Retry-After`` 都夹到这里。
            服务端要求等一小时时，按 ``max_delay`` 等再试，好过让整个循环看起来卡死；
            需要更长等待就调大它。
        jitter: 抖动比例（0–1）：在 ``[1-jitter, 1+jitter]`` 之间乘性扰动。
        retry_on_status: 可重试的 HTTP 状态码集合。
        respect_retry_after: 为真且响应带 ``Retry-After`` 时，优先采用它作为延迟。
    """

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 30.0
    jitter: float = 0.2
    retry_on_status: tuple[int, ...] = DEFAULT_RETRY_ON_STATUS
    respect_retry_after: bool = True

    def __post_init__(self) -> None:
        if (
            not isinstance(self.max_attempts, int)
            or isinstance(self.max_attempts, bool)
            or self.max_attempts < 1
        ):
            raise ValueError(f"max_attempts 必须是大于 0 的整数，实际为 {self.max_attempts!r}")
        # NaN 的所有比较都是假，只写 ``< 0`` 会让它悄悄通过，随后每次等待都变成夹到的上限。
        for name in ("base_delay", "max_delay", "jitter"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(
                value
            ):
                raise ValueError(f"{name} 必须是有限数值，实际为 {value!r}")
        if self.base_delay < 0:
            raise ValueError(f"base_delay 不能为负，实际为 {self.base_delay!r}")
        if self.max_delay < 0:
            raise ValueError(f"max_delay 不能为负，实际为 {self.max_delay!r}")
        if not 0 <= self.jitter <= 1:
            raise ValueError(f"jitter 必须在 0 到 1 之间，实际为 {self.jitter!r}")
        for status in self.retry_on_status:
            if not isinstance(status, int) or isinstance(status, bool):
                raise ValueError(f"retry_on_status 只能包含整数状态码，实际为 {status!r}")


@dataclass(frozen=True)
class RetryAttempt:
    """一次尝试的上报信息（由 ``on_attempt`` 回调接收）。

    ``delay_ms`` 是**这次尝试之前**等待的退避（第一次为 0）；
    ``error_kind`` / ``status_code`` 描述**这次尝试的失败**（成功时为空 / ``None``）；
    ``model`` 是这次尝试请求的模型名（``ModelRequest.model``，未指定时为空串，由接线
    处补上端点的默认模型）。
    """

    attempt: int
    max_attempts: int
    delay_ms: int = 0
    error_kind: str = ""
    status_code: int | None = None
    model: str = ""


def should_retry(exc: BaseException, policy: RetryPolicy) -> bool:
    """这个异常值不值得重试（纯函数）。

    取消永远不重试；HTTP 状态码按 ``retry_on_status`` 分类；
    超时 / 连接失败 / 流式解析错误可重试（流式错误只在尚未产出事件时才走到这里，
    由 ``RetryingProvider`` 的零事件检查保证）。
    """
    if isinstance(exc, (CancelError, asyncio.CancelledError)):
        return False
    if isinstance(exc, ModelHTTPError):
        return exc.status_code in policy.retry_on_status
    if isinstance(exc, (ModelTimeoutError, ModelConnectionError, ModelStreamError)):
        return True
    return False


def parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After`` 头里的秒数；无法解析或为负时返回 ``None``。

    只支持数字秒数（``Retry-After: 2`` / ``2.5``）；HTTP-date 形式不解析——
    当前后端（DeepSeek / Chat Completions）用数字秒数，遇到时退回指数退避。
    """
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except (TypeError, ValueError):
        return None
    # NaN / inf 不是"等待多久"的合法答案：``inf`` 会让 ``asyncio.sleep`` 永远不醒。
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def retry_delay(
    attempt: int,
    policy: RetryPolicy,
    retry_after: float | None = None,
    *,
    rng: Callable[[], float] | None = None,
) -> float:
    """算出第 ``attempt`` 次尝试失败后、下一次重试前要等待的秒数（纯函数）。

    Args:
        attempt: 刚失败的尝试序号（从 1 起；第一次失败传 1）。
        policy: 重试策略。
        retry_after: 服务端 ``Retry-After`` 秒数（已解析）；``None`` 表示没有。
        rng: 注入的随机数发生器（返回 ``[0, 1)``）；默认 ``random.random``。
            测试可注入固定值以消除抖动带来的不确定性。

    Rules:
        * ``respect_retry_after`` 且 ``retry_after >= 0`` 时采用它，
          但同样夹到 ``max_delay``（调用方给的非有限值按"没有"处理）；
        * 否则指数退避 ``base_delay * 2^(attempt-1)``，再乘抖动因子
          ``1 + jitter * (2*rng() - 1)``，最后夹到 ``[0, max_delay]``。
    """
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ValueError(f"attempt 必须是从 1 起的整数，实际为 {attempt!r}")
    if (
        policy.respect_retry_after
        and retry_after is not None
        and math.isfinite(retry_after)
        and retry_after >= 0
    ):
        return min(float(retry_after), policy.max_delay)

    exponent = min(attempt - 1, 60)  # 防溢出；远超 max_delay 后无意义
    delay = policy.base_delay * (2.0**exponent)
    if policy.jitter:
        generator = rng if rng is not None else random.random
        delay *= 1.0 + policy.jitter * (2.0 * generator() - 1.0)
    return max(0.0, min(policy.max_delay, delay))


class RetryingProvider:
    """重试包装器：把 ``inner.stream()`` 包成最多 ``policy.max_attempts`` 次尝试。

    ``on_attempt`` 在每次尝试**有结果**时回调一次（成功或失败；取消不回调）——
    成功时为 ``error_kind=""`` / ``status_code=None``，失败时是异常类名与 HTTP 状态码。
    ``sleep`` 可注入（测试不依赖真实等待）；默认是 ``asyncio.sleep`` 并且可被
    ``cancel`` 提前打断。
    """

    def __init__(
        self,
        inner: ModelProvider,
        policy: RetryPolicy | None = None,
        *,
        on_attempt: Callable[[RetryAttempt], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.inner = inner
        self.policy = policy if policy is not None else RetryPolicy()
        #: 每次尝试结果的回调（app 接线处会把它重新绑定到当前智能体的日志）。
        self.on_attempt: Callable[[RetryAttempt], None] | None = on_attempt
        self._sleep = sleep
        #: 最近一次 stream() 实际用了几次尝试（供降级包装如实记账）。
        self.last_attempts: int = 1

    def _report(
        self,
        attempt: int,
        delay: float,
        error_kind: str,
        status_code: int | None,
        model: str = "",
    ) -> None:
        callback = self.on_attempt
        if callback is None:
            return
        callback(
            RetryAttempt(
                attempt=attempt,
                max_attempts=self.policy.max_attempts,
                delay_ms=max(0, int(round(delay * 1000))),
                error_kind=error_kind,
                status_code=status_code,
                model=model,
            )
        )

    async def _wait(self, delay: float, cancel: CancelToken) -> None:
        if self._sleep is not None:
            await self._sleep(delay)
            cancel.raise_if_cancelled()
            return
        if delay <= 0:
            await asyncio.sleep(0)
            cancel.raise_if_cancelled()
            return
        sleep_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(delay))
        cancel_task: asyncio.Task[str] = asyncio.create_task(cancel.wait())
        try:
            done, _pending = await asyncio.wait(
                {sleep_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task in done and sleep_task not in done:
                sleep_task.cancel()
                try:
                    await sleep_task
                except (asyncio.CancelledError, Exception):
                    pass
                cancel.raise_if_cancelled()
        finally:
            for task in (sleep_task, cancel_task):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        attempt = 1
        delay_before = 0.0
        self.last_attempts = 1
        model_label = request.model or ""
        while True:
            cancel.raise_if_cancelled()
            self.last_attempts = attempt
            emitted = False
            try:
                async for event in self.inner.stream(request, cancel):
                    emitted = True
                    yield event
            except ModelError as exc:
                status_code = exc.status_code if isinstance(exc, ModelHTTPError) else None
                self._report(
                    attempt, delay_before, type(exc).__name__, status_code, model_label
                )
                if emitted:
                    # 已产出流式事件后失败：不能重试（会让前端看到重复文本）
                    raise
                retryable = should_retry(exc, self.policy) and attempt < self.policy.max_attempts
                if not retryable:
                    raise
                retry_after: float | None = None
                if isinstance(exc, ModelHTTPError):
                    retry_after = parse_retry_after(exc.header("Retry-After"))
                delay = retry_delay(attempt, self.policy, retry_after)
                cancel.raise_if_cancelled()
                await self._wait(delay, cancel)
                delay_before = delay
                attempt += 1
                continue
            else:
                self._report(attempt, delay_before, "", None, model_label)
                return
