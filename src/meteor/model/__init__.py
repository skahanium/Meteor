"""模型层：统一 ModelProvider 接口与 Chat Completions（DeepSeek）适配器。

按原则 5（所有外部通信走一个门），这是 Meteor 唯一发起模型网络请求的模块。
"""

from meteor.model.base import (
    ModelConnectionError,
    ModelError,
    ModelHTTPError,
    ModelProvider,
    ModelStreamError,
    ModelTimeoutError,
)
from meteor.model.chat_completions import (
    ChatCompletionsProvider,
    HarnessRoleMode,
    build_payload,
    is_loopback_url,
    parse_usage,
)

__all__ = [
    "ModelProvider",
    "ModelError",
    "ModelHTTPError",
    "ModelStreamError",
    "ModelTimeoutError",
    "ModelConnectionError",
    "ChatCompletionsProvider",
    "HarnessRoleMode",
    "build_payload",
    "is_loopback_url",
    "parse_usage",
]
