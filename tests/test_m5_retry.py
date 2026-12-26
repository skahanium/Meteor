"""M5-3 重试与退避：``model/retry.py`` 的专项测试。

守四条边界：
* 可重试故障在重试预算内恢复（超时 / 连接 / 429 / 500 / 空流）；
* 401/403/404 与已产出 delta 后的失败**不重试**；
* 取消（``CancelError`` / ``CancelledError``）绝不重试；
* ``on_attempt`` 每次尝试回调且字段如实。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.model import (
    ChatCompletionsProvider,
    ModelConnectionError,
    ModelHTTPError,
    ModelStreamError,
    ModelTimeoutError,
)
from meteor.model.retry import (
    RetryAttempt,
    RetryingProvider,
    RetryPolicy,
    parse_retry_after,
    retry_delay,
    should_retry,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_script
from meteor.types import (
    Message,
    MessageDone,
    ModelRequest,
    ModelStreamEvent,
    TextDelta,
    Usage,
)


def make_request() -> ModelRequest:
    return ModelRequest(
        system=(), messages=(Message.user("你好"),), tools=(), model="deepseek-chat"
    )


async def collect(
    provider: RetryingProvider, cancel: CancelToken | None = None
) -> list[ModelStreamEvent]:
    events: list[ModelStreamEvent] = []
    async for event in provider.stream(make_request(), cancel or CancelToken()):
        events.append(event)
    return events


class _RecordingSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class TestPolicy:
    def test_defaults_match_adr(self) -> None:
        policy = RetryPolicy()
        assert policy.max_attempts == 3
        assert policy.base_delay == 0.5
        assert policy.max_delay == 30.0
        assert policy.jitter == 0.2
        assert policy.respect_retry_after is True
        assert policy.retry_on_status[:2] == (408, 429)
        assert all(status in policy.retry_on_status for status in range(500, 600)), "5xx 全部可重试"
        assert 400 not in policy.retry_on_status and 502 in policy.retry_on_status

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_attempts": 0},
            {"max_attempts": True},
            {"base_delay": -1},
            {"max_delay": -0.1},
            {"jitter": 1.5},
            {"retry_on_status": (500, "500")},
        ],
    )
    def test_invalid_policy_is_rejected(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            RetryPolicy(**kwargs)  # pyright: ignore[reportArgumentType]


class TestShouldRetry:
    @pytest.mark.parametrize(
        "exc",
        [
            ModelTimeoutError("timeout"),
            ModelConnectionError("reset"),
            ModelStreamError("empty"),
            ModelHTTPError(408, {}),
            ModelHTTPError(429, {}),
            ModelHTTPError(500, {}),
            ModelHTTPError(502, {}),
            ModelHTTPError(503, {}),
            ModelHTTPError(504, {}),
        ],
    )
    def test_retryable_errors(self, exc: Exception) -> None:
        assert should_retry(exc, RetryPolicy()) is True

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    def test_non_retryable_http_status(self, status: int) -> None:
        assert should_retry(ModelHTTPError(status, {}), RetryPolicy()) is False

    def test_cancellation_is_never_retried(self) -> None:
        assert should_retry(CancelError("stop"), RetryPolicy()) is False
        assert should_retry(asyncio.CancelledError(), RetryPolicy()) is False

    def test_unknown_error_is_not_retried(self) -> None:
        assert should_retry(ValueError("x"), RetryPolicy()) is False

    def test_custom_status_list_is_respected(self) -> None:
        policy = RetryPolicy(retry_on_status=(418,))
        assert should_retry(ModelHTTPError(418, {}), policy) is True
        assert should_retry(ModelHTTPError(500, {}), policy) is False


class TestRetryDelay:
    def test_exponential_without_jitter(self) -> None:
        policy = RetryPolicy(base_delay=0.5, jitter=0, max_delay=30.0)
        assert retry_delay(1, policy) == 0.5
        assert retry_delay(2, policy) == 1.0
        assert retry_delay(3, policy) == 2.0

    def test_capped_at_max_delay(self) -> None:
        policy = RetryPolicy(base_delay=10.0, jitter=0, max_delay=30.0)
        assert retry_delay(5, policy) == 30.0

    def test_jitter_within_bounds(self) -> None:
        policy = RetryPolicy(base_delay=1.0, jitter=0.2, max_delay=30.0)
        assert retry_delay(1, policy, rng=lambda: 0.0) == pytest.approx(0.8)
        assert retry_delay(1, policy, rng=lambda: 1.0) == pytest.approx(1.2)
        assert retry_delay(1, policy, rng=lambda: 0.5) == pytest.approx(1.0)

    def test_retry_after_takes_priority(self) -> None:
        policy = RetryPolicy(base_delay=0.5, jitter=0.2, respect_retry_after=True)
        assert retry_delay(1, policy, retry_after=7.0, rng=lambda: 0.0) == 7.0

    def test_retry_after_ignored_when_disabled(self) -> None:
        policy = RetryPolicy(base_delay=0.5, jitter=0.0, respect_retry_after=False)
        assert retry_delay(1, policy, retry_after=7.0) == 0.5

    def test_invalid_attempt_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            retry_delay(0, RetryPolicy())

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("3", 3.0), (" 2.5 ", 2.5), ("0", 0.0), ("-1", None), ("abc", None), (None, None)],
    )
    def test_parse_retry_after(self, value: str | None, expected: float | None) -> None:
        assert parse_retry_after(value) == expected


class TestRetryingWithRealProvider:
    async def test_timeout_then_success(self) -> None:
        """超时：首次失败 → 第二次成功。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "timeout", "seconds": 2.0},
                {"text": "恢复了"},
            ]
        )
        sleep = _RecordingSleep()
        attempts: list[RetryAttempt] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(
                base_url=fake.base_url, timeout=0.05
            ) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=sleep,
                )
                events = await collect(provider)
            assert len(fake.captures) == 2
        assert any(isinstance(e, MessageDone) for e in events)
        assert [a.attempt for a in attempts] == [1, 2]
        assert attempts[0].error_kind == "ModelTimeoutError"
        assert attempts[1].error_kind == ""
        assert attempts[1].status_code is None

    async def test_connection_reset_then_success(self) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "connection_reset"},
                {"text": "连接恢复"},
            ]
        )
        attempts: list[RetryAttempt] = []
        sleep = _RecordingSleep()
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=sleep,
                )
                events = await collect(provider)
            assert len(fake.captures) == 2
        assert any(isinstance(e, TextDelta) for e in events)
        assert attempts[0].error_kind == "ModelConnectionError"

    async def test_429_then_success_uses_retry_after(self) -> None:
        script = parse_script(
            [
                {
                    "type": "fault",
                    "fault": "retry_after",
                    "headers": {"Retry-After": "2"},
                },
                {"text": "限流恢复"},
            ]
        )
        sleep = _RecordingSleep()
        attempts: list[RetryAttempt] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.5, jitter=0.2),
                    on_attempt=attempts.append,
                    sleep=sleep,
                )
                events = await collect(provider)
            assert len(fake.captures) == 2
        assert sleep.delays == [2.0], "Retry-After 必须优先于指数退避"
        assert attempts[0].status_code == 429
        assert attempts[0].error_kind == "ModelHTTPError"
        assert attempts[1].error_kind == ""
        assert any(isinstance(e, TextDelta) for e in events)

    async def test_500_then_success(self) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"text": "500 恢复"},
            ]
        )
        sleep = _RecordingSleep()
        attempts: list[RetryAttempt] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=sleep,
                )
                events = await collect(provider)
            assert len(fake.captures) == 2
        assert attempts[0].status_code == 500
        assert any(isinstance(e, TextDelta) for e in events)

    async def test_empty_stream_is_retried_then_success(self) -> None:
        """零事件前失败的流式解析错误可以重试（空流没有任何 delta 流出）。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "empty_stream"},
                {"text": "空流后恢复"},
            ]
        )
        attempts: list[RetryAttempt] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=_RecordingSleep(),
                )
                events = await collect(provider)
            assert len(fake.captures) == 2
        assert attempts[0].error_kind == "ModelStreamError"
        assert any(isinstance(e, TextDelta) for e in events)

    @pytest.mark.parametrize("status", [401, 403, 404])
    async def test_non_retryable_http_status_fails_immediately(self, status: int) -> None:
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": status},
                {"text": "不应走到这里"},
            ]
        )
        attempts: list[RetryAttempt] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=_RecordingSleep(),
                )
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect(provider)
            assert len(fake.captures) == 1, "不可重试错误不能发第二次请求"
        assert exc_info.value.status_code == status
        assert [a.attempt for a in attempts] == [1]

    async def test_emitted_delta_then_failure_is_not_retried(self) -> None:
        """已产出 TextDelta 后断流：不重试、直接抛（避免前端看到重复文本）。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "stream_cut"},
                {"text": "重试会重复"},
            ]
        )
        attempts: list[RetryAttempt] = []
        received: list[ModelStreamEvent] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as inner:
                provider = RetryingProvider(
                    inner,
                    RetryPolicy(base_delay=0.0, jitter=0.0),
                    on_attempt=attempts.append,
                    sleep=_RecordingSleep(),
                )
                with pytest.raises(ModelStreamError, match="提前结束"):
                    async for event in provider.stream(make_request(), CancelToken()):
                        received.append(event)
            assert len(fake.captures) == 1, "已产出 delta 后不能重试"
        assert sum(isinstance(e, TextDelta) for e in received) == 1
        assert attempts[0].error_kind == "ModelStreamError"


class _CountingProvider:
    """可控 provider：按预设依次抛异常或返回一条回复。"""

    def __init__(self, outcomes: list[BaseException | str]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        yield TextDelta(text=outcome)
        yield MessageDone(finish_reason="stop", usage=Usage())


class TestCancellationAndAttempts:
    async def test_cancel_error_is_not_retried(self) -> None:
        inner = _CountingProvider([CancelError("用户取消"), "不应到达"])
        attempts: list[RetryAttempt] = []
        provider = RetryingProvider(
            inner,
            RetryPolicy(base_delay=0.0, jitter=0.0),
            on_attempt=attempts.append,
            sleep=_RecordingSleep(),
        )
        with pytest.raises(CancelError, match="用户取消"):
            await collect(provider)
        assert inner.calls == 1
        assert attempts == [], "取消不是一次尝试，不应回调 on_attempt"

    async def test_cancelled_error_is_not_retried(self) -> None:
        inner = _CountingProvider([asyncio.CancelledError(), "不应到达"])
        provider = RetryingProvider(
            inner,
            RetryPolicy(base_delay=0.0, jitter=0.0),
            sleep=_RecordingSleep(),
        )
        with pytest.raises(asyncio.CancelledError):
            await collect(provider)
        assert inner.calls == 1

    async def test_cancel_before_attempt_raises_without_calling_inner(self) -> None:
        inner = _CountingProvider(["不应到达"])
        provider = RetryingProvider(inner, RetryPolicy(), sleep=_RecordingSleep())
        token = CancelToken()
        token.cancel("提前取消")
        with pytest.raises(CancelError, match="提前取消"):
            await collect(provider, token)
        assert inner.calls == 0

    async def test_cancel_during_wait_stops_retrying(self) -> None:
        inner = _CountingProvider([ModelTimeoutError("慢"), "不应到达"])
        token = CancelToken()

        async def cancelling_sleep(_delay: float) -> None:
            token.cancel("等待中取消")

        provider = RetryingProvider(
            inner,
            RetryPolicy(base_delay=0.0, jitter=0.0),
            sleep=cancelling_sleep,
        )
        with pytest.raises(CancelError, match="等待中取消"):
            await collect(provider, token)
        assert inner.calls == 1

    async def test_max_attempts_exhausted_raises_last_error(self) -> None:
        errors = [
            ModelHTTPError(500, {}),
            ModelHTTPError(502, {}),
            ModelHTTPError(503, {}),
        ]
        inner = _CountingProvider(list(errors))
        attempts: list[RetryAttempt] = []
        provider = RetryingProvider(
            inner,
            RetryPolicy(max_attempts=3, base_delay=0.0, jitter=0.0),
            on_attempt=attempts.append,
            sleep=_RecordingSleep(),
        )
        with pytest.raises(ModelHTTPError) as exc_info:
            await collect(provider)
        assert exc_info.value.status_code == 503
        assert inner.calls == 3
        assert [a.attempt for a in attempts] == [1, 2, 3]
        assert [a.max_attempts for a in attempts] == [3, 3, 3]
        assert [a.status_code for a in attempts] == [500, 502, 503]

    async def test_max_attempts_one_disables_retry(self) -> None:
        inner = _CountingProvider([ModelTimeoutError("慢"), "ok"])
        attempts: list[RetryAttempt] = []
        provider = RetryingProvider(
            inner,
            RetryPolicy(max_attempts=1, base_delay=0.0, jitter=0.0),
            on_attempt=attempts.append,
            sleep=_RecordingSleep(),
        )
        with pytest.raises(ModelTimeoutError):
            await collect(provider)
        assert inner.calls == 1
        assert len(attempts) == 1

    async def test_delay_ms_reported_from_actual_delay(self) -> None:
        inner = _CountingProvider([ModelHTTPError(429, {}, headers={"Retry-After": "1.5"}), "ok"])
        attempts: list[RetryAttempt] = []
        provider = RetryingProvider(
            inner,
            RetryPolicy(base_delay=0.1, jitter=0.0),
            on_attempt=attempts.append,
            sleep=_RecordingSleep(),
        )
        await collect(provider)
        assert [a.delay_ms for a in attempts] == [0, 1500]
        assert attempts[0].status_code == 429
        assert attempts[1].status_code is None
