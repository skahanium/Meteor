"""假模型服务器：按剧本回复，并把每个请求原样录下来。

它模拟 OpenAI 兼容的 Chat Completions 接口（ADR-0002）。它的唯一目标是**忠实**：
回给调用者的东西由剧本决定，收到的请求一个字节都不改地存盘。

用法（测试里）::

    with FakeModel(script) as fake:
        base_url = fake.base_url          # 例如 http://127.0.0.1:54321/v1
        ...  # 让被测代码对着 base_url 发请求
        captures = fake.captures          # 录下来的请求-回复对

命令行（手工试验）::

    python -m meteor.testing.fake_model --script script.json --out captures.jsonl

剧本的加载与校验在 `script.py`（纯函数，可脱离服务器测试）；
这个文件只负责"起服务器、发响应、录抓包"。

设计要点：

* **剧本耗尽会报错**，而不是悄悄返回空回复——测试应该大声失败。
* **端口用 0**，交给操作系统分配，避免测试之间抢端口。
* **序号分配加锁**，并发请求时序号与到达顺序一致。
* **token 数是估算**（字符数 ÷ 4），假模型数不准 token；
  但 usage 的字段齐全，harness 的计费逻辑才有东西可处理。
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from collections.abc import Sequence
from typing import Any

from meteor.testing.script import FaultStep, ScriptExhausted, ScriptStep, load_script

__all__ = ["FakeModel", "Capture", "ScriptStep", "FaultStep", "ScriptExhausted", "load_script"]

# --------------------------------------------------------------------------- #
# 回复的构造
# --------------------------------------------------------------------------- #


def estimate_tokens(value: Any) -> int:
    """粗略估算 token 数：大约每 4 个字符一个 token。

    这只是估算。真实模型的 token 数由它的分词器决定，harness 只能从
    usage 字段里读真实值——这里只保证字段齐全、数值合理。
    """
    return max(1, len(json.dumps(value, ensure_ascii=False)) // 4)


def build_message(step: ScriptStep) -> dict[str, Any]:
    """把一步剧本变成 Chat Completions 的 assistant message。"""
    message: dict[str, Any] = {"role": "assistant", "content": step.text}
    if step.tool_calls:
        message["tool_calls"] = list(step.tool_calls)
    return message


def build_usage(request: dict[str, Any], step: ScriptStep) -> dict[str, Any]:
    """构造 usage 字段。

    字段齐全很重要：不带缓存拆分的用量报告，会让成本结论的符号都反过来
    （见 docs/90-roadmap.md 里 M0 的额外要求）。
    """
    prompt_tokens = estimate_tokens(
        {"messages": request.get("messages"), "tools": request.get("tools")}
    )
    completion_tokens = estimate_tokens(build_message(step))
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": 0},
        "cache_creation_input_tokens": 0,
    }


# --------------------------------------------------------------------------- #
# 抓包
# --------------------------------------------------------------------------- #


@dataclass
class Capture:
    """一次"请求-回复"对。

    ``request`` 是收到的原始请求体，一个字节都没改——X 光片的全部价值在于忠实。
    """

    index: int
    ts: str
    path: str
    request: dict[str, Any]
    reply: dict[str, Any]
    usage: dict[str, Any]
    stream: bool
    latency_ms: int

    def to_json(self) -> str:
        return json.dumps(
            {
                "index": self.index,
                "ts": self.ts,
                "path": self.path,
                "stream": self.stream,
                "latency_ms": self.latency_ms,
                "request": self.request,
                "reply": self.reply,
                "usage": self.usage,
            },
            ensure_ascii=False,
        )


# --------------------------------------------------------------------------- #
# 服务器
# --------------------------------------------------------------------------- #


@dataclass
class FakeModel:
    """一个跑在本机、只对剧本负责的模型服务器。

    Attributes:
        script: 剧本，第一步对应第一个请求。
        captures: 录下来的请求-回复对，按到达顺序。
        base_url: 调用方该用的地址，形如 ``http://127.0.0.1:<端口>/v1``。
    """

    script: Sequence[ScriptStep | FaultStep]
    captures: list[Capture] = field(default_factory=list)

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _server: ThreadingHTTPServer | None = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)

    # -- 生命周期 ---------------------------------------------------------- #

    def __enter__(self) -> FakeModel:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def start(self) -> None:
        """在后台线程里启动服务器。端口用 0，由操作系统分配。"""
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("服务器还没启动")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    # -- 剧本推进 ---------------------------------------------------------- #

    def next_step(self) -> tuple[int, ScriptStep | FaultStep]:
        """取出下一步剧本。序号在锁里分配，保证与到达顺序一致。"""
        with self._lock:
            index = len(self.captures)
            if index >= len(self.script):
                raise ScriptExhausted(
                    f"收到第 {index + 1} 个请求，但剧本只有 {len(self.script)} 步"
                )
            return index, self.script[index]

    def record(self, capture: Capture) -> None:
        with self._lock:
            self.captures.append(capture)

    # -- 落盘 -------------------------------------------------------------- #

    def write_captures(self, path: str | Path) -> None:
        """把抓包写成 JSONL，一行一个。"""
        Path(path).write_text(
            "\n".join(c.to_json() for c in self.captures) + "\n", encoding="utf-8"
        )


def _envelope(
    request: dict[str, Any], message: dict[str, Any], finish_reason: str, usage: dict[str, Any]
) -> dict[str, Any]:
    """包一个 Chat Completions 的响应外壳（故障步骤用，不走正常路径）。"""
    return {
        "id": "chatcmpl-fake-fault",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.get("model", "fake-model"),
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _split_text(text: str, size: int = 8) -> list[str]:
    """把文本切成固定长度的小块，模拟流式增量。"""
    return [text[i : i + size] for i in range(0, len(text), size)]


def _make_handler(fake: FakeModel) -> type[BaseHTTPRequestHandler]:
    """构造绑定了某个 FakeModel 的请求处理类。"""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            """不往 stderr 刷访问日志——测试输出要干净。

            签名必须与 BaseHTTPRequestHandler.log_message 一致（第二个参数是关键字参数
            format），否则类型检查会报覆盖不兼容。
            """

        def do_POST(self) -> None:  # noqa: N802  (BaseHTTPRequestHandler 的约定)
            started = time.perf_counter()
            length = int(self.headers.get("Content-Length") or 0)
            request = json.loads(self.rfile.read(length) or b"{}")

            try:
                index, step = fake.next_step()
            except ScriptExhausted as exc:
                self._send_json(500, {"error": {"message": str(exc), "type": "script_exhausted"}})
                return

            # 故障步骤：不构造正常回复，直接按故障类型处理。
            if isinstance(step, FaultStep):
                fake.record(
                    Capture(
                        index=index + 1,
                        ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        path=self.path,
                        request=request,
                        reply={"fault": step.fault},
                        usage={},
                        stream=bool(request.get("stream")),
                        latency_ms=int((time.perf_counter() - started) * 1000),
                    )
                )
                self._send_fault(step, request)
                return

            message = build_message(step)
            usage = build_usage(request, step)
            reply = {
                "id": f"chatcmpl-fake-{index + 1}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.get("model", "fake-model"),
                "choices": [
                    {"index": 0, "message": message, "finish_reason": step.resolved_finish_reason()}
                ],
                "usage": usage,
            }

            # 抓包要在回响应**之前**落账：即使调用方读响应时出错，也知道发了什么。
            fake.record(
                Capture(
                    index=index + 1,
                    ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    path=self.path,
                    request=request,
                    reply=reply,
                    usage=usage,
                    stream=bool(request.get("stream")),
                    latency_ms=int((time.perf_counter() - started) * 1000),
                )
            )

            if request.get("stream"):
                self._send_stream(reply)
            else:
                self._send_json(200, reply)

        # -- 两种响应方式 ---------------------------------------------------- #

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_fault(self, step: FaultStep, request: dict[str, Any]) -> None:
            """按故障类型返回。"""
            if step.fault == "timeout":
                # 挂住不回：调用方必须在超时后自己放弃。
                time.sleep(step.seconds)
                self._send_json(504, {"error": {"message": "timeout", "type": "timeout"}})
            elif step.fault == "http_error":
                body = step.body or {"error": {"message": f"HTTP {step.status}", "type": "fake_error"}}
                self._send_json(step.status, body)
            elif step.fault == "empty_reply":
                # 完成正常，但内容为空、也没有工具调用。
                reply = _envelope(request, {"role": "assistant", "content": ""}, "stop", {})
                self._send_json(200, reply)
            elif step.fault == "truncated":
                # finish_reason=length，工具参数是残缺 JSON——harness 必须整批不执行。
                message = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_truncated",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command": "ls -1 && wc'},
                        }
                    ],
                }
                reply = _envelope(request, message, "length", {})
                self._send_json(200, reply)
            elif step.fault == "malformed_stream":
                # SSE 流里混入非 JSON 的垃圾行，测 harness 的流式解析容错。
                self._send_response_head_stream()
                self._write_event("这不是 JSON")
                self._write_done()
            else:  # parse_script 已经拦住了未知的故障名，这里只是兜底
                self._send_json(500, {"error": {"message": f"unknown fault {step.fault}"}})

        def _send_stream(self, reply: dict[str, Any]) -> None:
            """按 SSE 逐块发送。

            分片规则（与 OpenAI 一致）：

            * 第一个 chunk 带 ``role``；
            * 文本按小块增量出现在 ``delta.content``；
            * 工具调用出现在 ``delta.tool_calls``，每项用 ``index`` 标识是第几个调用，
              ``id`` 和 ``function.name`` 只在第一次出现时给出；
            * 最后一个有内容的 chunk 带 ``finish_reason``；
            * 末尾单独发一个只带 ``usage`` 的 chunk，然后是 ``data: [DONE]``。
            """
            self._send_response_head_stream()
            message = reply["choices"][0]["message"]
            choice_id = reply["id"]
            model = reply["model"]
            created = reply["created"]

            def chunk(delta: dict[str, Any], finish: str | None = None) -> None:
                self._write_event(
                    json.dumps(
                        {
                            "id": choice_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                        },
                        ensure_ascii=False,
                    )
                )

            # 第一个 chunk：role
            chunk({"role": "assistant", "content": ""})

            # 文本：按固定小块切分
            text = message.get("content") or ""
            for piece in _split_text(text):
                if piece:
                    chunk({"content": piece})

            # 工具调用：每项先发 id + name，再分片发 arguments
            for position, call in enumerate(message.get("tool_calls") or []):
                fn = call["function"]
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": position,
                                "id": call["id"],
                                "type": "function",
                                "function": {"name": fn["name"], "arguments": ""},
                            }
                        ]
                    }
                )
                for piece in _split_text(fn["arguments"]):
                    if piece:
                        chunk({"tool_calls": [{"index": position, "function": {"arguments": piece}}]})

            # 结束：finish_reason
            chunk({}, reply["choices"][0]["finish_reason"])

            # usage 单独一个 chunk（choices 为空）
            self._write_event(
                json.dumps(
                    {
                        "id": choice_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [],
                        "usage": reply["usage"],
                    },
                    ensure_ascii=False,
                )
            )
            self._write_done()

        def _send_response_head_stream(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

        def _write_event(self, data: str) -> None:
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()

        def _write_done(self) -> None:
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    return Handler


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(description="启动假模型服务器")
    parser.add_argument("--script", required=True, help="剧本 JSON 文件")
    parser.add_argument("--out", help="收到第一个请求后，把抓包写到这个文件")
    args = parser.parse_args()

    with FakeModel(load_script(args.script)) as fake:
        print(f"假模型已启动：{fake.base_url}")
        print("按 Ctrl-C 停止。")
        try:
            while True:
                time.sleep(0.2)
                if args.out and fake.captures:
                    fake.write_captures(args.out)
        except KeyboardInterrupt:
            print("\n已停止。")


if __name__ == "__main__":
    main()
