"""MCP（Model Context Protocol）客户端：stdio 传输 + 协议内核 + 工具适配（M6-11 / M6-12）。

只做 **stdio**、只做 **tools**（Q14 / Q15）：

* ``jsonrpc.py``：JSON-RPC 2.0 帧的构造与解析（纯函数）；
* ``errors.py``：四类失败分开（协议错 / 工具错 / 超时 / 进程崩溃）；
* ``stdio.py``：子进程启动、按行收发、stderr 单独收、优雅关闭 + 进程组清理；
* ``client.py``：``server/discover`` → ``tools/list`` → ``tools/call``，取消/超时/崩溃检测；
* ``tools.py``：把远端工具适配成 ``tools.Tool``（命名空间化、默认 opaque、schema 校验）。

依赖方向（架构守卫）：``mcp/`` 只依赖 ``types`` / ``cancel`` / ``permission`` / ``sandbox`` /
``tools``，不导入 ``agent`` / ``app`` / ``context``；**不 import ``httpx``**（只做 stdio）。
"""

from meteor.mcp.client import (
    DEFAULT_REQUEST_TIMEOUT,
    PROTOCOL_VERSION,
    McpClient,
    McpServerInfo,
    McpTool,
)
from meteor.mcp.errors import (
    McpError,
    McpLegacyServerError,
    McpProtocolError,
    McpServerCrashedError,
    McpTimeoutError,
    McpToolError,
    McpUnsupportedVersionError,
)
from meteor.mcp.jsonrpc import (
    InvalidMessage,
    JsonRpcError,
    JsonRpcNotification,
    JsonRpcResponse,
    make_notification,
    make_request,
    parse_message,
)
from meteor.mcp.stdio import StdioTransport
from meteor.mcp.tools import (
    MCP_TOOL_PREFIX,
    McpToolRegistrationError,
    McpToolSchemaError,
    make_mcp_tool,
    namespaced_name,
)

__all__ = [
    "DEFAULT_REQUEST_TIMEOUT",
    "PROTOCOL_VERSION",
    "McpClient",
    "McpServerInfo",
    "McpTool",
    "McpError",
    "McpProtocolError",
    "McpUnsupportedVersionError",
    "McpLegacyServerError",
    "McpToolError",
    "McpTimeoutError",
    "McpServerCrashedError",
    "JsonRpcError",
    "JsonRpcResponse",
    "JsonRpcNotification",
    "InvalidMessage",
    "make_request",
    "make_notification",
    "parse_message",
    "StdioTransport",
    "MCP_TOOL_PREFIX",
    "McpToolRegistrationError",
    "McpToolSchemaError",
    "make_mcp_tool",
    "namespaced_name",
]
