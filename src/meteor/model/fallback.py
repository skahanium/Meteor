"""重试耗尽后的降级包装（M5-4 / ADR-0019）。

降级只走**显式配置**的备用模型/端点：先走主 provider（内部通常已由
``RetryingProvider`` 包好，重试耗尽才会抛到这里），失败后按配置顺序依次尝试
备用目标；每次切换通过 ``on_degraded`` 回调上报（由接线处写成
``ModelDegradedEvent``），全部失败时抛出**最后一个** ``ModelError``。

两条与重试相同的边界：

* **已产出流式事件后不降级**——否则前端会看到重复文本；
* **取消不降级**——``CancelError`` / ``asyncio.CancelledError`` 原样透传。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace

from meteor.cancel import CancelError, CancelToken
from meteor.model.base import ModelError, ModelProvider
from meteor.types import ModelRequest, ModelStreamEvent

__all__ = [
    "FallbackTarget",
    "FallbackEndpoint",
    "FallbackProvider",
]


@dataclass(frozen=True)
class FallbackTarget:
    """一个降级目标（配置/接线层的描述，不持有运行期客户端）。

    Attributes:
        model: 备用模型名（非空）。
        base_url: 备用端点；``None`` 表示沿用主端点。
        api_key: 备用端点的 Key；``None`` 表示沿用主 Key。
    """

    model: str
    base_url: str | None = None
    api_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError(f"fallback 模型名不能为空：{self.model!r}")


@dataclass(frozen=True)
class FallbackEndpoint:
    """已经构造好 provider 的降级目标（由接线处构造 ``ChatCompletionsProvider``）。"""

    model: str
    provider: ModelProvider

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError(f"fallback 模型名不能为空：{self.model!r}")


class FallbackProvider:
    """按顺序降级的 ``ModelProvider`` 装饰器。"""

    def __init__(
        self,
        primary: ModelProvider,
        fallbacks: Sequence[FallbackEndpoint],
        *,
        primary_model: str = "",
        on_degraded: Callable[[str, str, str, int], None] | None = None,
    ) -> None:
        self.primary = primary
        self.fallbacks: tuple[FallbackEndpoint, ...] = tuple(fallbacks)
        self.primary_model = primary_model
        #: 每次切换降级目标时的回调（app 接线处会把它重新绑定到当前智能体的日志）。
        self.on_degraded = on_degraded

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        current_model = request.model or self.primary_model or "primary"
        primary_exc: ModelError

        emitted = False
        try:
            async for event in self.primary.stream(request, cancel):
                emitted = True
                yield event
        except (CancelError, asyncio.CancelledError):
            raise
        except ModelError as exc:
            if emitted:
                raise
            primary_exc = exc
        else:
            return

        if not self.fallbacks:
            raise primary_exc

        last_exc = primary_exc
        previous_exc: ModelError = primary_exc
        attempts = _attempts_of(self.primary)

        for endpoint in self.fallbacks:
            cancel.raise_if_cancelled()
            reason = f"{type(previous_exc).__name__}: {previous_exc}"
            if self.on_degraded is not None:
                self.on_degraded(current_model, endpoint.model, reason, attempts)
            fallback_request = (
                replace(request, model=endpoint.model) if endpoint.model else request
            )
            emitted = False
            try:
                async for event in endpoint.provider.stream(fallback_request, cancel):
                    emitted = True
                    yield event
            except (CancelError, asyncio.CancelledError):
                raise
            except ModelError as exc:
                if emitted:
                    raise
                last_exc = exc
                previous_exc = exc
                current_model = endpoint.model or current_model
                attempts = _attempts_of(endpoint.provider)
                continue
            else:
                return

        # 全部失败：抛最后一个 ModelError，保留主模型失败作为原因链。
        raise last_exc from primary_exc


def _attempts_of(provider: ModelProvider) -> int:
    """取出该 provider 最近一次调用尝试了几次（未包装的 provider 记 1 次）。"""
    value = getattr(provider, "last_attempts", None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 1
