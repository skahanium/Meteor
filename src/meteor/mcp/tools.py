"""MCP 工具 → ``tools.Tool`` 适配（M6-12）。

三件事钉死：

1. **命名空间化**：``mcp__<server>__<tool>``——避免与内置工具重名；
2. **``ToolAccess`` 默认 opaque**（``action="unknown"``）：判定只能 ask / deny；
   配置里显式映射 ``path_args`` 后才变成精确判定（``action`` = read / write / exec）；
3. **schema 原样用，但先过关键字白名单**：校验器不认识的关键字在**注册时**明确报错，
   不静默放过——静默放过等于模型拿到一份与实际校验行为不符的说明书。

执行就是一次 ``client.call_tool``：四类失败（协议错 / 工具错 / 超时 / 崩溃）都转成
``ToolResult(is_error=True)`` 并保留可读原因；``CancelError`` 原样向上抛（取消不是失败）。

**走的就是同一条管道**：本模块只产出普通的 ``Tool``，校验 → 权限 → 执行 → 截断 → 记账
全在 ``tools/pipeline.py`` 里，没有一行"如果是 MCP 工具就……"的分支。
"""

from __future__ import annotations

import time
from typing import Any

from meteor.cancel import CancelError
from meteor.mcp.client import McpClient
from meteor.mcp.client import McpTool as RemoteTool
from meteor.mcp.errors import (
    McpError,
    McpProtocolError,
    McpServerCrashedError,
    McpTimeoutError,
    McpToolError,
)
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.validate import unsupported_keywords
from meteor.types import McpToolCallEvent

__all__ = [
    "MCP_TOOL_PREFIX",
    "McpToolRegistrationError",
    "McpToolSchemaError",
    "namespaced_name",
    "make_mcp_tool",
]

#: 工具名前缀：``mcp__<server>__<tool>``。
MCP_TOOL_PREFIX = "mcp__"


class McpToolRegistrationError(ValueError):
    """一个 MCP 工具注册不上（schema 不支持 / path_args 不在 schema 里 / 重名）。

    **装载期错误**：大声报出来并让启动失败——不静默跳过（跳过等于模型看得到
    服务器、却拿不到那个工具，谁也不知道少了什么）。
    """


class McpToolSchemaError(McpToolRegistrationError):
    """服务器的 ``inputSchema`` 用了校验器不认识的关键字（注册时明确报错）。"""


def namespaced_name(server: str, tool: str) -> str:
    """`mcp__<server>__<tool>`——命名空间化，避免与内置工具重名。"""
    return f"{MCP_TOOL_PREFIX}{server}__{tool}"


def make_mcp_tool(
    *,
    server: str,
    remote: RemoteTool,
    client: McpClient,
    access: ToolAccess,
    timeout: float | None = None,
) -> Tool:
    """把一个远端的 MCP 工具包成普通的 ``tools.Tool``。"""
    full_name = namespaced_name(server, remote.name)
    problems = unsupported_keywords(remote.input_schema)
    if problems:
        raise McpToolSchemaError(
            f"MCP 工具 {full_name} 的 inputSchema 用了校验器不支持的关键字："
            + "、".join(problems)
            + "——不静默放过（模型会拿到一份与实际校验不符的说明书）"
        )

    description = (remote.description or "").strip() or f"MCP 工具 {remote.name}"
    if access.opaque:
        description += (
            "（来自 MCP 服务器 "
            + server
            + "；默认需要人工批准——在 config.toml 里给它映射 path_args 可免批）"
        )

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        started = time.perf_counter()
        metadata = {"mcp_server": server, "mcp_tool": remote.name}
        try:
            text = await client.call_tool(
                remote.name, args, timeout=timeout, cancel=ctx.cancel
            )
        except CancelError as exc:
            _record(ctx, server, remote.name, ok=False, error_kind="cancelled",
                    error=str(exc), started=started)
            raise
        except McpToolError as exc:
            _record(ctx, server, remote.name, ok=False, error_kind="tool",
                    error=exc.text, started=started)
            return ToolResult(
                content=f"错误：MCP 工具 {full_name} 执行失败：{exc.text}",
                is_error=True,
                metadata=metadata,
            )
        except McpTimeoutError as exc:
            _record(ctx, server, remote.name, ok=False, error_kind="timeout",
                    error=str(exc), started=started)
            return ToolResult(
                content=f"错误：MCP 工具 {full_name} 超时——{exc}",
                is_error=True,
                metadata=metadata,
            )
        except McpProtocolError as exc:
            _record(ctx, server, remote.name, ok=False, error_kind="protocol",
                    error=str(exc), started=started)
            return ToolResult(
                content=f"错误：MCP 工具 {full_name} 的协议错误：{exc}",
                is_error=True,
                metadata=metadata,
            )
        except McpServerCrashedError as exc:
            _record(ctx, server, remote.name, ok=False, error_kind="crashed",
                    error=str(exc), started=started)
            return ToolResult(
                content=(
                    f"错误：MCP 服务器 {server!r} 不可用——{exc}。"
                    "这台服务器的工具此刻都调不通（重启会话可重新启动它）。"
                ),
                is_error=True,
                metadata=metadata,
            )
        except McpError as exc:  # 兜底：新的 MCP 错误别漏网变裸异常
            _record(ctx, server, remote.name, ok=False, error_kind="error",
                    error=str(exc), started=started)
            return ToolResult(
                content=f"错误：MCP 工具 {full_name} 失败：{exc}",
                is_error=True,
                metadata=metadata,
            )

        _record(ctx, server, remote.name, ok=True, started=started)
        return ToolResult(content=text, metadata=metadata)

    return Tool(
        name=full_name,
        description=description,
        parameters=remote.input_schema,
        execute=execute,
        access=access,
    )


def _record(
    ctx: ToolContext,
    server: str,
    tool: str,
    *,
    ok: bool,
    started: float,
    error_kind: str = "",
    error: str = "",
) -> None:
    if ctx.record is None:
        return
    ctx.record(
        McpToolCallEvent(
            agent_id=ctx.agent_id,
            parent_id=ctx.parent_id,
            server=server,
            tool=tool,
            ok=ok,
            error_kind=error_kind,
            error=error,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    )
