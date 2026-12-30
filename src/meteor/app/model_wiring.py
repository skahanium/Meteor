"""模型调用栈装配：重试 → 降级 + 事件记账（M5-3 / M5-4）。

``model/`` 层按架构纪律不导入 ``agent/`` / ``context/``，所以重试与降级的记账
通过回调注入：这里把回调绑定到当前智能体的日志（``AgentHandle.record``），
写出 ``ModelAttemptEvent`` / ``ModelDegradedEvent``。

``ModelStack`` 本身实现了 ``ModelProvider`` 协议，并额外提供 ``bind_agent()``：
恢复 / 分叉 / TUI ``/fork`` 之后，同一套包装器要记到**新**智能体的日志上，
由 ``session_wiring`` 统一重新绑定，避免事件写进旧分支。``with_agent(agent)``
给派生出的子智能体一份独立事件绑定的视图（M7-5）：``build_model_stack`` 构造
的栈会按子智能体的 recorder 重建重试 / 降级包装链，子智能体的 ``model_attempt`` /
``model_degraded`` 记到子智能体日志上，不混进父的日志。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from typing import Any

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

__all__ = [
    "ModelEventRecorder",
    "ModelStack",
    "build_model_stack",
    "replace_model_stack",
    "with_model_label",
]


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
    #: 按给定 recorder 重建包装链的工厂（``build_model_stack`` 提供）。
    #: 外层重试 / 降级包装器的回调是在构造时绑定 recorder 的——只换
    #: ``ModelStack.recorder`` 字段不会改掉已绑定的回调，所以 ``with_agent`` 必须
    #: 连同 provider 包装链一起重建，才能让子智能体的事件记到子智能体日志上。
    _provider_factory: Callable[[ModelEventRecorder], ModelProvider] | None = field(
        default=None, repr=False, compare=False
    )

    def bind_agent(self, agent: AgentHandle) -> None:
        """把后续的尝试 / 降级事件记到这个智能体的日志上（恢复、分叉后重绑）。"""
        self.recorder.bind(agent)

    def with_agent(self, agent: AgentHandle) -> ModelStack:
        """返回一个绑定到 ``agent`` 的视图（**共享**底层客户端与调用方）。

        委派派生出的子智能体沿用父的模型栈时用它（``agent/inheritance.py`` 走
        duck typing 调用）：每个智能体的尝试 / 降级事件要记到**自己的**日志上，
        不能共用父的 ``recorder``（否则子智能体的 ``model_attempt`` 会写成父的事件）。
        有 ``_provider_factory`` 时按子智能体的 recorder **重建整条重试/降级包装链**
        （回调绑定在包装器内部，只换字段是假绑定）；没有工厂的手工栈只能共享
        provider。``owners`` 仍由原栈统一关闭——这个视图不拥有它们。
        """
        recorder = ModelEventRecorder(agent=agent)
        provider = (
            self._provider_factory(recorder)
            if self._provider_factory is not None
            else self.provider
        )
        return ModelStack(
            provider=provider,
            recorder=recorder,
            owners=(),
            _provider_factory=self._provider_factory,
        )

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
    fallback_owners: list[tuple[str, ChatCompletionsProvider]] = []
    for fallback_model in config.fallback_models:
        target = FallbackTarget(model=fallback_model)
        fallback_owner = _provider_for(target, config)
        owners.append(fallback_owner)
        fallback_owners.append((target.model, fallback_owner))

    def make_provider(rec: ModelEventRecorder) -> ModelProvider:
        primary: ModelProvider = RetryingProvider(
            primary_owner, policy, on_attempt=with_model_label(rec, config.model)
        )
        endpoints = [
            FallbackEndpoint(
                model=fallback_model,
                provider=RetryingProvider(
                    fallback_owner, policy, on_attempt=with_model_label(rec, fallback_model)
                ),
            )
            for fallback_model, fallback_owner in fallback_owners
        ]
        return (
            FallbackProvider(
                primary,
                endpoints,
                primary_model=config.model,
                on_degraded=rec.on_degraded,
            )
            if endpoints
            else primary
        )

    provider = make_provider(recorder)
    return ModelStack(
        provider=provider,
        recorder=recorder,
        owners=tuple(owners),
        _provider_factory=make_provider,
    )


async def replace_model_stack(
    root: AgentHandle,
    config: Config,
    *,
    model_override: str | None = None,
) -> ModelStack:
    """按新配置重建整棵树的模型栈并热替换（TUI ``/keys use`` 等空闲切换用）。

    替换范围：根句柄与**原本是 ``ModelStack`` 的全部后代**（保留各自的事件
    recorder 绑定，用 ``with_agent`` 重建包装链）；自定义 provider（测试桩等）
    保持不动。``model_override`` 非空时把根与全部后代的 ``spec.model`` 一并更新
    （``delegate`` 与装配器读 ``spec.model``）。旧栈在切换成功后关闭；构建或
    替换失败时关闭新栈并保持旧栈不动。

    Returns:
        新装配好的 ``ModelStack``（调用方持有并负责最终关闭）。
    """
    new_stack = build_model_stack(config)
    try:
        new_stack.bind_agent(root)
        old_root_model = root.model
        root.model = new_stack
        for node in _iter_descendants(root):
            if isinstance(node.model, ModelStack):
                node.model = new_stack.with_agent(node)
        if model_override:
            for node in (root, *_iter_descendants(root)):
                node.spec = replace(node.spec, model=model_override)
    except BaseException:
        await new_stack.aclose()
        raise
    old_stack = old_root_model if isinstance(old_root_model, ModelStack) else None
    if old_stack is not None and old_stack is not new_stack:
        await old_stack.aclose()
    return new_stack


def _iter_descendants(root: AgentHandle) -> list[AgentHandle]:
    """整棵树的后代句柄（先序，不含根）。"""
    found: list[AgentHandle] = []
    stack: list[Any] = list(getattr(root, "children", ()) or ())
    while stack:
        node = stack.pop(0)
        found.append(node)
        stack.extend(getattr(node, "children", ()) or ())
    return found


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
