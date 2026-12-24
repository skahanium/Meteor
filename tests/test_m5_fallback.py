"""M5-4 降级：``model/fallback.py`` 与配置/接线测试。

守四条边界：
* 主模型重试耗尽 → 备用端点成功，抓包证明第二个端点收到了请求，且 ``on_degraded`` 如实上报；
* 所有目标都失败 → 抛最后一个 ``ModelError``，降级事件按顺序如实；
* 未配置 ``fallback_models`` 时与 M4 行为一致（零降级、零降级事件）；
* 取消不降级；已产出 delta 后主模型失败也不降级。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.model import (
    ChatCompletionsProvider,
    FallbackEndpoint,
    FallbackProvider,
    FallbackTarget,
    ModelConnectionError,
    ModelHTTPError,
    ModelProvider,
    RetryingProvider,
    RetryPolicy,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_script, parse_replies
from meteor.types import (
    Message,
    MessageDone,
    ModelRequest,
    ModelStreamEvent,
    TextDelta,
    Usage,
)


def make_request(model: str = "primary-model") -> ModelRequest:
    return ModelRequest(
        system=(), messages=(Message.user("你好"),), tools=(), model=model
    )


async def collect(
    provider: ModelProvider, cancel: CancelToken | None = None
) -> list[ModelStreamEvent]:
    events: list[ModelStreamEvent] = []
    async for event in provider.stream(make_request(), cancel or CancelToken()):
        events.append(event)
    return events


class _NoSleep:
    async def __call__(self, _delay: float) -> None:
        return None


class TestFallbackTarget:
    def test_empty_model_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="模型名"):
            FallbackTarget(model="")
        with pytest.raises(ValueError, match="模型名"):
            FallbackTarget(model="   ")

    def test_valid_target_keeps_overrides(self) -> None:
        target = FallbackTarget(model="backup", base_url="http://x/v1", api_key="k")
        assert target.model == "backup"
        assert target.base_url == "http://x/v1"
        assert target.api_key == "k"

    def test_endpoint_rejects_empty_model(self) -> None:
        class _P:
            async def stream(
                self, request: ModelRequest, cancel: CancelToken
            ) -> AsyncIterator[ModelStreamEvent]:
                _ = (request, cancel)
                raise AssertionError("不应调用")

        endpoint_provider: ModelProvider = _P()  # pyright: ignore[reportAssignmentType]
        with pytest.raises(ValueError, match="模型名"):
            FallbackEndpoint(model="", provider=endpoint_provider)


class TestFallbackWithTwoFakeServers:
    async def test_primary_exhausted_falls_back_to_backup(self) -> None:
        """主模型重试耗尽 → 备用端点成功（抓包证明备用收到了请求）。"""
        primary_script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500},
                {"type": "fault", "fault": "http_error", "status": 500},
            ]
        )
        backup_script = parse_replies([{"text": "来自备用的回答"}])
        degraded: list[tuple[str, str, str, int]] = []

        with FakeModel(primary_script) as primary_fake, FakeModel(backup_script) as backup_fake:
            async with (
                ChatCompletionsProvider(base_url=primary_fake.base_url) as primary_client,
                ChatCompletionsProvider(
                    base_url=backup_fake.base_url, default_model="backup-model"
                ) as backup_client,
            ):
                primary = RetryingProvider(
                    primary_client,
                    RetryPolicy(max_attempts=2, base_delay=0.0, jitter=0.0),
                    sleep=_NoSleep(),
                )
                backup = RetryingProvider(
                    backup_client,
                    RetryPolicy(max_attempts=2, base_delay=0.0, jitter=0.0),
                    sleep=_NoSleep(),
                )
                provider = FallbackProvider(
                    primary,
                    [FallbackEndpoint(model="backup-model", provider=backup)],
                    primary_model="primary-model",
                    on_degraded=lambda f, t, r, a: degraded.append((f, t, r, a)),
                )
                events = await collect(provider)
            assert len(primary_fake.captures) == 2
            assert len(backup_fake.captures) == 1
            assert backup_fake.captures[0].request["model"] == "backup-model"
        text = "".join(e.text for e in events if isinstance(e, TextDelta))
        assert text == "来自备用的回答"
        assert any(isinstance(e, MessageDone) for e in events)
        assert len(degraded) == 1
        from_model, to_model, reason, attempts = degraded[0]
        assert from_model == "primary-model"
        assert to_model == "backup-model"
        assert "ModelHTTPError" in reason
        assert attempts == 2

    async def test_all_targets_fail_raises_last_error(self) -> None:
        primary_script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 500}]
        )
        backup_script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 503}]
        )
        degraded: list[tuple[str, str, str, int]] = []

        with FakeModel(primary_script) as primary_fake, FakeModel(backup_script) as backup_fake:
            async with (
                ChatCompletionsProvider(base_url=primary_fake.base_url) as primary_client,
                ChatCompletionsProvider(base_url=backup_fake.base_url) as backup_client,
            ):
                provider = FallbackProvider(
                    RetryingProvider(
                        primary_client,
                        RetryPolicy(max_attempts=1),
                        sleep=_NoSleep(),
                    ),
                    [
                        FallbackEndpoint(
                            model="backup-model",
                            provider=RetryingProvider(
                                backup_client,
                                RetryPolicy(max_attempts=1),
                                sleep=_NoSleep(),
                            ),
                        )
                    ],
                    primary_model="primary-model",
                    on_degraded=lambda f, t, r, a: degraded.append((f, t, r, a)),
                )
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect(provider)
        assert exc_info.value.status_code == 503
        assert len(degraded) == 1
        assert degraded[0][0] == "primary-model"
        assert degraded[0][1] == "backup-model"
        assert degraded[0][3] == 1

    async def test_multiple_fallbacks_tried_in_order(self) -> None:
        primary_script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 500}]
        )
        first_backup = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 502}]
        )
        second_backup = parse_replies([{"text": "第二个备用成功"}])
        degraded: list[tuple[str, str, str, int]] = []

        with (
            FakeModel(primary_script) as p,
            FakeModel(first_backup) as b1,
            FakeModel(second_backup) as b2,
        ):
            async with (
                ChatCompletionsProvider(base_url=p.base_url) as p_client,
                ChatCompletionsProvider(base_url=b1.base_url) as b1_client,
                ChatCompletionsProvider(base_url=b2.base_url) as b2_client,
            ):
                provider = FallbackProvider(
                    RetryingProvider(p_client, RetryPolicy(max_attempts=1), sleep=_NoSleep()),
                    [
                        FallbackEndpoint(
                            model="backup-1",
                            provider=RetryingProvider(
                                b1_client, RetryPolicy(max_attempts=1), sleep=_NoSleep()
                            ),
                        ),
                        FallbackEndpoint(
                            model="backup-2",
                            provider=RetryingProvider(
                                b2_client, RetryPolicy(max_attempts=1), sleep=_NoSleep()
                            ),
                        ),
                    ],
                    primary_model="primary-model",
                    on_degraded=lambda f, t, r, a: degraded.append((f, t, r, a)),
                )
                events = await collect(provider)
            assert len(b1.captures) == 1
            assert len(b2.captures) == 1
            assert b2.captures[0].request["model"] == "backup-2"
        assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "第二个备用成功"
        assert [(d[0], d[1]) for d in degraded] == [
            ("primary-model", "backup-1"),
            ("backup-1", "backup-2"),
        ], "降级事件描述实际发生的那一跳：主模型 → 备用1 → 备用2"

    async def test_no_fallbacks_configured_behaves_like_plain_provider(self) -> None:
        """未配置 fallback 时行为与 M4 一致：主模型成功、零降级事件。"""
        script = parse_replies([{"text": "主模型回答"}])
        degraded: list[object] = []
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as client:
                provider = FallbackProvider(
                    RetryingProvider(client, RetryPolicy(max_attempts=1), sleep=_NoSleep()),
                    [],
                    primary_model="primary-model",
                    on_degraded=lambda f, t, r, n: degraded.append((f, t, r, n)),
                )
                events = await collect(provider)
        assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "主模型回答"
        assert degraded == []

    async def test_no_fallbacks_primary_failure_propagates(self) -> None:
        script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 500}]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as client:
                provider = FallbackProvider(
                    RetryingProvider(client, RetryPolicy(max_attempts=1), sleep=_NoSleep()),
                    [],
                )
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect(provider)
        assert exc_info.value.status_code == 500


class _ScriptedProvider:
    """可控 provider：按预设抛出异常或产出一段文本。"""

    def __init__(self, outcomes: list[BaseException | str]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.requests: list[ModelRequest] = []

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        self.calls += 1
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        yield TextDelta(text=outcome)
        yield MessageDone(finish_reason="stop", usage=Usage())


class TestCancelAndEmittedDelta:
    async def test_cancel_error_does_not_trigger_fallback(self) -> None:
        primary = _ScriptedProvider([CancelError("用户取消")])
        backup = _ScriptedProvider(["不应到达"])
        degraded: list[object] = []
        provider = FallbackProvider(
            primary,
            [FallbackEndpoint(model="backup", provider=backup)],
            primary_model="primary",
            on_degraded=lambda f, t, r, n: degraded.append((f, t, r, n)),
        )
        with pytest.raises(CancelError, match="用户取消"):
            await collect(provider)
        assert backup.calls == 0
        assert degraded == []

    async def test_cancelled_error_does_not_trigger_fallback(self) -> None:
        primary = _ScriptedProvider([asyncio.CancelledError()])
        backup = _ScriptedProvider(["不应到达"])
        provider = FallbackProvider(
            primary,
            [FallbackEndpoint(model="backup", provider=backup)],
        )
        with pytest.raises(asyncio.CancelledError):
            await collect(provider)
        assert backup.calls == 0

    async def test_cancel_while_primary_succeeds_partway(self) -> None:
        primary = _ScriptedProvider(["部分文本"])
        backup = _ScriptedProvider(["不应到达"])
        provider = FallbackProvider(
            primary, [FallbackEndpoint(model="backup", provider=backup)]
        )
        events = await collect(provider)
        assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "部分文本"
        assert backup.calls == 0

    async def test_cancel_before_fallback_raises(self) -> None:
        primary = _ScriptedProvider([ModelConnectionError("断连")])
        backup = _ScriptedProvider(["不应到达"])
        token = CancelToken()
        token.cancel("提前取消")
        provider = FallbackProvider(
            primary, [FallbackEndpoint(model="backup", provider=backup)]
        )
        with pytest.raises(CancelError, match="提前取消"):
            await collect(provider, token)
        assert backup.calls == 0

    async def test_emitted_delta_then_error_does_not_fallback(self) -> None:
        """已经向调用方产出 delta 后失败：不降级（否则前端看到重复文本）。"""

        class _PartialThenFail:
            def __init__(self) -> None:
                self.calls = 0

            async def stream(
                self, request: ModelRequest, cancel: CancelToken
            ) -> AsyncIterator[ModelStreamEvent]:
                self.calls += 1
                yield TextDelta(text="半截")
                raise ModelConnectionError("流中断")

        primary = _PartialThenFail()
        backup = _ScriptedProvider(["不应到达"])
        degraded: list[object] = []
        provider = FallbackProvider(
            primary,
            [FallbackEndpoint(model="backup", provider=backup)],
            primary_model="primary",
            on_degraded=lambda f, t, r, n: degraded.append((f, t, r, n)),
        )
        received: list[ModelStreamEvent] = []
        with pytest.raises(ModelConnectionError):
            async for event in provider.stream(make_request(), CancelToken()):
                received.append(event)
        assert sum(isinstance(e, TextDelta) for e in received) == 1
        assert backup.calls == 0
        assert degraded == []

    async def test_fallback_emitted_delta_then_failure_does_not_try_next(self) -> None:
        """备用端点产出 delta 后失败，也不继续尝试下一个备用。"""

        class _PartialThenFail:
            def __init__(self) -> None:
                self.calls = 0

            async def stream(
                self, request: ModelRequest, cancel: CancelToken
            ) -> AsyncIterator[ModelStreamEvent]:
                self.calls += 1
                yield TextDelta(text="半截")
                raise ModelConnectionError("流中断")

        primary = _ScriptedProvider([ModelHTTPError(500, {})])
        first_backup = _PartialThenFail()
        second_backup = _ScriptedProvider(["不应到达"])
        provider = FallbackProvider(
            primary,
            [
                FallbackEndpoint(model="b1", provider=first_backup),
                FallbackEndpoint(model="b2", provider=second_backup),
            ],
        )
        with pytest.raises(ModelConnectionError):
            async for _ in provider.stream(make_request(), CancelToken()):
                pass
        assert first_backup.calls == 1
        assert second_backup.calls == 0

    async def test_fallback_request_gets_fallback_model_name(self) -> None:
        primary = _ScriptedProvider([ModelHTTPError(500, {})])
        backup = _ScriptedProvider(["降级回复"])
        provider = FallbackProvider(
            primary,
            [FallbackEndpoint(model="backup-model", provider=backup)],
            primary_model="primary-model",
        )
        await collect(provider)
        assert primary.requests[0].model == "primary-model"
        assert backup.requests[0].model == "backup-model"

    async def test_degraded_callback_reports_attempts_from_retry_wrapper(self) -> None:
        class _FailingRetrying:
            last_attempts = 4

            async def stream(
                self, request: ModelRequest, cancel: CancelToken
            ) -> AsyncIterator[ModelStreamEvent]:
                _ = (request, cancel)
                raise ModelHTTPError(500, {})
                yield TextDelta(text="unreachable")  # pyright: ignore[reportUnreachable]

        degraded: list[tuple[str, str, str, int]] = []
        provider = FallbackProvider(
            _FailingRetrying(),
            [FallbackEndpoint(model="backup", provider=_ScriptedProvider(["ok"]))],
            primary_model="primary",
            on_degraded=lambda f, t, r, a: degraded.append((f, t, r, a)),
        )
        await collect(provider)
        assert degraded[0][3] == 4
