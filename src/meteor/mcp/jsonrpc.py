"""JSON-RPC 2.0 的帧：构造与解析（M6-11）。

stdio 的帧格式是**一行一条消息**（``\\n`` 分隔、不得内嵌换行）——所以这里是
"字符串 ↔ 帧"的纯函数，不碰进程、不碰事件循环，可以单独测。

三种消息：

* **请求**：有 ``id`` + ``method`` → 等一个响应；
* **响应**：有 ``id`` + 恰好一个 ``result`` 或 ``error``；
* **通知**：有 ``method``、**没有 ``id``** → 不需要响应。

解析不认识的帧（不是 JSON、``jsonrpc`` 不是 ``"2.0"``、缺字段、``id`` 为 null 的响应等）
一律返回 ``InvalidMessage``——**不抛异常**：调用方决定怎么处理（客户端把它记成"协议异常"
保留原文供调试，继续读下一行）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

__all__ = [
    "JsonRpcError",
    "JsonRpcResponse",
    "JsonRpcNotification",
    "InvalidMessage",
    "make_request",
    "make_notification",
    "parse_message",
]

#: JSON-RPC 2.0 要求的版本字段值。
JSONRPC_VERSION = "2.0"


@dataclass(frozen=True)
class JsonRpcError:
    """JSON-RPC 错误对象 ``{code, message, data?}``。"""

    code: int
    message: str
    data: Any = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            payload["data"] = self.data
        return payload


@dataclass(frozen=True)
class JsonRpcResponse:
    """对端对某个请求的响应（``result`` 或 ``error`` 恰有一个）。"""

    id: int | str
    result: Any = None
    error: JsonRpcError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class JsonRpcNotification:
    """对端发来的通知（没有 id、不需要回应）——如 ``notifications/progress``。"""

    method: str
    params: dict[str, Any] | None = None


@dataclass(frozen=True)
class InvalidMessage:
    """解析不了的行（保留原文供调试）。"""

    raw: str
    reason: str


def make_request(request_id: int | str, method: str, params: dict[str, Any] | None = None) -> str:
    """构造一条请求的 JSON 文本（**不带换行**——写的时候调用方自己加 ``\\n``）。"""
    payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def make_notification(method: str, params: dict[str, Any] | None = None) -> str:
    """构造一条通知的 JSON 文本（没有 ``id`` → 不需要响应）。"""
    payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if params is not None:
        payload["params"] = params
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse_message(raw: str) -> JsonRpcResponse | JsonRpcNotification | InvalidMessage:
    """把一行文本解析成响应 / 通知；不认识就返回 ``InvalidMessage``（不抛异常）。"""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return InvalidMessage(raw, f"不是 JSON：{exc}")

    if not isinstance(payload, dict):
        return InvalidMessage(raw, f"不是 JSON 对象（{type(payload).__name__}）")
    if payload.get("jsonrpc") != JSONRPC_VERSION:
        return InvalidMessage(raw, f"jsonrpc 字段不是 {JSONRPC_VERSION!r}")

    method = payload.get("method")
    if method is not None:
        if not isinstance(method, str) or not method:
            return InvalidMessage(raw, "method 必须是非空字符串")
        if "id" in payload:
            # 服务器不得向客户端发请求（stdio 规范）；带 id 的 method 帧我们不处理。
            return InvalidMessage(raw, "收到带 id 的请求——MCP 服务器不应向客户端发请求")
        params = payload.get("params")
        if params is not None and not isinstance(params, dict):
            return InvalidMessage(raw, "通知的 params 必须是对象")
        return JsonRpcNotification(method=method, params=params)

    if "id" not in payload:
        return InvalidMessage(raw, "既没有 method 也没有 id")
    request_id = payload.get("id")
    if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
        return InvalidMessage(raw, "响应的 id 必须是整数或字符串")

    has_result = "result" in payload
    has_error = "error" in payload
    if has_result == has_error:
        return InvalidMessage(raw, "响应必须恰好有 result 或 error 之一")
    if has_result:
        return JsonRpcResponse(id=request_id, result=payload["result"])

    error = payload["error"]
    if not isinstance(error, dict):
        return InvalidMessage(raw, "error 必须是对象")
    code = error.get("code")
    message = error.get("message")
    if isinstance(code, bool) or not isinstance(code, int) or not isinstance(message, str):
        return InvalidMessage(raw, "error 必须含整数 code 与字符串 message")
    return JsonRpcResponse(id=request_id, error=JsonRpcError(code, message, error.get("data")))
