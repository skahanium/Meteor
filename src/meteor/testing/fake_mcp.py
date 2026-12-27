"""最小 stdio MCP 服务器（M6-10）：按剧本回话、能抓包、能注入故障。

**这不是产品代码**——它是测试基座，形态照 ``testing/fake_model.py``：
一个"只对剧本负责"的对端，用来驱动客户端、注入故障、留下抓包。
M6-11 的客户端用例从这里的故障里取。

协议要点（详见 docs/20-design/decisions/0021-extension-points.md 的 MCP 一节，第 195-214 行）：

* **版本**：现行规范是 **2026-07-28**；上一版 **2025-11-25** 及更早是"握手时代"。
  2026-07-28 起**没有 ``initialize`` 握手**——协议变成无状态：每个请求在
  ``_meta`` 里带 ``io.modelcontextprotocol/protocolVersion`` 与
  ``io.modelcontextprotocol/clientCapabilities``（可选 ``clientInfo``），
  服务端**必须**实现 ``server/discover``（返回 ``supportedVersions`` / ``capabilities``），
  版本不匹配回 ``-32022 UnsupportedProtocolVersion``（``data.supported`` / ``data.requested``）；
  每个 ``result`` 必须带 ``resultType``（``"complete"`` / ``"input_required"``），
  列表类结果还带 ``ttlMs`` + ``cacheScope``。
* **传输（stdio）**：一行一条 JSON-RPC 2.0 消息（``\\n`` 分隔，不能内嵌换行）；
  stdout 只写 MCP 消息（**服务端不得往 stdout 写任何别的东西**）；日志走 stderr；
  客户端不得往 stdin 写 response；服务端不得往 stdout 写 request；
* **只做 tools**：``tools/list`` / ``tools/call``；
* **通知不带 ``id``、不回响应**（``notifications/cancelled`` 等）；
  取消是 ``notifications/cancelled`` ``{requestId, reason?}``——服务端应尽快停、且不得再为该请求发消息。

**这个假服务器是剧本播放器**：它不猜协议语义（不强制"先 discover"、不校验 ``_meta``），
第 N 个**请求**（有 ``id`` 的消息）消耗剧本第 N 步，通知不消耗步骤。
所以它能演两代协议（modern 的 ``server/discover`` 与 legacy 的 ``initialize`` 都是剧本里的一步）——
形状由 ``discover_result()`` / ``initialize_result()`` 两个助手给出。

剧本里的每一步是三者之一：

* ``{"result": <任意 JSON>}`` —— 原样作为 ``result`` 回复；
* ``{"error": {"code": ..., "message": ..., "data"?: ...}}`` —— 回 JSON-RPC 错误；
* ``{"type": "fault", "fault": <名字>, ...}`` —— 故障（见 ``FAULTS``）。

九种故障：

| 故障 | 行为 |
|---|---|
| ``handshake_error`` | 回一个 JSON-RPC 错误（默认 -32603 "handshake failed"）——握手 / 发现失败 |
| ``unknown_method`` | 回 -32601 Method not found——客户端问了服务器不会的方法 |
| ``tool_not_found`` | 回 -32602 Unknown tool——调了不存在的工具 |
| ``tool_error`` | 回**工具执行错误**（``result.isError = true``）——不是协议错误 |
| ``timeout`` | 不回复，挂住 ``seconds`` 秒（默认 30）——测客户端超时 |
| ``crash`` | 不回任何东西，记完抓包立刻以 ``exit_code`` 退出——测进程崩溃 |
| ``oversized`` | 回一个超长文本的工具结果（默认 200 000 字符）——测截断 |
| ``garbage_stdout`` | 先往 stdout 写一行**非 JSON**（默认 "not a json line"），再回一个正常工具结果——测客户端的行解析容错 |
| ``stderr_flood`` | 先往 stderr 灌 ``lines`` 行（默认 2000）再回正常工具结果——测客户端**有没有在读 stderr**（不读会塞满管道、服务器卡死） |

用法（当子进程跑，测试 / 手工都行）::

    python -m meteor.testing.fake_mcp --script script.json --captures captures.jsonl

抓包（``--captures``）一行一条记录：收到什么、回了什么（或什么故障）。
``export_script`` / ``roundtrip_check`` 从抓包反推剧本并检查往返无损（照 ``script.py``）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

__all__ = [
    "PROTOCOL_VERSION",
    "LEGACY_PROTOCOL_VERSION",
    "FAULTS",
    "McpStep",
    "McpCapture",
    "ScriptExhausted",
    "discover_result",
    "initialize_result",
    "tools_list_result",
    "tool_text_result",
    "unsupported_version_error",
    "parse_script",
    "load_script",
    "write_script",
    "load_captures",
    "serve",
    "export_script",
    "roundtrip_check",
    "main",
]

#: 现行规范的协议版本（**M6 的目标版本**）：无状态、每请求 ``_meta`` 带版本、``server/discover``。
PROTOCOL_VERSION = "2026-07-28"

#: 上一版（含更早）的握手时代版本：``initialize`` → ``notifications/initialized``。
#: 假服务器能演它（剧本里放一个 ``initialize_result()``），但 M6 客户端只面向 modern。
LEGACY_PROTOCOL_VERSION = "2025-11-25"

#: 八种故障的名字。
FAULTS = (
    "handshake_error",
    "unknown_method",
    "tool_not_found",
    "tool_error",
    "timeout",
    "crash",
    "oversized",
    "garbage_stdout",
    "stderr_flood",
)

#: 默认的"工具执行错误"文本与"超长输出"的字符数。
DEFAULT_TOOL_ERROR_TEXT = "工具执行失败：boom"
DEFAULT_OVERSIZED = 200_000
DEFAULT_GARBAGE_LINE = "not a json line"
DEFAULT_STDERR_LINES = 2000

_UNSET = object()


class ScriptExhausted(RuntimeError):
    """剧本用完了：收到的请求比剧本里的步骤多。"""


@dataclass(frozen=True)
class McpStep:
    """剧本里的一步：对下一个**请求**的回应。三者只能有一个：``result`` / ``error`` / ``fault``。"""

    result: Any = _UNSET
    error: dict[str, Any] | None = None
    fault: str | None = None
    # -- 故障参数（按故障类型取用）--
    seconds: float = 30.0
    exit_code: int = 1
    size: int = DEFAULT_OVERSIZED
    lines: int = DEFAULT_STDERR_LINES
    text: str = ""
    tool_text: str = "ok"
    code: int | None = None
    message: str = ""

    def __post_init__(self) -> None:
        has_result = self.result is not _UNSET
        has_error = self.error is not None
        has_fault = self.fault is not None
        if has_result + has_error + has_fault != 1:
            raise ValueError("一步必须有且只有一个：result / error / fault")
        if has_fault and self.fault not in FAULTS:
            raise ValueError(f"故障 {self.fault!r} 不认识；可用：{FAULTS}")
        if has_error:
            if not isinstance(self.error, dict):
                raise ValueError("error 必须是对象（含 code / message）")
            if not isinstance(self.error.get("code"), int) or isinstance(
                self.error.get("code"), bool
            ):
                raise ValueError("error.code 必须是整数")
            if not isinstance(self.error.get("message"), str):
                raise ValueError("error.message 必须是字符串")
        if has_fault and self.seconds <= 0:
            raise ValueError("seconds 必须大于 0")
        if has_fault and self.size <= 0:
            raise ValueError("size 必须大于 0")
        if has_fault and self.lines <= 0:
            raise ValueError("lines 必须大于 0")

    @property
    def has_result(self) -> bool:
        return self.result is not _UNSET

    def describe_kind(self) -> str:
        if self.has_result:
            return "result"
        if self.error is not None:
            return "error"
        return f"fault:{self.fault}"


# --------------------------------------------------------------------------- #
# 常用回复的构造（让测试剧本短、读得懂）
# --------------------------------------------------------------------------- #


def discover_result(
    supported_versions: Sequence[str] = (PROTOCOL_VERSION,),
    *,
    server_name: str = "fake-mcp",
    server_version: str = "0.1.0",
    tools: bool = True,
    instructions: str | None = None,
    ttl_ms: int = 3_600_000,
    cache_scope: str = "public",
) -> dict[str, Any]:
    """``server/discover`` 的响应 ``result``（2026-07-28 的 modern 形状）。

    服务端**必须**实现 ``server/discover``：返回支持的协议版本、能力与身份。
    """
    result: dict[str, Any] = {
        "resultType": "complete",
        "supportedVersions": list(supported_versions),
        "capabilities": {"tools": {"listChanged": False}} if tools else {},
        "_meta": {"io.modelcontextprotocol/serverInfo":
                  {"name": server_name, "version": server_version}},
        "ttlMs": ttl_ms,
        "cacheScope": cache_scope,
    }
    if instructions is not None:
        result["instructions"] = instructions
    return result


def initialize_result(
    protocol_version: str = LEGACY_PROTOCOL_VERSION,
    *,
    server_name: str = "fake-mcp",
    server_version: str = "0.1.0",
    tools: bool = True,
    instructions: str | None = None,
) -> dict[str, Any]:
    """``initialize`` 的响应 ``result``（**legacy**，2025-11-25 及更早的握手时代）。

    现行 2026-07-28 已经**没有**这个握手——它留着是为了让假服务器能演 legacy 对端
    （测客户端的"撞上 legacy 服务器"报错路径）。
    """
    result: dict[str, Any] = {
        "protocolVersion": protocol_version,
        "capabilities": {"tools": {"listChanged": False}} if tools else {},
        "serverInfo": {"name": server_name, "version": server_version},
    }
    if instructions is not None:
        result["instructions"] = instructions
    return result


def tools_list_result(
    tools: Sequence[dict[str, Any]],
    *,
    next_cursor: str | None = None,
    ttl_ms: int | None = 300_000,
    cache_scope: str | None = "public",
    result_type: str | None = "complete",
) -> dict[str, Any]:
    """``tools/list`` 的响应 ``result``。每个工具至少有 ``name`` 与 ``inputSchema``。

    modern 结果必带 ``resultType`` 与 ``ttlMs`` / ``cacheScope``（CacheableResult）；
    传 ``None`` 可以造 legacy 形状（没有这些字段）用于兼容性用例。
    """
    result: dict[str, Any] = {}
    if result_type is not None:
        result["resultType"] = result_type
    result["tools"] = list(tools)
    if next_cursor is not None:
        result["nextCursor"] = next_cursor
    if ttl_ms is not None:
        result["ttlMs"] = ttl_ms
    if cache_scope is not None:
        result["cacheScope"] = cache_scope
    return result


def tool_text_result(
    text: str, *, is_error: bool = False, result_type: str | None = "complete"
) -> dict[str, Any]:
    """``tools/call`` 的响应 ``result``：一个 text 内容块。"""
    result: dict[str, Any] = {}
    if result_type is not None:
        result["resultType"] = result_type
    result["content"] = [{"type": "text", "text": text}]
    result["isError"] = is_error
    return result


def unsupported_version_error(supported: Sequence[str], requested: str) -> dict[str, Any]:
    """``UnsupportedProtocolVersionError``（``-32022``）的 JSON-RPC ``error`` 对象。

    用它当剧本一步的错误：``{"error": unsupported_version_error(...)}``。
    """
    return {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {"supported": list(supported), "requested": requested},
    }


def _error_reply(code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": None, "error": error}


# --------------------------------------------------------------------------- #
# 抓包
# --------------------------------------------------------------------------- #


@dataclass
class McpCapture:
    """收到的一条消息与它的回应（或故障）。"""

    index: int
    ts: str
    #: ``request``（有 id）/ ``notification``（无 id）/ ``parse_error``（行不是 JSON）/
    #: ``invalid_request``（是 JSON 但缺字符串 ``method``——回 -32600，不消耗剧本步骤）。
    kind: str
    method: str | None
    raw: str
    message: dict[str, Any] | None
    reply: dict[str, Any] | None = None
    fault: str | None = None
    fault_params: dict[str, Any] = field(default_factory=dict)
    garbage_lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "ts": self.ts,
            "kind": self.kind,
            "method": self.method,
            "raw": self.raw,
            "message": self.message,
            "reply": self.reply,
            "fault": self.fault,
            "fault_params": dict(self.fault_params),
            "garbage_lines": list(self.garbage_lines),
        }

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> McpCapture:
        """从抓包行还原（``load_captures`` 用；字段缺了就是坏抓包，直接报错）。"""
        return cls(
            index=int(row["index"]),
            ts=str(row["ts"]),
            kind=str(row["kind"]),
            method=row.get("method"),
            raw=str(row["raw"]),
            message=row.get("message"),
            reply=row.get("reply"),
            fault=row.get("fault"),
            fault_params=dict(row.get("fault_params") or {}),
            garbage_lines=list(row.get("garbage_lines") or []),
        )


# --------------------------------------------------------------------------- #
# 剧本解析
# --------------------------------------------------------------------------- #


def parse_script(raw: Any) -> list[McpStep]:
    """把已经读进内存的剧本（任意 JSON 值）解析成步骤列表。"""
    if not isinstance(raw, list):
        raise ValueError("剧本必须是 JSON 数组")
    steps: list[McpStep] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"剧本第 {index} 项必须是对象")
        if item.get("type") == "fault":
            steps.append(_fault_step(item, index))
            continue
        has_result = "result" in item
        has_error = "error" in item
        if has_result + has_error != 1:
            raise ValueError(
                f"剧本第 {index} 项必须有且只有一个：'result' / 'error' / 'type': 'fault'"
            )
        if has_result:
            steps.append(McpStep(result=item["result"]))
        else:
            steps.append(McpStep(error=item["error"]))
    return steps


def _fault_step(item: dict[str, Any], index: int) -> McpStep:
    name = item.get("fault")
    if name not in FAULTS:
        raise ValueError(f"剧本第 {index} 项的故障 {name!r} 不认识；可用：{FAULTS}")

    def _number(key: str, default: float) -> float:
        value = item.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"剧本第 {index} 项的 {key} 必须是数字，实际为 {value!r}")
        return float(value)

    def _int(key: str, default: int) -> int:
        value = item.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"剧本第 {index} 项的 {key} 必须是整数，实际为 {value!r}")
        return value

    def _text(key: str, default: str) -> str:
        value = item.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f"剧本第 {index} 项的 {key} 必须是字符串，实际为 {value!r}")
        return value

    code = item.get("code")
    if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
        raise ValueError(f"剧本第 {index} 项的 code 必须是整数，实际为 {code!r}")
    return McpStep(
        fault=name,
        seconds=_number("seconds", 30.0),
        exit_code=_int("exit_code", 1),
        size=_int("size", DEFAULT_OVERSIZED),
        lines=_int("lines", DEFAULT_STDERR_LINES),
        text=_text("text", ""),
        tool_text=_text("tool_text", "ok"),
        code=code,
        message=_text("message", ""),
    )


def load_script(path: str | Path) -> list[McpStep]:
    """从 JSON 文件读剧本。"""
    return parse_script(json.loads(Path(path).read_text(encoding="utf-8")))


def write_script(steps: Sequence[dict[str, Any]], path: str | Path) -> None:
    """把剧本写成 JSON 文件（缩进，便于人读和 diff）。"""
    Path(path).write_text(
        json.dumps(list(steps), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# 服务器主循环
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def serve(
    script: Sequence[McpStep],
    *,
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
    captures_path: Path | None = None,
) -> int:
    """跑 stdio 服务器直到 stdin 关闭（返回 0）；``crash`` 故障会直接退出并返回退出码。"""
    captures: list[McpCapture] = []
    next_step = 0

    def write_capture(capture: McpCapture) -> None:
        captures.append(capture)
        if captures_path is not None:
            with captures_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(capture.to_dict(), ensure_ascii=False) + "\n")

    def write_line(payload: dict[str, Any]) -> None:
        stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stdout.flush()

    def claim() -> McpStep | None:
        nonlocal next_step
        if next_step >= len(script):
            return None
        step = script[next_step]
        next_step += 1
        return step

    for raw_line in stdin:
        raw = raw_line.rstrip("\n")
        if not raw.strip():
            continue

        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            reply = _error_reply(-32700, "Parse error")
            write_line(reply)
            write_capture(McpCapture(
                index=len(captures) + 1, ts=_now(), kind="parse_error", method=None,
                raw=raw, message=None, reply=reply,
            ))
            continue

        if not isinstance(message, dict):
            reply = _error_reply(-32600, "Invalid Request")
            write_line(reply)
            write_capture(McpCapture(
                index=len(captures) + 1, ts=_now(), kind="parse_error", method=None,
                raw=raw, message=None, reply=reply,
            ))
            continue

        method = message.get("method")
        method_name = method if isinstance(method, str) else None
        if method_name is None:
            # JSON-RPC：不是对象、或没有字符串 method —— Invalid Request（-32600）。
            # 这种消息不消耗剧本步骤（不是一次合法的请求）。
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "error": {"code": -32600, "message": "Invalid Request"},
            }
            write_line(reply)
            write_capture(McpCapture(
                index=len(captures) + 1, ts=_now(), kind="invalid_request", method=None,
                raw=raw, message=message, reply=reply,
            ))
            continue
        is_notification = "id" not in message

        if is_notification:
            # 通知（initialized / cancelled / …）：不消耗剧本、不回响应，只进抓包。
            write_capture(McpCapture(
                index=len(captures) + 1, ts=_now(), kind="notification", method=method_name,
                raw=raw, message=message,
            ))
            continue

        step = claim()
        if step is None:
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "error": {
                    "code": -32603,
                    "message": (
                        f"script exhausted: received request {next_step + 1}, "
                        f"script has {len(script)} steps"
                    ),
                },
            }
            write_line(reply)
            write_capture(McpCapture(
                index=len(captures) + 1, ts=_now(), kind="request", method=method_name,
                raw=raw, message=message, reply=reply, fault="script_exhausted",
            ))
            continue

        capture = McpCapture(
            index=len(captures) + 1, ts=_now(), kind="request", method=method_name,
            raw=raw, message=message,
        )

        # ---- 普通回复：result -------------------------------------------------
        if step.has_result:
            reply = {"jsonrpc": "2.0", "id": message.get("id"), "result": step.result}
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        # ---- 普通回复：error --------------------------------------------------
        if step.error is not None:
            reply = {"jsonrpc": "2.0", "id": message.get("id"), "error": step.error}
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        # ---- 故障 -------------------------------------------------------------
        fault = step.fault
        assert fault is not None  # __post_init__ 保证三者恰有一个
        params = _fault_params(step)
        capture.fault = fault
        capture.fault_params = params

        if fault == "timeout":
            # 不回复，挂住（客户端应超时）；之后继续处理后续消息。
            stderr.write(f"[fake-mcp] timeout {step.seconds}s\n")
            stderr.flush()
            time.sleep(step.seconds)
            write_capture(capture)
            continue

        if fault == "crash":
            # 记完抓包立刻退出——不回任何东西。
            write_capture(capture)
            stdout.flush()
            return step.exit_code

        if fault == "stderr_flood":
            line = step.text or "stderr noise"
            for _ in range(step.lines):
                stderr.write(line + "\n")
            stderr.flush()
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "result": tool_text_result(step.tool_text),
            }
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        if fault == "garbage_stdout":
            line = step.text or DEFAULT_GARBAGE_LINE
            stdout.write(line + "\n")
            stdout.flush()
            capture.garbage_lines.append(line)
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "result": tool_text_result(step.tool_text),
            }
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        if fault == "tool_error":
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "result": tool_text_result(
                    step.text or DEFAULT_TOOL_ERROR_TEXT, is_error=True
                ),
            }
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        if fault == "oversized":
            reply = {
                "jsonrpc": "2.0", "id": message.get("id"),
                "result": tool_text_result("x" * step.size),
            }
            capture.reply = reply
            write_line(reply)
            write_capture(capture)
            continue

        # 三种协议错误：handshake_error / unknown_method / tool_not_found
        if fault == "handshake_error":
            code = step.code if step.code is not None else -32603
            text = step.message or "handshake failed"
        elif fault == "unknown_method":
            code = step.code if step.code is not None else -32601
            text = step.message or f"Method not found: {method_name}"
        else:  # tool_not_found
            raw_params = message.get("params")
            tool_name = ""
            if isinstance(raw_params, dict):
                tool_name = str(raw_params.get("name", ""))
            code = step.code if step.code is not None else -32602
            text = step.message or f"Unknown tool: {tool_name}"
        reply = {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": code, "message": text}}
        capture.reply = reply
        write_line(reply)
        write_capture(capture)

    return 0


def _fault_params(step: McpStep) -> dict[str, Any]:
    """记进抓包的故障参数（``export_script`` 靠它无损还原剧本）。"""
    if step.fault == "timeout":
        return {"seconds": step.seconds}
    if step.fault == "crash":
        return {"exit_code": step.exit_code}
    if step.fault == "oversized":
        return {"size": step.size}
    if step.fault == "garbage_stdout":
        return {"text": step.text or DEFAULT_GARBAGE_LINE, "tool_text": step.tool_text}
    if step.fault == "stderr_flood":
        return {"lines": step.lines, "text": step.text or "stderr noise", "tool_text": step.tool_text}
    if step.fault == "tool_error":
        return {"text": step.text or DEFAULT_TOOL_ERROR_TEXT}
    if step.fault in ("handshake_error", "unknown_method", "tool_not_found"):
        # 只记**显式覆盖**的字段：默认值由故障名唯一决定，从故障名就能推回来，
        # 记了默认值反而让"抓包 → 剧本"的往返对不上（显式 vs 默认）。
        overrides: dict[str, Any] = {}
        if step.code is not None:
            overrides["code"] = step.code
        if step.message:
            overrides["message"] = step.message
        return overrides
    return {}


# --------------------------------------------------------------------------- #
# 导出与往返自检（照 script.py 的形态）
# --------------------------------------------------------------------------- #


def load_captures(path: str | Path) -> list[McpCapture]:
    """读抓包文件（JSONL，一行一条）。文件不存在返回空列表。"""
    target = Path(path)
    if not target.exists():
        return []
    return [
        McpCapture.from_dict(json.loads(line))
        for line in target.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def export_script(captures: Iterable[McpCapture]) -> list[dict[str, Any]]:
    """从抓包反推剧本：每个 ``request`` 的回应/故障变成一步（通知不消耗步骤）。

    ``script_exhausted``（剧本不够用的那个错误回应）**不是**剧本里的步骤——剧本本来就没有它。
    跳过它，否则导出的剧本会被自己的解析器拒绝。
    """
    exported: list[dict[str, Any]] = []
    for capture in captures:
        if capture.kind != "request":
            continue
        if capture.fault is not None:
            if capture.fault not in FAULTS:
                continue  # 不是脚本步（如 script_exhausted）
            fault: dict[str, Any] = {"type": "fault", "fault": capture.fault}
            fault.update(capture.fault_params)
            exported.append(fault)
            continue
        if capture.reply is not None:
            if "result" in capture.reply:
                exported.append({"result": capture.reply["result"]})
            elif "error" in capture.reply:
                exported.append({"error": capture.reply["error"]})
    return exported


def _script_requests(captures: Sequence[McpCapture]) -> list[McpCapture]:
    """消耗了剧本步骤的那些请求（排除"剧本不够用"那一条）。"""
    return [
        c for c in captures
        if c.kind == "request" and c.fault != "script_exhausted"
    ]


def _capture_step_problem(position: int, capture: McpCapture, step: McpStep) -> str | None:
    """抓包里这条请求的回应，与"从它导出来、再解析回来"的步骤是否一致。"""
    if step.has_result:
        if not isinstance(capture.reply, dict) or capture.reply.get("result") != step.result:
            return f"第 {position} 条：抓包里的 result 与导出的步骤对不上"
        return None
    if step.error is not None:
        if not isinstance(capture.reply, dict) or capture.reply.get("error") != step.error:
            return f"第 {position} 条：抓包里的 error 与导出的步骤对不上"
        return None
    if capture.fault != step.fault:
        return f"第 {position} 条：抓包的故障 {capture.fault!r} 与导出的 {step.fault!r} 对不上"
    if _fault_params(step) != capture.fault_params:
        return (
            f"第 {position} 条：故障参数 {capture.fault_params!r} 与导出的 "
            f"{_fault_params(step)!r} 对不上"
        )
    return None


def roundtrip_check(
    captures: Sequence[McpCapture], script: Sequence[McpStep] | None = None
) -> list[str]:
    """检查剧本与抓包是否一致（空列表 = 一致）。

    两种用法（同 ``script.py`` 的同名函数）：

    * **不传 script**：把抓包导出成剧本、再解析回步骤，**逐条与抓包比对**——
      查"抓包 → 剧本 → 步骤"这一路有没有丢信息；
    * **传 script**：拿原始剧本与"由抓包还原出来的步骤"逐条比对——
      剧本改了而抓包没重跑、或抓包被人改过，都能发现。
    """
    problems: list[str] = []
    try:
        exported = export_script(captures)
        reparsed = parse_script(exported)
    except ValueError as exc:
        return [f"导出失败：{exc}"]

    steps = _script_requests(captures)
    if len(reparsed) != len(steps):
        problems.append(f"抓包里有 {len(steps)} 个请求，但只导出 {len(reparsed)} 步")
    for position, (capture, step) in enumerate(zip(steps, reparsed), 1):
        problem = _capture_step_problem(position, capture, step)
        if problem is not None:
            problems.append(problem)

    if script is not None:
        expected = list(script)
        if len(expected) != len(steps):
            problems.append(f"剧本 {len(expected)} 步，但抓包里有 {len(steps)} 个请求")
        for position, (actual, wanted) in enumerate(zip(reparsed, expected), 1):
            if actual != wanted:
                problems.append(
                    f"第 {position} 步与原始剧本不同：抓包还原={actual!r}，原始={wanted!r}"
                )
    return problems


# --------------------------------------------------------------------------- #
# 命令行入口
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M6-10 最小 stdio MCP 服务器（剧本驱动）")
    parser.add_argument("--script", type=Path, required=True, help="剧本 JSON 文件")
    parser.add_argument("--captures", type=Path, help="抓包输出（JSONL，追加写）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    script = load_script(args.script)
    return serve(script, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                 captures_path=args.captures)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
