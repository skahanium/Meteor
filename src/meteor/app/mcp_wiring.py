"""MCP 接线（M6-12）：按配置启动服务器、把工具一次性注册进工具表、子进程按 ``bash`` 同款收紧。

三条纪律：

* **一次注册、运行期不变**（Q12）：启动时 ``server/discover`` → ``tools/list`` →
  注册进 ``ToolRegistry``；之后不再动态增删（``listChanged`` 我们声明 ``false``，
  服务器中途加工具要重启会话）；
* **默认 opaque**（Q13）：没在配置里声明路径语义的工具一律 ``action="unknown" + opaque``
  → 判定只能 ask / deny；
* **服务器子进程与 ``bash`` 同类**：``child_env`` 白名单收窄 + ``policy_for`` 沙箱包装
  （与 ``tools/shell.py`` 的 ``apply_sandbox`` 同一套；不因为"它是个工具服务器"就放宽）。

**连接失败不是致命错误**：记一条 ``McpServerEvent(ok=False)``、横幅如实说明、
会话照常继续（只是那台服务器的工具不在表里）——与沙箱降级同款：如实记录、不静默。
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, cast

from meteor.agent.handle import AgentHandle
from meteor.config import Config, McpServerConfig
from meteor.mcp.client import DEFAULT_REQUEST_TIMEOUT, McpClient
from meteor.mcp.errors import McpError
from meteor.mcp.stdio import StdioTransport
from meteor.mcp.tools import (
    McpToolRegistrationError,
    make_mcp_tool,
    namespaced_name,
)
from meteor.sandbox.policy import policy_for
from meteor.tools.base import ToolAccess
from meteor.tools.shell import child_env_from
from meteor.types import AccessAction, McpServerEvent

__all__ = [
    "McpRuntime",
    "McpServerSummary",
    "close_mcp",
    "wire_mcp",
]


@dataclass(frozen=True)
class McpServerSummary:
    """一台服务器的连接结果（给横幅与 ``--json`` 之外的人看）。"""

    name: str
    ok: bool
    tools: int = 0
    error: str = ""


@dataclass
class McpRuntime:
    """启动起来的 MCP 服务器客户端集合。由装配处放到 ``agent.mcp``，会话结束时 ``aclose``。"""

    clients: tuple[McpClient, ...] = ()
    servers: tuple[McpServerSummary, ...] = ()
    warnings: list[str] = field(default_factory=list)

    @property
    def tool_count(self) -> int:
        return sum(server.tools for server in self.servers if server.ok)

    async def aclose(self) -> None:
        """关掉全部服务器（逐个；一个关失败不影响其余的关）。"""
        for client in self.clients:
            try:
                await client.close()
            except Exception:  # noqa: BLE001 —— 收尾失败不该打断别的客户端关闭
                continue
        self.clients = ()


async def close_mcp(agent: AgentHandle) -> None:
    """会话收尾：把挂在这个句柄上的 MCP 运行时关掉（没有就是空操作）。"""
    runtime = getattr(agent, "mcp", None)
    if runtime is not None:
        await runtime.aclose()
        agent.mcp = None


async def wire_mcp(agent: AgentHandle, config: Config) -> McpRuntime:
    """按配置启动 MCP 服务器并注册工具；返回运行时。

    配了服务器时运行时**先挂上 ``agent.mcp`` 再逐台启动**——装载期失败
    （某台服务器的工具注册抛 ``McpToolRegistrationError``）时，已经启动的服务器
    由这里的异常路径关掉，``async_main`` 的 ``finally`` 再兜一次。
    **没有配置任何服务器时直接返回空运行时，且不挂 ``agent.mcp``**（什么都不做）。
    """
    if not config.mcp:
        return McpRuntime()

    workspace = agent.spec.boundary.workspace
    runtime = McpRuntime()
    agent.mcp = runtime  # 先挂上：中途抛错时收尸的人找得到它

    try:
        for server in config.mcp:
            started = time.perf_counter()
            argv = _wrapped_argv(agent, server)
            env = {**child_env_from(os.environ), **dict(server.env)}
            transport = StdioTransport(argv=argv, env=env, cwd=workspace)
            client = McpClient(transport, timeout=server.timeout or DEFAULT_REQUEST_TIMEOUT)

            try:
                await client.start()
                remote_tools = await client.list_tools()
            except (McpError, OSError, asyncio.TimeoutError) as exc:
                message = f"{type(exc).__name__}: {exc}"
                await _safe_close(client)
                agent.record(
                    McpServerEvent(
                        agent_id=agent.id,
                        parent_id=agent.parent_id,
                        server=server.name,
                        ok=False,
                        error=message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                    )
                )
                runtime.servers = runtime.servers + (
                    McpServerSummary(server.name, False, error=message),
                )
                runtime.warnings.append(f"MCP 服务器 {server.name!r} 连接失败：{message}")
                continue

            # **注册工具之前**就把客户端记进运行时：注册抛错时它已经在收尸名单里。
            runtime.clients = runtime.clients + (client,)

            registered, notes = _register_tools(agent, server, client, remote_tools)
            runtime.warnings.extend(notes)
            agent.record(
                McpServerEvent(
                    agent_id=agent.id,
                    parent_id=agent.parent_id,
                    server=server.name,
                    ok=True,
                    tools=registered,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            )
            runtime.servers = runtime.servers + (
                McpServerSummary(server.name, True, tools=registered),
            )
            if registered == 0:
                # 一个工具都没注册上（全被收窄掉 / schema 不支持）——不白养一个进程
                await _safe_close(client)
                runtime.clients = tuple(item for item in runtime.clients if item is not client)
    except BaseException:
        # 装载期失败：把已经启动的服务器关掉再抛——子进程是独立进程组，
        # 不关就会变成孤儿（M6-13 修的泄漏）。
        await runtime.aclose()
        agent.mcp = None
        raise

    return runtime


def _register_tools(
    agent: AgentHandle,
    server: McpServerConfig,
    client: McpClient,
    remote_tools: tuple[Any, ...],
) -> tuple[int, list[str]]:
    """把一台服务器的工具注册进 ``agent.tools``；返回 ``(注册数, 警告)``。"""
    notes: list[str] = []
    selected = list(remote_tools)

    if server.allowed_tools is not None:
        wanted = set(server.allowed_tools)
        offered = {tool.name for tool in selected}
        missing = sorted(wanted - offered)
        if missing:
            notes.append(
                f"MCP 服务器 {server.name!r} 的 allowed_tools 里有它没提供的工具：{'、'.join(missing)}"
            )
        selected = [tool for tool in selected if tool.name in wanted]

    overrides = {override.name: override for override in server.tools}
    unknown_overrides = sorted(set(overrides) - {tool.name for tool in selected})
    if unknown_overrides:
        notes.append(
            f"MCP 服务器 {server.name!r} 的 [[mcp.tools]] 里写了它没提供的工具："
            + "、".join(unknown_overrides)
        )

    registered = 0
    for remote in selected:
        override = overrides.get(remote.name)
        access = (
            ToolAccess(action=cast(AccessAction, override.action), path_args=override.path_args)
            if override is not None
            else ToolAccess(action="unknown", opaque=True)
        )
        full_name = namespaced_name(server.name, remote.name)
        try:
            tool = make_mcp_tool(
                server=server.name,
                remote=remote,
                client=client,
                access=access,
                timeout=server.timeout,
            )
            agent.tools.register(tool)
        except McpToolRegistrationError:
            raise  # 已经是装满层错误（如 schema 关键字不支持）——保留原类型
        except ValueError as exc:
            # path_args 不在 schema 里 / 与已有工具重名：
            # **装载期错误**——大声失败，不静默跳过（跳过等于模型少了一个工具没人知道）。
            raise McpToolRegistrationError(f"MCP 工具 {full_name} 注册失败：{exc}") from exc
        registered += 1
    return registered, notes


def _wrapped_argv(agent: AgentHandle, server: McpServerConfig) -> tuple[str, ...]:
    """子进程命令：有沙箱就按 ``policy_for`` 包一层（与 ``bash`` 的 ``apply_sandbox`` 同款）。

    策略由**判定器的边界**生成（工作区可写、宪法层 deny、临时目录可写）——
    不是工具自报；服务器子进程与 ``bash`` 拿的是同一份策略。
    """
    engine = agent.engine
    sandbox = agent.sandbox_provider
    if engine is None or sandbox is None:
        return server.command
    policy = policy_for(
        agent.spec.boundary,
        extra_roots=tuple(getattr(engine, "extra_roots", ())),
        constitutional_extra=tuple(getattr(engine, "constitutional_extra", ())),
    )
    return tuple(sandbox.wrap(server.command, policy=policy))


async def _safe_close(client: McpClient) -> None:
    try:
        await client.close()
    except Exception:  # noqa: BLE001 —— 清理失败不该掩盖真正的错误
        return
