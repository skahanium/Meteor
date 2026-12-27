"""MCP 客户端内核（M6-11）：请求/响应匹配、``server/discover``、``tools/list``、``tools/call``、
取消、超时与崩溃检测。

**协议版本是 ``2026-07-28``（无状态）**：没有 ``initialize`` 握手——每个请求在 ``_meta`` 里带
``io.modelcontextprotocol/protocolVersion`` 与 ``io.modelcontextprotocol/clientCapabilities``；
启动先调 ``server/discover``（服务端必须实现）拿 ``supportedVersions`` / ``capabilities``；
版本不被支持时对端回 ``-32022``，我们把它变成 ``McpUnsupportedVersionError``。
对端如果是 legacy（≤2025-11-25，只会 ``initialize``）：它不认识 ``server/discover``，
我们**如实报错**（``McpLegacyServerError``），不做 dual-era 回退。

**四类失败分开**（见 ``errors.py``）：协议错 / 工具错 / 超时 / 进程崩溃。
**取消不是失败**：``CancelError`` 原样向上抛——取消时不重试、不降级，
但会给对端发一条 ``notifications/cancelled``。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Any

from meteor import __version__
from meteor.cancel import CancelError, CancelToken
from meteor.mcp.errors import (
    McpLegacyServerError,
    McpProtocolError,
    McpServerCrashedError,
    McpTimeoutError,
    McpToolError,
    McpUnsupportedVersionError,
)
from meteor.mcp.jsonrpc import (
    InvalidMessage,
    JsonRpcNotification,
    JsonRpcResponse,
    make_notification,
    make_request,
    parse_message,
)

__all__ = [
    "PROTOCOL_VERSION",
    "DEFAULT_REQUEST_TIMEOUT",
    "MAX_TOOL_PAGES",
    "McpTool",
    "McpServerInfo",
    "McpClient",
]

#: 本客户端说的协议版本（见 M6-10 调研）。**只支持这一个**——不做 dual-era 回退。
PROTOCOL_VERSION = "2026-07-28"

#: 单次请求（含 discover / list / call）的默认超时秒数。**拍的，待实测调整**。
DEFAULT_REQUEST_TIMEOUT = 30.0

#: ``tools/list`` 最多跟多少页 ``nextCursor``（防对端给个循环游标）。
MAX_TOOL_PAGES = 100


@dataclass(frozen=True)
class McpTool:
    """服务器宣告的一个工具（还没适配成 ``tools.Tool``——那是 M6-12 的事）。"""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class McpServerInfo:
    """``server/discover`` 告诉我们的事。"""

    name: str
    version: str
    supported_versions: tuple[str, ...]
    capabilities: dict[str, Any]
    instructions: str = ""


class McpClient:
    """一个 MCP 服务器的协议客户端。``start()`` 之前不能用；``close()`` 之后不能再用。"""

    def __init__(
        self,
        transport: Any,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        client_name: str = "meteor",
        client_version: str = __version__,
    ) -> None:
        self.transport = transport
        self.timeout = timeout
        self._client_name = client_name
        self._client_version = client_version

        self._next_id = 0
        self._pending: dict[int | str, asyncio.Future[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._closed = False

        #: 解析不了的行（协议违规）——**保留原文供调试**；不影响在途请求。
        self.stray_lines: list[str] = []
        #: 对端发来的通知的方法名（如 ``notifications/progress``）。
        self.notifications: list[str] = []
        self.server_info: McpServerInfo | None = None

    # -- 生命周期 ---------------------------------------------------------- #

    async def start(self) -> McpServerInfo:
        """启动传输 + 读循环 + ``server/discover``；返回服务器信息。"""
        if self._reader is not None:
            raise RuntimeError("McpClient 已经启动过")
        await self.transport.start()
        self._reader = asyncio.create_task(self._read_loop())

        try:
            raw = await self._request("server/discover", {"_meta": self._meta()})
        except McpProtocolError as exc:
            if exc.code == -32022:
                supported = _supported_from_data(exc.data)
                raise McpUnsupportedVersionError(PROTOCOL_VERSION, supported) from exc
            # 规范的口径：**认得的 modern 错误**（如 -32022）说明对端是 modern；
            # 其它任何错误都说明"没法按 2026-07-28 建立会话"——多半是 legacy 服务器
            # （≤2025-11-25，用 initialize 握手），也可能是它启动就坏了。两种都如实失败，
            # **不做 dual-era 回退**（M6 只支持一个版本）。
            raise McpLegacyServerError(
                f"对端没有按 {PROTOCOL_VERSION} 的方式回应 server/discover"
                + f"（{exc.code}：{exc}）——它可能是 2025-11-25 及更早的 legacy 服务器"
                + "（用 initialize 握手），也可能启动失败；"
                + f"本客户端只支持 {PROTOCOL_VERSION}，不做回退。"
            ) from exc

        self.server_info = _parse_discover(raw)
        return self.server_info

    async def close(self) -> None:
        """关掉：在途请求立刻失败 → 停读循环 → 关传输（含进程组清理）。幂等。"""
        if self._closed:
            return
        self._closed = True
        self._fail_all(
            McpServerCrashedError("MCP 客户端已关闭", exit_code=self.transport.returncode)
        )
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None
        with contextlib.suppress(Exception):
            await self.transport.close()

    # -- 协议方法 ---------------------------------------------------------- #

    async def list_tools(self) -> tuple[McpTool, ...]:
        """``tools/list``：跟着 ``nextCursor`` 取完（不跟的话服务器工具多时会静默丢后半截）。"""
        tools: list[McpTool] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(MAX_TOOL_PAGES):
            params: dict[str, Any] = {"_meta": self._meta()}
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._request("tools/list", params)
            _ensure_complete(result, "tools/list")
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise McpProtocolError("tools/list 的 result 里没有 tools 数组", method="tools/list")
            tools.extend(_parse_tool(entry) for entry in result["tools"])

            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                return tuple(tools)
            if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                raise McpProtocolError(
                    "tools/list 的 nextCursor 非法或成环", method="tools/list"
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise McpProtocolError(
            f"tools/list 翻了 {MAX_TOOL_PAGES} 页还没到底——拒绝继续跟游标",
            method="tools/list",
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        cancel: CancelToken | None = None,
    ) -> str:
        """``tools/call``：返回文本内容。工具执行错误（``isError``）抛 ``McpToolError``。"""
        params = {"name": name, "arguments": arguments or {}, "_meta": self._meta()}
        result = await self._request("tools/call", params, timeout=timeout, cancel=cancel)
        _ensure_complete(result, "tools/call")
        text, is_error = _extract_content(result, name)
        if is_error:
            raise McpToolError(text)
        return text

    # -- 内部：请求/响应匹配 ------------------------------------------------ #

    def _meta(self) -> dict[str, Any]:
        """每个请求都要带的 ``_meta``（2026-07-28 无状态协议的"每请求协商"）。"""
        return {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {
                "name": self._client_name,
                "version": self._client_version,
            },
        }

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float | None = None,
        cancel: CancelToken | None = None,
    ) -> Any:
        if self._closed or self._reader is None:
            raise McpServerCrashedError("MCP 连接未启动或已关闭")
        request_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = fut
        try:
            try:
                await self.transport.write_line(make_request(request_id, method, params))
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise McpServerCrashedError(
                    f"写请求失败：{exc}",
                    exit_code=self.transport.returncode,
                    stderr_tail=self.transport.stderr_tail,
                ) from exc
            return await self._wait(
                request_id, method, fut,
                self.timeout if timeout is None else timeout,
                cancel,
            )
        finally:
            self._pending.pop(request_id, None)

    async def _wait(
        self,
        request_id: int,
        method: str,
        fut: asyncio.Future[Any],
        timeout: float,
        cancel: CancelToken | None,
    ) -> Any:
        """等回复：回复 / 取消 / 超时 三者赛跑。**取消优先**，且只报一种原因。"""
        cancel_waiter: asyncio.Future[Any] | None = None
        if cancel is not None:
            cancel_waiter = asyncio.ensure_future(cancel.wait())
        waiters: set[asyncio.Future[Any]] = {fut}
        if cancel_waiter is not None:
            waiters.add(cancel_waiter)
        try:
            done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if cancel_waiter is not None and cancel_waiter in done:
                reason = cancel_waiter.result() or "cancelled"
                _consume(fut)
                await self._send_cancelled(request_id, reason)
                raise CancelError(reason)
            if fut in done:
                return fut.result()
            _consume(fut)
            await self._send_cancelled(request_id, f"timeout after {timeout:g}s")
            raise McpTimeoutError(method, timeout)
        finally:
            if cancel_waiter is not None:
                if not cancel_waiter.done():
                    cancel_waiter.cancel()
                _consume(cancel_waiter)

    async def _send_cancelled(self, request_id: int, reason: str) -> None:
        """尽力而为地通知对端取消——写失败说明连接已经坏了，不改变这一次要报的错。"""
        with contextlib.suppress(Exception):
            await self.transport.write_line(
                make_notification(
                    "notifications/cancelled", {"requestId": request_id, "reason": reason}
                )
            )

    async def _read_loop(self) -> None:
        """读 stdout 的循环：响应按 id 分给等待者，通知记下来，垃圾行进 ``stray_lines``。"""
        while True:
            try:
                line = await self.transport.read_line()
            except asyncio.CancelledError:
                raise
            except (ValueError, OSError) as exc:
                # 单行超过上限或管道出错：流已经不可信，让在途请求失败。
                self._fail_all(
                    McpProtocolError(f"读取对端输出失败：{exc}", method="")
                )
                return
            if line is None:
                exit_code = await self._exit_code()
                self._fail_all(
                    McpServerCrashedError(
                        "MCP 服务器已退出（标准输出关闭）",
                        exit_code=exit_code,
                        stderr_tail=self.transport.stderr_tail,
                    )
                )
                return

            message = parse_message(line)
            if isinstance(message, InvalidMessage):
                # 协议违规：**保留原文供调试**，跳过这一行继续读——不让一条垃圾行
                # 判整条连接死刑（真实服务器偶尔往 stdout 打日志）；真没回复由超时兜底。
                self.stray_lines.append(message.raw)
                continue
            if isinstance(message, JsonRpcNotification):
                self.notifications.append(message.method)
                continue
            assert isinstance(message, JsonRpcResponse)
            fut = self._pending.pop(message.id, None)
            if fut is None or fut.done():
                continue  # 晚到的响应（已取消或已超时）：忽略
            if message.ok:
                fut.set_result(message.result)
            else:
                assert message.error is not None
                fut.set_exception(_protocol_error(message.error))

    async def _exit_code(self) -> int | None:
        """stdout 关了之后尽量拿到退出码（给错误消息用；等不到就返回 ``None``）。"""
        try:
            return await asyncio.wait_for(self.transport.wait(), timeout=1.0)
        except (asyncio.TimeoutError, Exception):
            return self.transport.returncode

    def _fail_all(self, exc: BaseException) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)


# --------------------------------------------------------------------------- #
# 纯函数：结果解析
# --------------------------------------------------------------------------- #


def _supported_from_data(data: Any) -> tuple[str, ...]:
    if isinstance(data, dict) and isinstance(data.get("supported"), list):
        return tuple(item for item in data["supported"] if isinstance(item, str))
    return ()


def _ensure_complete(result: Any, method: str) -> None:
    """``resultType``：缺失按 ``"complete"``（legacy 兼容）；``input_required`` 我们不支持。"""
    if isinstance(result, dict):
        result_type = result.get("resultType")
        if result_type is not None and result_type != "complete":
            raise McpProtocolError(
                f"{method} 回了 resultType={result_type!r}——本客户端不支持 MRTR（input_required）",
                method=method,
            )


def _parse_discover(raw: Any) -> McpServerInfo:
    if not isinstance(raw, dict):
        raise McpProtocolError("server/discover 的 result 不是对象", method="server/discover")
    _ensure_complete(raw, "server/discover")
    versions = raw.get("supportedVersions")
    if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
        raise McpProtocolError(
            "server/discover 的 result 缺少 supportedVersions 字符串列表",
            method="server/discover",
        )
    if PROTOCOL_VERSION not in versions:
        raise McpUnsupportedVersionError(PROTOCOL_VERSION, tuple(versions))
    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, dict):
        raise McpProtocolError(
            "server/discover 的 result 缺少 capabilities 对象", method="server/discover"
        )
    name, version = "?", "?"
    meta = raw.get("_meta")
    if isinstance(meta, dict):
        info = meta.get("io.modelcontextprotocol/serverInfo")
        if isinstance(info, dict):
            name = str(info.get("name", "?"))
            version = str(info.get("version", "?"))
    instructions = raw.get("instructions")
    return McpServerInfo(
        name=name,
        version=version,
        supported_versions=tuple(versions),
        capabilities=dict(capabilities),
        instructions=instructions if isinstance(instructions, str) else "",
    )


def _parse_tool(entry: Any) -> McpTool:
    if not isinstance(entry, dict):
        raise McpProtocolError("tools/list 的工具条目不是对象", method="tools/list")
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise McpProtocolError("tools/list 的工具缺少 name", method="tools/list")
    schema = entry.get("inputSchema")
    if not isinstance(schema, dict):
        raise McpProtocolError(f"工具 {name!r} 缺少 inputSchema 对象", method="tools/list")
    description = entry.get("description")
    return McpTool(
        name=name,
        description=description if isinstance(description, str) else "",
        input_schema=schema,
    )


def _extract_content(result: Any, tool_name: str) -> tuple[str, bool]:
    """把 ``tools/call`` 的 ``content`` 摊平成文本；返回 ``(text, isError)``。"""
    if not isinstance(result, dict):
        raise McpProtocolError("tools/call 的 result 不是对象", method="tools/call")
    content = result.get("content")
    if not isinstance(content, list):
        raise McpProtocolError(
            f"工具 {tool_name!r} 的 tools/call 结果里没有 content 数组", method="tools/call"
        )
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            parts.append("[无法解析的内容块]")
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        else:
            parts.append(f"[{kind} 内容块，本客户端不展开]")
    return "\n".join(parts), result.get("isError") is True


def _protocol_error(error: Any) -> McpProtocolError:
    """把响应里的 ``error`` 对象变成异常；``-32022`` 单列（带 ``supported``）。"""
    message = f"{error.message}（code {error.code}）"
    if error.code == -32022:
        return McpUnsupportedVersionError(
            PROTOCOL_VERSION, _supported_from_data(error.data), message=message
        )
    return McpProtocolError(message, code=error.code, data=error.data)


def _consume(fut: asyncio.Future[Any]) -> None:
    """把已完成 future 的异常取走，免得 asyncio 报 "exception was never retrieved"。"""
    if fut.done() and not fut.cancelled():
        with contextlib.suppress(BaseException):
            fut.exception()
