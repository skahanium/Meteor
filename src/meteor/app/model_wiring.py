"""模型调用栈装配：重试 → 降级 + 事件记账（M5-3 / M5-4）。

``model/`` 层按架构纪律不导入 ``agent/`` / ``context/``，所以重试与降级的记账
通过回调注入：这里把回调绑定到当前智能体的日志（``AgentHandle.record``），
写出 ``ModelAttemptEvent`` / ``ModelDegradedEvent``。

``ModelStack`` 本身实现了 ``ModelProvider`` 协议，并额外提供 ``bind_agent()``：
恢复 / 分叉 / REPL ``/fork`` 之后，同一套包装器要记到**新**智能体的日志上，
由 ``session_wiring`` 统一重新绑定，避免事件写进旧分支。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace

from meteor.agent.handle import AgentHandle
from meteor.cancel import CancelToken
from meteor.config import Config
from meteor.model.base import ModelProvider
from meteor.model.chat_completions import ChatCompletionsProvider
from meteor.model.fallback import FallbackEndpoint, FallbackProvider, FallbackTarget
from meteor.model.retry import RetryAttempt, RetryingProvider, RetryPolicy
from meteor.types import (
    ModelAttemptEvent,
    ModelDegradedEvent,
    ModelRequest,
    ModelStreamEvent,
)

__all__ = ["ModelEventRecorder", "ModelStack", "build_model_stack", "with_model_label"]


@dataclass
class ModelEventRecorder:
    """把模型包装器的回调写成日志事件；当前绑定到哪个智能体由 ``bind()`` 决定。"""

    agent: AgentHandle | None = None

    def bind(self, agent: AgentHandle) -> None:
        self.agent = agent

    def on_attempt(self, attempt: RetryAttempt) -> None:
        agent = self.agent
        if agent is None:
            return
        agent.record(
            ModelAttemptEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                attempt=attempt.attempt,
                max_attempts=attempt.max_attempts,
                delay_ms=attempt.delay_ms,
                error_kind=attempt.error_kind,
                status_code=attempt.status_code,
                model=attempt.model,
            )
        )

    def on_degraded(
        self, from_model: str, to_model: str, reason: str, attempts: int
    ) -> None:
        agent = self.agent
        if agent is None:
            return
        agent.record(
            ModelDegradedEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                from_model=from_model,
                to_model=to_model,
                reason=reason,
                attempts=attempts,
            )
        )


@dataclass
class ModelStack:
    """包装好的模型调用栈（实现 ``ModelProvider`` 协议）。

    Attributes:
        provider: 最外层 provider（重试 / 降级包装后的可调用对象）。
        recorder: 事件回调的落点（供 ``bind_agent`` 重新绑定）。
        owners: 持有的 ``ChatCompletionsProvider`` 客户端，由 ``aclose()`` 统一关闭。
    """

    provider: ModelProvider
    recorder: ModelEventRecorder = field(default_factory=ModelEventRecorder)
    owners: tuple[ChatCompletionsProvider, ...] = ()

    def bind_agent(self, agent: AgentHandle) -> None:
        """把后续的尝试 / 降级事件记到这个智能体的日志上（恢复、分叉后重绑）。"""
        self.recorder.bind(agent)

    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        return self.provider.stream(request, cancel)

    async def aclose(self) -> None:
        for owner in self.owners:
            await owner.aclose()


def build_model_stack(config: Config) -> ModelStack:
    """按配置构造模型调用栈：``ChatCompletionsProvider`` + 可选重试 + 可选降级。"""
    policy = RetryPolicy(
        max_attempts=config.retry_max_attempts,
        base_delay=config.retry_base_delay,
    )
    recorder = ModelEventRecorder()
    owners: list[ChatCompletionsProvider] = []

    primary_owner = ChatCompletionsProvider(
        base_url=config.base_url,
        api_key=config.api_key,
        default_model=config.model,
        timeout=config.timeout,
        harness_role=config.harness_role,
    )
    owners.append(primary_owner)
    primary: ModelProvider = RetryingProvider(
        primary_owner, policy, on_attempt=with_model_label(recorder, config.model)
    )

    endpoints: list[FallbackEndpoint] = []
    for fallback_model in config.fallback_models:
        target = FallbackTarget(model=fallback_model)
        fallback_owner = _provider_for(target, config)
        owners.append(fallback_owner)
        endpoints.append(
            FallbackEndpoint(
                model=target.model,
                provider=RetryingProvider(
                    fallback_owner, policy, on_attempt=with_model_label(recorder, target.model)
                ),
            )
        )

    provider: ModelProvider = (
        FallbackProvider(
            primary,
            endpoints,
            primary_model=config.model,
            on_degraded=recorder.on_degraded,
        )
        if endpoints
        else primary
    )
    return ModelStack(provider=provider, recorder=recorder, owners=tuple(owners))


def with_model_label(
    recorder: ModelEventRecorder, default_model: str
) -> Callable[[RetryAttempt], None]:
    """给尝试回调补上模型名：请求没写模型时，用这个端点的默认模型。"""

    def on_attempt(attempt: RetryAttempt) -> None:
        recorder.on_attempt(replace(attempt, model=attempt.model or default_model))

    return on_attempt


def _provider_for(target: FallbackTarget, config: Config) -> ChatCompletionsProvider:
    """由一个降级目标构造客户端；未指定的端点/Key 沿用主配置（同样绕过回环代理）。"""
    return ChatCompletionsProvider(
        base_url=target.base_url if target.base_url is not None else config.base_url,
        api_key=target.api_key if target.api_key is not None else config.api_key,
        default_model=target.model,
        timeout=config.timeout,
        harness_role=config.harness_role,
    )
