"""M6-11 MCP 客户端内核与 stdio 传输。

**每一格都用真实子进程**（`python -m meteor.testing.fake_mcp`）驱动——不是 mock 管道。
验收重点：

* 握手（`server/discover`）、调用、取消、关闭、崩溃五条路径各有用例；
* 进程崩溃后在途请求**立刻**失败（不等超时）；
* 取消不被当成失败：不重试、不记成协议错、`CancelError` 透传；
* stderr 大量输出不死锁；关闭后没有残留孙进程；
* 每个请求都带 `_meta`（协议版本 + 客户端能力）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.mcp import (
    PROTOCOL_VERSION,
    InvalidMessage,
    JsonRpcNotification,
    JsonRpcResponse,
    McpClient,
    McpLegacyServerError,
    McpProtocolError,
    McpServerCrashedError,
    McpTimeoutError,
    McpToolError,
    McpUnsupportedVersionError,
    StdioTransport,
    make_notification,
    make_request,
    parse_message,
)
from meteor.testing.fake_mcp import (
    discover_result,
    load_captures,
    tool_text_result,
    tools_list_result,
    unsupported_version_error,
    write_script,
)

_TOOLS = [
    {"name": "echo", "description": "原样返回", "inputSchema": {"type": "object"}},
    {"name": "add", "description": "两数相加", "inputSchema": {"type": "object"}},
]


def _server(tmp_path: Path, script: list[dict[str, Any]], name: str = "srv") -> tuple[tuple[str, ...], Path]:
    script_path = tmp_path / f"{name}-script.json"
    captures_path = tmp_path / f"{name}-captures.jsonl"
    write_script(script, script_path)
    argv = (
        sys.executable, "-m", "meteor.testing.fake_mcp",
        "--script", str(script_path),
        "--captures", str(captures_path),
    )
    return argv, captures_path


@asynccontextmanager
async def running_client(
    argv: Sequence[str], *, timeout: float = 5.0
) -> AsyncGenerator[McpClient, None]:
    client = McpClient(StdioTransport(argv=tuple(argv)), timeout=timeout)
    try:
        yield client
    finally:
        await client.close()


def _discover() -> dict[str, Any]:
    return {"result": discover_result()}


def _params(capture: Any) -> dict[str, Any]:
    assert capture.message is not None
    params = capture.message.get("params")
    assert isinstance(params, dict)
    return params


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --------------------------------------------------------------------------- #
# 一、握手与正常调用
# --------------------------------------------------------------------------- #


class TestHandshakeAndCalls:
    async def test_discover_then_list_and_call(self, tmp_path: Path) -> None:
        script = [
            {"result": discover_result(instructions="这台服务器只提供 echo 与 add")},
            {"result": tools_list_result(_TOOLS)},
            {"result": tool_text_result("hello")},
        ]
        argv, captures = _server(tmp_path, script)
        async with running_client(argv) as client:
            info = await client.start()
            assert info.name == "fake-mcp"
            assert PROTOCOL_VERSION in info.supported_versions
            assert "tools" in info.capabilities
            assert info.instructions == "这台服务器只提供 echo 与 add"

            tools = await client.list_tools()
            assert [(t.name, t.description) for t in tools] == [
                ("echo", "原样返回"), ("add", "两数相加"),
            ]
            assert tools[0].input_schema == {"type": "object"}

            text = await client.call_tool("echo", {"text": "hi"})
            assert text == "hello"
        # 每个请求都带 _meta（无状态协议的"每请求协商"）
        requests = [c for c in load_captures(captures) if c.kind == "request"]
        assert [c.method for c in requests] == ["server/discover", "tools/list", "tools/call"]
        for capture in requests:
            meta = _params(capture)["_meta"]
            assert meta["io.modelcontextprotocol/protocolVersion"] == PROTOCOL_VERSION
            assert meta["io.modelcontextprotocol/clientCapabilities"] == {}
            assert meta["io.modelcontextprotocol/clientInfo"]["name"] == "meteor"

    async def test_tools_list_follows_next_cursor(self, tmp_path: Path) -> None:
        script = [
            _discover(),
            {"result": tools_list_result([_TOOLS[0]], next_cursor="page-2")},
            {"result": tools_list_result([_TOOLS[1]])},
        ]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            tools = await client.list_tools()
        assert [t.name for t in tools] == ["echo", "add"]

    async def test_version_mismatch_from_error(self, tmp_path: Path) -> None:
        script = [{"error": unsupported_version_error(["2025-11-25"], PROTOCOL_VERSION)}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            with pytest.raises(McpUnsupportedVersionError) as excinfo:
                await client.start()
        assert excinfo.value.supported == ("2025-11-25",)
        assert PROTOCOL_VERSION in str(excinfo.value)

    async def test_version_mismatch_from_discover_result(self, tmp_path: Path) -> None:
        script = [{"result": discover_result(["2025-11-25"])}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            with pytest.raises(McpUnsupportedVersionError) as excinfo:
                await client.start()
        assert excinfo.value.supported == ("2025-11-25",)

    async def test_legacy_server_is_reported_not_accepted(self, tmp_path: Path) -> None:
        """对端只认识 legacy 的 ``initialize``：对 ``server/discover`` 回 -32601 → 明确报错。"""
        script = [{"type": "fault", "fault": "unknown_method"}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            with pytest.raises(McpLegacyServerError) as excinfo:
                await client.start()
        message = str(excinfo.value)
        assert "legacy" in message and PROTOCOL_VERSION in message

    async def test_generic_discover_failure_fails_loudly_with_the_version(
        self, tmp_path: Path
    ) -> None:
        """矩阵第 4 行：握手 / 发现失败（普通协议错误）→ 明确失败并说明版本，不静默降级。

        规范口径：认得的 modern 错误（-32022）说明对端是 modern；其它任何错误都说明
        "没法按 2026-07-28 建立会话"——多半是 legacy 服务器，也可能是它启动就坏了。
        """
        script = [{"type": "fault", "fault": "handshake_error"}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            with pytest.raises(McpLegacyServerError) as excinfo:
                await client.start()
        message = str(excinfo.value)
        assert PROTOCOL_VERSION in message and "不做回退" in message

    async def test_server_notifications_are_recorded(self) -> None:
        """对端发来的通知（如 ``notifications/progress``）记进 ``notifications``，不影响在途请求。"""
        # 客户端的请求 id 从 0 起（`_next_id` 初值 0），所以这里配 0 / 1
        transport = _StubTransport({
            "server/discover": [
                json.dumps({"jsonrpc": "2.0", "id": 0, "result": discover_result()}),
            ],
            "tools/list": [
                # 处理这个请求时先发一条通知，再回响应——通知不该打断在途请求
                json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": "t1", "progress": 1}}),
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": tools_list_result(_TOOLS)}),
            ],
        })
        client = McpClient(transport, timeout=5.0)  # type: ignore[arg-type]
        try:
            await client.start()
            tools = await client.list_tools()
        finally:
            await client.close()
        assert [tool.name for tool in tools] == ["echo", "add"]
        assert client.notifications == ["notifications/progress"]


class _StubTransport:
    """**收到请求才回话**的假传输——只为测读循环的**通知**分支（真服务器不发通知）。

    不能"一上来就把所有预设行吐完"：读循环会把还没发出去的请求的响应当成
    "晚到的响应"丢掉（那正是它该做的），于是后续请求永远等不到回复。
    """

    def __init__(self, replies: dict[str, list[str]]) -> None:
        self._replies = {method: list(lines) for method, lines in replies.items()}
        self._ready: asyncio.Queue[str] = asyncio.Queue()
        self.returncode: int | None = None
        self.stderr_tail = ""

    async def start(self) -> None:
        return None

    async def read_line(self) -> str | None:
        return await self._ready.get()

    async def write_line(self, text: str) -> None:
        payload = json.loads(text)
        for line in self._replies.get(str(payload.get("method")), []):
            self._ready.put_nowait(line)

    async def wait(self) -> int:
        return 0

    async def close(self, *, grace: float = 0.0) -> None:
        self.returncode = 0


class TestErrorsAreClassified:
    async def test_unknown_method_is_a_protocol_error(self, tmp_path: Path) -> None:
        script = [_discover(), {"type": "fault", "fault": "unknown_method"}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            with pytest.raises(McpProtocolError) as excinfo:
                await client.list_tools()
        assert excinfo.value.code == -32601
        assert not isinstance(excinfo.value, McpToolError)

    async def test_tool_not_found_is_a_protocol_error(self, tmp_path: Path) -> None:
        script = [_discover(), {"type": "fault", "fault": "tool_not_found"}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            with pytest.raises(McpProtocolError) as excinfo:
                await client.call_tool("nope")
        assert excinfo.value.code == -32602
        assert "Unknown tool" in str(excinfo.value)
        assert not isinstance(excinfo.value, McpToolError)

    async def test_tool_error_is_a_tool_error_not_a_protocol_error(self, tmp_path: Path) -> None:
        script = [
            _discover(),
            {"type": "fault", "fault": "tool_error", "text": "磁盘满了"},
        ]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            with pytest.raises(McpToolError) as excinfo:
                await client.call_tool("echo")
        assert excinfo.value.text == "磁盘满了"
        assert not isinstance(excinfo.value, McpProtocolError)

    async def test_result_type_input_required_is_refused(self, tmp_path: Path) -> None:
        script = [
            _discover(),
            {"result": {"resultType": "input_required", "inputRequests": []}},
        ]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            with pytest.raises(McpProtocolError, match="input_required"):
                await client.call_tool("echo")


# --------------------------------------------------------------------------- #
# 二、超时、崩溃、取消
# --------------------------------------------------------------------------- #


class TestTimeoutCrashCancel:
    async def test_timeout_sends_cancelled_and_raises(self, tmp_path: Path) -> None:
        script = [_discover(), {"type": "fault", "fault": "timeout", "seconds": 0.5}]
        argv, captures = _server(tmp_path, script)
        started = time.perf_counter()
        async with running_client(argv, timeout=0.05) as client:
            await client.start()
            with pytest.raises(McpTimeoutError) as excinfo:
                await client.call_tool("echo")
            elapsed = time.perf_counter() - started
        assert elapsed < 0.45, "超时应该立刻抛出，不等对端"
        assert excinfo.value.method == "tools/call"
        await asyncio.sleep(0.05)
        notes = [c for c in load_captures(captures) if c.kind == "notification"]
        assert any(
            c.method == "notifications/cancelled" and _params(c).get("requestId") is not None
            for c in notes
        ), "超时后必须给对端发 notifications/cancelled"

    async def test_crash_fails_in_flight_request_immediately(self, tmp_path: Path) -> None:
        """进程崩了：在途请求**立刻**失败（带退出码），不悬空等超时。"""
        script = [_discover(), {"type": "fault", "fault": "crash", "exit_code": 7}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv, timeout=10.0) as client:
            await client.start()
            started = time.perf_counter()
            with pytest.raises(McpServerCrashedError) as excinfo:
                await client.call_tool("echo")
            elapsed = time.perf_counter() - started
        assert elapsed < 2.0, "崩溃后不该等 10 秒超时"
        assert excinfo.value.exit_code == 7

    async def test_crash_fails_all_pending_requests(self, tmp_path: Path) -> None:
        script = [_discover(), {"type": "fault", "fault": "crash", "exit_code": 1}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv, timeout=10.0) as client:
            await client.start()
            first = asyncio.create_task(client.call_tool("echo"))
            second = asyncio.create_task(client.call_tool("add"))
            results = await asyncio.gather(first, second, return_exceptions=True)
        assert all(isinstance(r, McpServerCrashedError) for r in results)

    async def test_cancel_wins_over_timeout(self, tmp_path: Path) -> None:
        """取消与超时同时具备条件时**取消优先**，且只报一种原因。"""
        script = [_discover(), {"type": "fault", "fault": "timeout", "seconds": 0.3}]
        argv, captures = _server(tmp_path, script)
        token = CancelToken()
        token.cancel("用户按下 Ctrl-C")
        async with running_client(argv, timeout=5.0) as client:
            await client.start()
            with pytest.raises(CancelError) as excinfo:
                # 超时 0.01 秒与"已取消"同时成立——必须报取消，不报超时
                await client.call_tool("echo", timeout=0.01, cancel=token)
        assert excinfo.value.reason == "用户按下 Ctrl-C"
        assert not isinstance(excinfo.value, McpTimeoutError)
        await asyncio.sleep(0.05)
        notes = [c for c in load_captures(captures) if c.kind == "notification"]
        assert any(
            c.method == "notifications/cancelled"
            and _params(c).get("reason") == "用户按下 Ctrl-C"
            for c in notes
        )

    async def test_cancel_during_wait_propagates_cancel_error(self, tmp_path: Path) -> None:
        script = [_discover(), {"type": "fault", "fault": "timeout", "seconds": 0.5}]
        argv, _ = _server(tmp_path, script)
        token = CancelToken()
        async with running_client(argv, timeout=5.0) as client:
            await client.start()
            asyncio.get_running_loop().call_later(0.05, token.cancel, "取消")
            with pytest.raises(CancelError):
                await client.call_tool("echo", cancel=token)

    async def test_garbage_stdout_is_recorded_not_fatal(self, tmp_path: Path) -> None:
        script = [
            _discover(),
            {"type": "fault", "fault": "garbage_stdout", "text": "LOG: hello", "tool_text": "ok"},
        ]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            assert await client.call_tool("echo") == "ok"
            assert client.stray_lines == ["LOG: hello"]

    async def test_stderr_flood_does_not_deadlock(self, tmp_path: Path) -> None:
        """stderr 灌几千行：不由后台任务读走的话会塞满管道、服务器卡死。"""
        script = [
            _discover(),
            {"type": "fault", "fault": "stderr_flood", "lines": 3000, "tool_text": "survived"},
        ]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv, timeout=10.0) as client:
            await client.start()
            assert await client.call_tool("echo") == "survived"
            assert client.transport.stderr_tail != "", "stderr 应该被读进有界缓冲"

    async def test_oversized_single_line_is_readable(self, tmp_path: Path) -> None:
        """单行 200k 字符：StreamReader 默认 64 KiB 会当场抛错——limit 提到了 8 MiB。"""
        script = [_discover(), {"type": "fault", "fault": "oversized", "size": 200_000}]
        argv, _ = _server(tmp_path, script)
        async with running_client(argv) as client:
            await client.start()
            text = await client.call_tool("echo")
        assert len(text) == 200_000


# --------------------------------------------------------------------------- #
# 三、关闭：幂等、之后不能再用、孙进程被清掉
# --------------------------------------------------------------------------- #


_SPAWN_GRANDCHILD = (
    "import subprocess, sys, time\n"
    "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(str(grand.pid))\n"
    "time.sleep(120)\n"
)


class TestClose:
    async def test_close_is_idempotent_and_later_calls_fail(self, tmp_path: Path) -> None:
        script = [_discover(), {"result": tool_text_result("ok")}]
        argv, _ = _server(tmp_path, script)
        client = McpClient(StdioTransport(argv=argv), timeout=2.0)
        await client.start()
        await client.close()
        await client.close()  # 幂等
        with pytest.raises(McpServerCrashedError):
            await client.call_tool("echo")

    async def test_close_kills_grandchildren(self, tmp_path: Path) -> None:
        """关 stdin + 宽限后还不退 → 清进程组：孙进程也不能变孤儿。"""
        script = tmp_path / "spawn_grandchild.py"
        script.write_text(_SPAWN_GRANDCHILD, encoding="utf-8")
        pidfile = tmp_path / "grandchild.pid"
        transport = StdioTransport(argv=(sys.executable, str(script), str(pidfile)))
        await transport.start()
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text(encoding="utf-8").strip():
                break
            await asyncio.sleep(0.05)
        grandchild = int(pidfile.read_text(encoding="utf-8"))
        assert _pid_alive(grandchild)

        await transport.close(grace=0.05)

        for _ in range(200):
            if not _pid_alive(grandchild):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(grandchild), "孙进程还活着——进程组没清干净"

    async def test_graceful_close_lets_a_cooperative_server_exit(self, tmp_path: Path) -> None:
        script = [_discover()]
        argv, _ = _server(tmp_path, script)
        transport = StdioTransport(argv=argv)
        await transport.start()
        await transport.close(grace=2.0)
        assert transport.returncode == 0, "关了 stdin 之后服务器应该自己退（退出码 0）"


# --------------------------------------------------------------------------- #
# 四、JSON-RPC 帧的纯函数
# --------------------------------------------------------------------------- #


class TestJsonRpcFrames:
    def test_request_and_notification_roundtrip(self) -> None:
        request = json.loads(make_request(1, "tools/call", {"name": "echo"}))
        assert request == {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"},
        }
        note = json.loads(make_notification("notifications/cancelled", {"requestId": 1}))
        assert "id" not in note
        assert note["method"] == "notifications/cancelled"

    def test_parse_response_and_notification(self) -> None:
        response = parse_message('{"jsonrpc":"2.0","id":3,"result":{"ok":true}}')
        assert isinstance(response, JsonRpcResponse) and response.ok
        assert response.result == {"ok": True}

        error = parse_message('{"jsonrpc":"2.0","id":4,"error":{"code":-32602,"message":"x"}}')
        assert isinstance(error, JsonRpcResponse) and not error.ok
        assert error.error is not None and error.error.code == -32602

        note = parse_message('{"jsonrpc":"2.0","method":"notifications/progress","params":{}}')
        assert isinstance(note, JsonRpcNotification)
        assert note.method == "notifications/progress"

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "[]",
            '"str"',
            '{"id":1,"result":1}',  # 缺 jsonrpc
            '{"jsonrpc":"1.0","id":1,"result":1}',
            '{"jsonrpc":"2.0","id":1}',  # 既没 result 也没 error
            '{"jsonrpc":"2.0","id":1,"result":1,"error":{"code":1,"message":"x"}}',
            '{"jsonrpc":"2.0","id":null,"result":1}',  # id 为 null
            '{"jsonrpc":"2.0","id":1,"error":{"code":"x","message":"y"}}',
            '{"jsonrpc":"2.0","id":1,"method":"x"}',  # 带 id 的"请求"——服务器不该发
            '{"jsonrpc":"2.0","method":5}',
        ],
    )
    def test_invalid_frames_are_reported_not_raised(self, raw: str) -> None:
        parsed = parse_message(raw)
        assert isinstance(parsed, InvalidMessage)
        assert parsed.raw == raw and parsed.reason
