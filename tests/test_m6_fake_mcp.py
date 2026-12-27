"""M6-10 假 MCP 服务器（stdio）：握手、故障注入与剧本往返。

每个用例都把假服务器当**真实子进程**跑（``python -m meteor.testing.fake_mcp``），
用一段独立的 JSON-RPC 驱动去说协议——**不是自己测自己**（直接调它的内部函数不算数）。
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from meteor.testing.fake_mcp import (
    FAULTS,
    LEGACY_PROTOCOL_VERSION,
    PROTOCOL_VERSION,
    discover_result,
    export_script,
    initialize_result,
    load_captures,
    load_script,
    parse_script,
    roundtrip_check,
    serve,
    tool_text_result,
    tools_list_result,
    unsupported_version_error,
    write_script,
)

_TOOLS = [
    {"name": "echo", "description": "原样返回", "inputSchema": {"type": "object"}},
    {"name": "add", "description": "两数相加", "inputSchema": {"type": "object"}},
]


class FakeMcpProc:
    """把假服务器当子进程跑，并提供一个最小的 JSON-RPC 客户端。"""

    def __init__(self, tmp_path: Path, script: list[dict[str, Any]], name: str = "mcp") -> None:
        self.script_path = tmp_path / f"{name}-script.json"
        self.captures_path = tmp_path / f"{name}-captures.jsonl"
        write_script(script, self.script_path)
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "meteor.testing.fake_mcp",
                "--script", str(self.script_path),
                "--captures", str(self.captures_path),
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self._lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self._id = 0

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._lines.put(line.rstrip("\n"))
        self._lines.put("")  # EOF 哨兵

    def next_line(self, timeout: float = 5.0) -> str | None:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        return None if line == "" else line

    def send_raw(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def send_request(self, method: str, params: dict[str, Any] | None = None) -> int:
        self._id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        self.send_raw(json.dumps(message))
        return self._id

    def read_reply(self, request_id: int, timeout: float = 5.0) -> tuple[list[str], dict[str, Any]]:
        """读到匹配 ``request_id`` 的 JSON 回复为止；途中的非 JSON 行单独返回。"""
        garbage: list[str] = []
        while True:
            line = self.next_line(timeout=timeout)
            assert line is not None, f"等请求 {request_id} 的回复超时"
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                garbage.append(line)
                continue
            assert payload.get("id") == request_id, f"回复的 id 不对：{payload!r}"
            return garbage, payload

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.read_reply(self.send_request(method, params))[1]

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send_raw(json.dumps(message))

    def finish(self, timeout: float = 5.0) -> int:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        return self.proc.wait(timeout=timeout)

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def __enter__(self) -> FakeMcpProc:
        return self

    def __exit__(self, *exc_info: object) -> None:
        try:
            if self.proc.poll() is None and self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 —— 清理失败不该掩盖测试本身的失败
            self.kill()

    def raw_captures(self) -> list[dict[str, Any]]:
        if not self.captures_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.captures_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


_MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0.1.0"},
}


class TestHappyPath:
    def test_modern_flow_discover_list_call(self, tmp_path: Path) -> None:
        """现行 2026-07-28：没有握手——``server/discover`` → ``tools/list`` → ``tools/call``。"""
        script = [
            {"result": discover_result()},
            {"result": tools_list_result(_TOOLS)},
            {"result": tool_text_result("hello")},
        ]
        with FakeMcpProc(tmp_path, script) as server:
            discovered = server.request("server/discover", {"_meta": _MODERN_META})
            result = discovered["result"]
            assert result["resultType"] == "complete"
            assert PROTOCOL_VERSION in result["supportedVersions"]
            assert set(result["capabilities"]) == {"tools"}, "M6 只声明 tools 能力"
            assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"]

            listed = server.request("tools/list", {"_meta": _MODERN_META})
            assert [t["name"] for t in listed["result"]["tools"]] == ["echo", "add"]
            assert listed["result"]["resultType"] == "complete"
            assert listed["result"]["ttlMs"] >= 0 and listed["result"]["cacheScope"] in (
                "public", "private",
            )

            called = server.request(
                "tools/call", {"name": "echo", "arguments": {"text": "hi"}, "_meta": _MODERN_META}
            )
            assert called["result"] == {
                "resultType": "complete",
                "content": [{"type": "text", "text": "hello"}],
                "isError": False,
            }

            assert server.finish() == 0

        captures = server.raw_captures()
        assert [c["method"] for c in captures] == ["server/discover", "tools/list", "tools/call"]
        assert all(c["reply"] for c in captures)

    def test_legacy_initialize_flow_is_still_playable(self, tmp_path: Path) -> None:
        """握手时代（≤2025-11-25）也能演——用来测客户端"撞上 legacy 服务器"的路径。"""
        script = [
            {"result": initialize_result()},
            {"result": tools_list_result(_TOOLS, result_type=None, ttl_ms=None, cache_scope=None)},
            {"result": tool_text_result("hello", result_type=None)},
        ]
        with FakeMcpProc(tmp_path, script) as server:
            init = server.request(
                "initialize",
                {"protocolVersion": LEGACY_PROTOCOL_VERSION, "capabilities": {},
                 "clientInfo": {"name": "test", "version": "0"}},
            )
            assert init["result"]["protocolVersion"] == LEGACY_PROTOCOL_VERSION
            assert "resultType" not in init["result"], "legacy 结果没有 resultType"

            server.notify("notifications/initialized")

            listed = server.request("tools/list")
            assert [t["name"] for t in listed["result"]["tools"]] == ["echo", "add"]
            assert "resultType" not in listed["result"]

            called = server.request("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
            assert called["result"] == {
                "content": [{"type": "text", "text": "hello"}], "isError": False,
            }

            assert server.finish() == 0

        captures = server.raw_captures()
        assert [c["kind"] for c in captures] == ["request", "notification", "request", "request"]
        assert captures[1]["method"] == "notifications/initialized"
        assert captures[1]["reply"] is None, "通知不该有响应"


class TestFaults:
    """八种故障各一个独立用例。"""

    def test_handshake_error(self, tmp_path: Path) -> None:
        """握手 / 发现失败：legacy 是 ``initialize`` 回错误；modern 是 ``server/discover`` 回错误。"""
        with FakeMcpProc(tmp_path, [{"type": "fault", "fault": "handshake_error"}]) as s:
            reply = s.request("server/discover", {"_meta": _MODERN_META})
            assert reply["error"]["code"] == -32603
            assert "handshake failed" in reply["error"]["message"]
            assert "result" not in reply

    def test_unsupported_protocol_version_error(self, tmp_path: Path) -> None:
        """modern 的版本协商：不支持的版本回 ``-32022``，``data`` 里列出支持的版本。"""
        step = {"error": unsupported_version_error([PROTOCOL_VERSION], "1900-01-01")}
        with FakeMcpProc(tmp_path, [step]) as s:
            reply = s.request("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion":
                                                       "1900-01-01"}})
            assert reply["error"]["code"] == -32022
            assert reply["error"]["data"] == {
                "supported": [PROTOCOL_VERSION], "requested": "1900-01-01",
            }

    def test_unknown_method(self, tmp_path: Path) -> None:
        with FakeMcpProc(tmp_path, [{"type": "fault", "fault": "unknown_method"}]) as s:
            reply = s.request("resources/list")
            assert reply["error"]["code"] == -32601
            assert "Method not found" in reply["error"]["message"]

    def test_tool_not_found(self, tmp_path: Path) -> None:
        with FakeMcpProc(tmp_path, [{"type": "fault", "fault": "tool_not_found"}]) as s:
            reply = s.request("tools/call", {"name": "nope", "arguments": {}})
            assert reply["error"]["code"] == -32602
            assert "Unknown tool: nope" in reply["error"]["message"]

    def test_tool_error_is_a_result_not_a_protocol_error(self, tmp_path: Path) -> None:
        """工具执行错误走 ``result.isError``——不是 JSON-RPC 的 ``error`` 字段。"""
        with FakeMcpProc(tmp_path, [{"type": "fault", "fault": "tool_error"}]) as s:
            reply = s.request("tools/call", {"name": "echo", "arguments": {}})
            assert "error" not in reply
            assert reply["result"]["isError"] is True
            assert reply["result"]["content"][0]["type"] == "text"
            assert reply["result"]["content"][0]["text"]

    def test_timeout_means_no_reply(self, tmp_path: Path) -> None:
        script = [{"type": "fault", "fault": "timeout", "seconds": 0.3}]
        with FakeMcpProc(tmp_path, script) as s:
            s.send_request("tools/list")
            assert s.next_line(timeout=0.1) is None, "超时故障期间不该有任何回复"
            assert s.finish() == 0

    def test_crash_exits_with_the_given_code(self, tmp_path: Path) -> None:
        script = [{"type": "fault", "fault": "crash", "exit_code": 3}]
        with FakeMcpProc(tmp_path, script) as s:
            s.send_request("tools/list")
            assert s.next_line(timeout=0.3) is None
            assert s.proc.wait(timeout=5) == 3
        captures = s.raw_captures()
        assert len(captures) == 1 and captures[0]["fault"] == "crash"

    def test_oversized_output(self, tmp_path: Path) -> None:
        script = [{"type": "fault", "fault": "oversized", "size": 5000}]
        with FakeMcpProc(tmp_path, script) as s:
            reply = s.request("tools/call", {"name": "echo", "arguments": {}})
            assert len(reply["result"]["content"][0]["text"]) == 5000
            assert s.finish() == 0

    def test_garbage_stdout_line_then_normal_reply(self, tmp_path: Path) -> None:
        script = [{"type": "fault", "fault": "garbage_stdout",
                   "text": "LOG: starting", "tool_text": "ok"}]
        with FakeMcpProc(tmp_path, script) as s:
            request_id = s.send_request(
                "tools/call", {"name": "echo", "arguments": {}}
            )
            garbage, reply = s.read_reply(request_id)
            assert garbage == ["LOG: starting"]
            assert reply["result"]["content"][0]["text"] == "ok"


    def test_stderr_flood_writes_to_stderr_then_replies(self, tmp_path: Path) -> None:
        """stderr 灌 N 行之后照常回复（stderr 不影响 stdout 的帧）。"""
        script = [{"type": "fault", "fault": "stderr_flood", "lines": 50, "tool_text": "ok"}]
        with FakeMcpProc(tmp_path, script) as s:
            reply = s.request("tools/call", {"name": "echo", "arguments": {}})
            assert reply["result"]["content"][0]["text"] == "ok"
            assert s.finish() == 0
        raw = s.raw_captures()
        assert len(raw) == 1 and raw[0]["fault"] == "stderr_flood"
        assert raw[0]["fault_params"]["lines"] == 50


class TestProtocolErrorsAndScript:
    def test_unparseable_line_gets_parse_error(self, tmp_path: Path) -> None:
        with FakeMcpProc(tmp_path, []) as s:
            s.send_raw("this is not json")
            line = s.next_line()
            assert line is not None
            reply = json.loads(line)
            assert reply["id"] is None and reply["error"]["code"] == -32700
        assert s.raw_captures()[0]["kind"] == "parse_error"

    def test_message_without_a_method_is_invalid_request(self, tmp_path: Path) -> None:
        with FakeMcpProc(tmp_path, [{"result": tools_list_result(_TOOLS)}]) as s:
            s.send_raw(json.dumps({"jsonrpc": "2.0", "id": 7}))
            line = s.next_line()
            assert line is not None
            reply = json.loads(line)
            assert reply["id"] == 7 and reply["error"]["code"] == -32600
            # 不消耗剧本步骤：下一条合法请求仍然拿到剧本的第 1 步
            assert s.request("tools/list")["result"]["tools"] == _TOOLS
        kinds = [c["kind"] for c in s.raw_captures()]
        assert kinds == ["invalid_request", "request"], "缺 method 的请求不算一次剧本步骤"

    def test_script_exhausted_is_loud(self, tmp_path: Path) -> None:
        with FakeMcpProc(tmp_path, []) as s:
            reply = s.request("tools/list")
            assert reply["error"]["code"] == -32603
            assert "script exhausted" in reply["error"]["message"]

    def test_notifications_do_not_consume_steps(self, tmp_path: Path) -> None:
        script = [
            {"result": initialize_result()},
            {"result": tools_list_result(_TOOLS)},
        ]
        with FakeMcpProc(tmp_path, script) as s:
            assert "result" in s.request("initialize", {})
            s.notify("notifications/initialized")
            s.notify("notifications/cancelled", {"requestId": 1, "reason": "test"})
            assert "result" in s.request("tools/list")
            assert s.finish() == 0


class TestScriptRoundTrip:
    def test_roundtrip_is_lossless(self, tmp_path: Path) -> None:
        script = [
            {"result": initialize_result()},
            {"result": tools_list_result(_TOOLS)},
            {"result": tool_text_result("hello")},
            {"type": "fault", "fault": "tool_error", "text": "炸了"},
            {"error": {"code": -32602, "message": "bad params"}},
            {"type": "fault", "fault": "oversized", "size": 100},
            {"type": "fault", "fault": "garbage_stdout", "text": "noise", "tool_text": "ok"},
            {"type": "fault", "fault": "handshake_error", "code": -32600, "message": "bad"},
            {"type": "fault", "fault": "unknown_method"},
            {"type": "fault", "fault": "tool_not_found"},
        ]
        with FakeMcpProc(tmp_path, script) as s:
            for _ in range(len(script)):
                request_id = s.send_request(
                    "tools/call", {"name": "echo", "arguments": {}}
                )
                s.read_reply(request_id)  # 会跳过 garbage_stdout 的垃圾行
            assert s.finish() == 0

        captures = load_captures(s.captures_path)
        assert len(captures) == len(script)
        assert roundtrip_check(captures, parse_script(script)) == []
        assert roundtrip_check(captures) == []

    def test_roundtrip_reports_a_changed_script(self, tmp_path: Path) -> None:
        script = [{"result": tool_text_result("hello")}]
        with FakeMcpProc(tmp_path, script) as s:
            assert "result" in s.request("tools/call", {"name": "echo", "arguments": {}})
            assert s.finish() == 0
        captures = load_captures(s.captures_path)
        problems = roundtrip_check(captures, parse_script([{"result": tool_text_result("改过了")}]))
        assert problems and "第 1 步" in problems[0]

    def test_roundtrip_without_script_compares_against_the_captures(self, tmp_path: Path) -> None:
        """不传剧本时不是"自己比自己"：抓包里缺了回应的那条请求必须被报出来。"""
        script = [{"result": tool_text_result("hello")}]
        with FakeMcpProc(tmp_path, script) as s:
            assert "result" in s.request("tools/call", {"name": "echo", "arguments": {}})
            assert s.finish() == 0
        captures = load_captures(s.captures_path)
        assert roundtrip_check(captures) == [], "正常抓包往返无损"

        # 把回应抹掉（模拟一条只进不出的坏抓包）——往返检查必须发现步数对不上
        captures[0].reply = None
        problems = roundtrip_check(captures)
        assert problems and "只导出" in problems[0]

    def test_script_exhausted_is_not_exported_as_a_script_step(self, tmp_path: Path) -> None:
        """"剧本不够用"的回应不是剧本里的一步——导出时跳过，不喂给解析器。"""
        with FakeMcpProc(tmp_path, []) as s:
            assert "error" in s.request("tools/list")
            assert s.finish() == 0
        captures = load_captures(s.captures_path)
        assert [c["fault"] for c in s.raw_captures()] == ["script_exhausted"]
        assert export_script(captures) == []
        assert roundtrip_check(captures) == []
        assert roundtrip_check(captures, []) == []

    def test_roundtrip_ignores_notifications_in_the_count(self, tmp_path: Path) -> None:
        script = [{"result": initialize_result()}, {"result": tools_list_result(_TOOLS)}]
        with FakeMcpProc(tmp_path, script) as s:
            s.request("initialize", {})
            s.notify("notifications/initialized")
            s.request("tools/list")
            assert s.finish() == 0
        captures = load_captures(s.captures_path)
        assert len(captures) == 3
        assert roundtrip_check(captures, parse_script(script)) == []

    def test_write_and_load_script_roundtrip(self, tmp_path: Path) -> None:
        script = [
            {"result": initialize_result()},
            {"type": "fault", "fault": "tool_error", "text": "boom"},
        ]
        path = tmp_path / "s.json"
        write_script(script, path)
        steps = load_script(path)
        assert [step.describe_kind() for step in steps] == ["result", "fault:tool_error"]

    def test_every_fault_name_is_parsable(self) -> None:
        for fault in FAULTS:
            (step,) = parse_script([{"type": "fault", "fault": fault}])
            assert step.fault == fault

    def test_invalid_script_is_rejected_loudly(self) -> None:
        with pytest.raises(ValueError):
            parse_script([{"fault": "unknown_method"}])  # 没有 type: fault
        with pytest.raises(ValueError):
            parse_script([{"type": "fault", "fault": "nope"}])
        with pytest.raises(ValueError):
            parse_script([{"result": 1, "error": {"code": 1, "message": "x"}}])  # 两个都有
        with pytest.raises(ValueError):
            parse_script("not a list")


class TestShapeHelpers:
    def test_discover_result_declares_versions_and_only_tools(self) -> None:
        result = discover_result()
        assert result["resultType"] == "complete"
        assert result["supportedVersions"] == [PROTOCOL_VERSION]
        assert list(result["capabilities"]) == ["tools"]
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "fake-mcp"
        assert result["ttlMs"] > 0 and result["cacheScope"] == "public"

    def test_legacy_initialize_result(self) -> None:
        result = initialize_result()
        assert result["protocolVersion"] == LEGACY_PROTOCOL_VERSION
        assert list(result["capabilities"]) == ["tools"]
        assert "resultType" not in result and "ttlMs" not in result

    def test_tools_list_result_and_text_result_shapes(self) -> None:
        listed = tools_list_result(_TOOLS)
        assert listed["tools"] == _TOOLS
        assert listed["resultType"] == "complete"
        assert listed["ttlMs"] == 300_000 and listed["cacheScope"] == "public"
        assert tools_list_result(_TOOLS, next_cursor="c1")["nextCursor"] == "c1"

        legacy = tools_list_result(_TOOLS, result_type=None, ttl_ms=None, cache_scope=None)
        assert set(legacy) == {"tools"}, "传 None 得到 legacy 形状（没有 modern 字段）"

        assert tool_text_result("hi") == {
            "resultType": "complete",
            "content": [{"type": "text", "text": "hi"}],
            "isError": False,
        }
        assert tool_text_result("bad", is_error=True)["isError"] is True
        assert "resultType" not in tool_text_result("hi", result_type=None)

    def test_unsupported_version_error_shape(self) -> None:
        error = unsupported_version_error(["2026-07-28", "2025-11-25"], "1900-01-01")
        assert error == {
            "code": -32022,
            "message": "Unsupported protocol version",
            "data": {"supported": ["2026-07-28", "2025-11-25"], "requested": "1900-01-01"},
        }


class TestServeInProcess:
    """``serve`` 可对任意文本流跑（子进程之外的第二种驱动方式，便于 M6-11 复用）。"""

    def test_serve_reads_requests_and_writes_replies(self) -> None:
        import io

        stdin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
            + "not json\n"
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        code = serve(
            parse_script([{"result": tools_list_result(_TOOLS)}]),
            stdin=stdin, stdout=stdout, stderr=stderr,
        )
        assert code == 0
        lines = stdout.getvalue().splitlines()
        assert json.loads(lines[0])["result"]["tools"] == _TOOLS
        assert json.loads(lines[1])["error"]["code"] == -32700
