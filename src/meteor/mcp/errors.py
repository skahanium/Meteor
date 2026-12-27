"""MCP 的错误分类（M6-11）。

**为什么分四类而不是一个异常**：它们的"应对方式"不同——

* **协议错误**（`McpProtocolError`）：对端回的 JSON-RPC ``error``（未知方法、参数不合法、
  版本不支持……）或帧本身不合法。调用方该看 ``code`` / ``message``；
* **工具执行错误**（`McpToolError`）：``result.isError = true``。**不是协议错误**——
  它要交回模型看（模型能据此自我纠正），而协议错误不该被当成工具结果喂进去；
* **超时**（`McpTimeoutError`）：等太久——已经发了 `notifications/cancelled`；
* **进程崩溃**（`McpServerCrashedError`）：子进程退出了/管道断了——**在途请求立刻失败**，
  不悬空等超时。

协作取消（``CancelError``）**不在这里**：它不是失败，原样向上抛（M5 的同款纪律——
取消绝不重试、不降级、不被包装成别的东西）。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "McpError",
    "McpProtocolError",
    "McpUnsupportedVersionError",
    "McpLegacyServerError",
    "McpToolError",
    "McpTimeoutError",
    "McpServerCrashedError",
]


class McpError(Exception):
    """MCP 相关失败的基类。"""


class McpProtocolError(McpError):
    """对端回的 JSON-RPC 错误，或帧本身不合法。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        data: Any = None,
        method: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data
        self.method = method


class McpUnsupportedVersionError(McpProtocolError):
    """对端不支持我们说的协议版本（``-32022``）——把"它支持什么"带出来。"""

    def __init__(
        self, requested: str, supported: tuple[str, ...], *, message: str = ""
    ) -> None:
        super().__init__(
            message
            or (
                f"对端不支持 MCP 协议版本 {requested}；它支持的是："
                + ("、".join(supported) if supported else "（没有列出）")
            ),
            code=-32022,
            data={"supported": list(supported), "requested": requested},
        )
        self.requested = requested
        self.supported = supported


class McpLegacyServerError(McpError):
    """对端是慢半拍的 legacy 服务器（≤2025-11-25：没有 ``server/discover``）。

    M6 只支持 ``2026-07-28``（无状态）；不做 dual-era 回退——**如实失败**，
    不假装能连上。
    """


class McpToolError(McpError):
    """工具执行失败（``result.isError = true``）——要交回模型看的那种。"""

    def __init__(self, text: str) -> None:
        super().__init__(text or "工具执行失败")
        self.text = text


class McpTimeoutError(McpError):
    """等回复超时（已发 ``notifications/cancelled``）。"""

    def __init__(self, method: str, timeout: float) -> None:
        super().__init__(f"MCP 请求 {method!r} 超时（{timeout:g} 秒）——已通知对端取消")
        self.method = method
        self.timeout = timeout


class McpServerCrashedError(McpError):
    """子进程崩溃 / 管道断开——在途请求立刻失败。"""

    def __init__(self, message: str, *, exit_code: int | None = None, stderr_tail: str = "") -> None:
        detail = message
        if exit_code is not None:
            detail += f"（退出码 {exit_code}）"
        if stderr_tail:
            detail += f"；stderr 末尾：{stderr_tail}"
        super().__init__(detail)
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail
