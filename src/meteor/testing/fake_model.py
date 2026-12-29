"""假模型服务器：按剧本回复，并把每个请求原样录下来。

它模拟 OpenAI 兼容的 Chat Completions 接口（ADR-0002）。它的唯一目标是**忠实**：
回给调用者的东西由剧本决定，收到的请求一个字节都不改地存盘。

用法（测试里）::

    with FakeModel(script) as fake:
        base_url = fake.base_url          # 例如 http://127.0.0.1:54321/v1
        ...  # 让被测代码对着 base_url 发请求（本机回环请用 trust_env=False 绕过系统代理）
        captures = fake.captures          # 录下来的请求-回复对

命令行（手工试验）::

    python -m meteor.testing.fake_model --script script.json --out captures.jsonl

剧本的加载与校验在 `script.py`（纯函数，可脱离服务器测试）；
抓包数据结构与前缀比对在 `capture.py`；
这个文件只负责"起服务器、发响应、录抓包"。

设计要点：

* **剧本耗尽会报错**，而不是悄悄返回空回复——测试应该大声失败。
* **端口用 0**，交给操作系统分配，避免测试之间抢端口。
* **序号原子分配**，并发请求时在锁内递增计数器，不会拿到重复步骤。
* **缓存拆分按前缀模拟**：相邻请求前缀未变时按命中前缀估算 ``cached_tokens``，
  并允许剧本里的 ``usage`` 字段覆盖。
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from meteor.testing.capture import Capture, compute_prefix_match, estimate_tokens
from meteor.testing.script import FaultStep, ScriptExhausted, ScriptStep, load_script

__all__ = [
    "FakeModel",
    "Capture",
    "ScriptStep",
    "FaultStep",
    "ScriptExhausted",
    "estimate_tokens",
    "load_script",
]


class _ThreadedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------- #
# 回复的构造
# --------------------------------------------------------------------------- #


def build_message(step: ScriptStep) -> dict[str, Any]:
    """把一步剧本变成 Chat Completions 的 assistant message。"""
    message: dict[str, Any] = {"role": "assistant", "content": step.text}
    if step.reasoning:
        message["reasoning_content"] = step.reasoning
    if step.tool_calls:
        message["tool_calls"] = list(step.tool_calls)
    return message


def build_usage(
    request: dict[str, Any],
    step: ScriptStep,
    previous_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造带前缀缓存拆分的 usage 字段。

    相邻请求在 model、tools 与消息前缀逐字不变时，把未变的前缀计入
    ``prompt_tokens_details.cached_tokens``，新增部分计入
    ``cache_creation_input_tokens``；若剧本显式提供了 ``step.usage``，
    则按字段覆盖。
    """
    messages = request.get("messages") or []
    tools = request.get("tools")
    prompt_tokens = estimate_tokens({"messages": messages, "tools": tools})
    completion_tokens = estimate_tokens(build_message(step))

    match = compute_prefix_match(request, previous_request)
    if match.is_first or match.invalidated:
        cached_tokens = 0
    elif match.matched_messages == len(messages) and (messages or tools):
        cached_tokens = prompt_tokens
    else:
        cached_payload: dict[str, Any] = {}
        if tools:
            cached_payload["tools"] = tools
        if match.matched_messages > 0:
            cached_payload["messages"] = messages[: match.matched_messages]
        cached_tokens = min(prompt_tokens, estimate_tokens(cached_payload)) if cached_payload else 0

    # 生产口径（DeepSeek 适配器）：未命中**不是**缓存写入——``cache_creation`` 默认为 0，
    # 只有剧本某一步显式给了 ``cache_creation_input_tokens`` 才照写。把它算成
    # "prompt - cached" 会让所有未命中 token 按缓存写价计费（成本口径失真）。
    cache_creation = 0
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
        "cache_creation_input_tokens": cache_creation,
    }

    if step.usage:
        for key, value in step.usage.items():
            if key == "prompt_tokens_details" and isinstance(value, dict):
                usage["prompt_tokens_details"] = (
                    {**usage["prompt_tokens_details"], **value} if value else {}
                )
            else:
                usage[key] = value
        if (
            "prompt_cache_hit_tokens" in step.usage
            and "prompt_tokens_details" not in step.usage
        ):
            usage.pop("prompt_tokens_details", None)
        if "total_tokens" not in step.usage:
            usage["total_tokens"] = int(usage["prompt_tokens"]) + int(usage["completion_tokens"])
        # 显式覆盖之后仍要自洽：命中不能超过输入。
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            details["cached_tokens"] = min(
                int(details.get("cached_tokens") or 0), int(usage["prompt_tokens"])
            )
            usage["prompt_tokens_details"] = details

    return usage


def _fault_record(step: FaultStep) -> dict[str, Any]:
    """构造写入抓包的故障记录（保留参数以便剧本无损往返）。"""
    record: dict[str, Any] = {"fault": step.fault}
    if step.fault in ("http_error", "retry_after"):
        record["status"] = step.status
        if step.body is not None:
            record["body"] = step.body
        if step.headers is not None:
            record["headers"] = dict(step.headers)
    elif step.fault == "timeout":
        record["seconds"] = step.seconds
    elif step.fault == "truncated":
        record["tool_name"] = step.tool_name
        record["arguments_raw"] = step.arguments_raw
    return record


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
    chunk_delay: float = 0.0

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _next_index: int = field(default=0, init=False, repr=False)
    _last_request: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _stop_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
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
        self._stop_event.clear()
        handler = _make_handler(self)
        server = _ThreadedHTTPServer(("127.0.0.1", 0), handler)
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()

    def wait_for_stop(self, timeout: float) -> bool:
        """等待服务器停止信号，超时返回 False，收到停止信号返回 True。"""
        return self._stop_event.wait(timeout)

    def stop(self) -> None:
        self._stop_event.set()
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

    def claim_step(
        self, request: dict[str, Any]
    ) -> tuple[int, ScriptStep | FaultStep, dict[str, Any] | None]:
        """原子分配序号并取得上一条请求（用于计算前缀缓存命中）。"""
        with self._lock:
            index = self._next_index
            if index >= len(self.script):
                raise ScriptExhausted(
                    f"收到第 {index + 1} 个请求，但剧本只有 {len(self.script)} 步"
                )
            self._next_index += 1
            # 前缀命中按**会话**模拟：上一个请求必须是同一个智能体的——两个智能体交错
            # 请求时拿对方的上一次请求当"前缀"，命中永远是 0。
            key = str(getattr(request, "cache_key", "") or "")
            previous = self._last_request.get(key)
            self._last_request[key] = request
            return index, self.script[index], previous

    def record(self, capture: Capture) -> None:
        """记录抓包，并保持按分配序号严格升序。"""
        with self._lock:
            self.captures.append(capture)
            self.captures.sort(key=lambda item: item.index)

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
                index, step, previous_request = fake.claim_step(request)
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
                        reply=_fault_record(step),
                        usage={},
                        stream=bool(request.get("stream")),
                        latency_ms=int((time.perf_counter() - started) * 1000),
                    )
                )
                self._send_fault(step, request)
                return

            message = build_message(step)
            usage = build_usage(request, step, previous_request)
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

            try:
                if request.get("stream"):
                    self._send_stream(reply)
                else:
                    self._send_json(200, reply)
            except (BrokenPipeError, ConnectionResetError):
                pass

        # -- 两种响应方式 ---------------------------------------------------- #

        def _send_json(
            self,
            status: int,
            body: dict[str, Any],
            headers: dict[str, str] | None = None,
        ) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if headers:
                for key, value in headers.items():
                    self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_fault(self, step: FaultStep, request: dict[str, Any]) -> None:
            """按故障类型返回（empty_reply / truncated / malformed_stream 遵循请求的 stream 标志）。"""
            try:
                if step.fault == "timeout":
                    # 挂住不回：调用方必须在超时后自己放弃；服务器停止时立即唤醒。
                    if fake.wait_for_stop(step.seconds):
                        return
                    self._send_json(504, {"error": {"message": "timeout", "type": "timeout"}})
                elif step.fault == "http_error":
                    body = step.body or {
                        "error": {"message": f"HTTP {step.status}", "type": "fake_error"}
                    }
                    self._send_json(step.status, body, headers=step.headers)
                elif step.fault == "retry_after":
                    # 限流：429 带 Retry-After 响应头（默认 1 秒，可配 status/headers/body）。
                    body = step.body or {
                        "error": {"message": f"HTTP {step.status}", "type": "rate_limited"}
                    }
                    self._send_json(step.status, body, headers=step.headers)
                elif step.fault == "empty_reply":
                    # 完成正常，但内容为空、也没有工具调用。
                    reply = _envelope(request, {"role": "assistant", "content": ""}, "stop", {})
                    if request.get("stream"):
                        self._send_stream(reply)
                    else:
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
                                "function": {
                                    "name": step.tool_name,
                                    "arguments": step.arguments_raw,
                                },
                            }
                        ],
                    }
                    reply = _envelope(request, message, "length", {})
                    if request.get("stream"):
                        self._send_stream(reply)
                    else:
                        self._send_json(200, reply)
                elif step.fault == "malformed_stream":
                    # stream=True：SSE 流里混入非 JSON 的垃圾行，测解析容错；
                    # stream=False：200 但响应体不是合法 JSON，行为明确（不是悄悄正常）。
                    if request.get("stream"):
                        self._send_response_head_stream()
                        self._write_event("这不是 JSON")
                        self._write_done()
                    else:
                        self._send_raw_json(200, b"\xe8\xbf\x99\xe4\xb8\x8d\xe6\x98\xaf JSON")
                elif step.fault == "stream_cut":
                    # 流提前结束：先产出 role + 一段文本，然后既没有 finish_reason
                    # 也没有 [DONE] 就关流——适配器应抛 "提前结束" 的 ModelStreamError。
                    self._send_response_head_stream()
                    self._write_chunk(reply_id="chatcmpl-fake-fault", model="fake-model",
                                      delta={"role": "assistant", "content": ""})
                    self._write_chunk(reply_id="chatcmpl-fake-fault", model="fake-model",
                                      delta={"content": "半截"})
                elif step.fault == "empty_stream":
                    # 空流：200 的 SSE 响应，一个 chunk 都不发就关流——
                    # 适配器应抛 "为空" 的 ModelStreamError。
                    self._send_response_head_stream()
                elif step.fault == "connection_reset":
                    # 断连：发了响应头和 role 分片（还没产出任何事件）后直接断连接，
                    # 客户端读下一条时会遇到连接错误。
                    self._send_reset_head_stream()
                    self._write_chunk(reply_id="chatcmpl-fake-fault", model="fake-model",
                                      delta={"role": "assistant", "content": ""})
                    self.wfile.flush()
                    self.close_connection = True
                else:  # parse_script 已经拦住了未知的故障名，这里只是兜底
                    self._send_json(500, {"error": {"message": f"unknown fault {step.fault}"}})
            except (BrokenPipeError, ConnectionResetError):
                pass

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

            # 推理块（DeepSeek reasoning_content）：先于正文分片发出
            reasoning = message.get("reasoning_content") or ""
            for piece in _split_text(reasoning):
                if piece:
                    if fake.chunk_delay > 0 and fake.wait_for_stop(fake.chunk_delay):
                        return
                    chunk({"reasoning_content": piece})

            # 文本：按固定小块切分
            text = message.get("content") or ""
            for piece in _split_text(text):
                if piece:
                    if fake.chunk_delay > 0 and fake.wait_for_stop(fake.chunk_delay):
                        return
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

        def _send_reset_head_stream(self) -> None:
            """断连故障的响应头：声明比实际发送更长的 Content-Length，随后断开。"""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "4096")
            self.send_header("Connection", "close")
            self.end_headers()

        def _send_raw_json(self, status: int, data: bytes) -> None:
            """发送非 JSON 内容的 JSON 响应（malformed_stream 在 stream=False 下用）。"""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _write_chunk(
            self,
            *,
            reply_id: str,
            model: str,
            delta: dict[str, Any],
            finish: str | None = None,
        ) -> None:
            """写一个 SSE 数据分片并立即 flush。"""
            self._write_event(
                json.dumps(
                    {
                        "id": reply_id,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    },
                    ensure_ascii=False,
                )
            )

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
        # flush：被脚本以管道方式拉起时 stdout 是块缓冲，不刷会让读 URL 的调用方一直等。
        print(f"假模型已启动：{fake.base_url}", flush=True)
        print("按 Ctrl-C 停止。", flush=True)
        try:
            while True:
                time.sleep(0.2)
                if args.out and fake.captures:
                    fake.write_captures(args.out)
        except KeyboardInterrupt:
            print("\n已停止。")


if __name__ == "__main__":
    main()
