"""模型提供者协议与统一异常体系。

注意取消不属于 ``ModelError``：用户或智能体树触发的取消统一抛出 ``meteor.cancel.CancelError``，
避免上层重试逻辑（M5）把主动取消当成网络故障去重试。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol

from meteor.cancel import CancelToken
from meteor.types import ModelRequest, ModelStreamEvent

__all__ = [
    "ModelProvider",
    "ModelError",
    "ModelHTTPError",
    "ModelStreamError",
    "ModelTimeoutError",
    "ModelConnectionError",
]


class ModelError(Exception):
    """模型调用失败的基类（不包含协作取消）。"""


class ModelHTTPError(ModelError):
    """模型端点返回了非 2xx HTTP 状态码（如 401 / 429 / 500）。

    ``headers`` 保留响应头（大小写按服务端原样）；读取响应头请用
    ``header(name)``（大小写不敏感），它供重试策略读取 ``Retry-After``。
    默认空字典，旧调用方无需改动。
    """

    def __init__(
        self,
        status_code: int,
        body: Any,
        message: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.body = body
        self.headers: dict[str, str] = dict(headers) if headers else {}
        detail = message or _extract_error_message(body) or f"HTTP {status_code}"
        super().__init__(f"模型请求失败（HTTP {status_code}）：{detail}")

    def header(self, name: str, default: str | None = None) -> str | None:
        """按 HTTP 头名称**大小写不敏感**取值（如 ``header("Retry-After")``）。"""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return default


class ModelStreamError(ModelError):
    """SSE 流格式非法或流式响应异常中断。"""


class ModelTimeoutError(ModelError):
    """模型请求超时。"""


class ModelConnectionError(ModelError):
    """无法连接到模型端点或底层网络中断。"""


class ModelProvider(Protocol):
    """Harness 与模型之间的唯一协议接缝（ADR-0002 / 解耦地图 #2）。"""

    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        """流式调用模型，逐块产出 ``ModelStreamEvent``，末尾以 ``MessageDone`` 结束。"""
        ...


def _extract_error_message(body: Any) -> str | None:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
        if isinstance(body.get("message"), str):
            return body["message"]
    if isinstance(body, str) and body.strip():
        return body.strip()[:200]
    return None
