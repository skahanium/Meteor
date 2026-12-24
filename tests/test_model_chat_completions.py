"""Chat Completions（DeepSeek）流式适配器的完整测试。

覆盖两大层：
1. 纯函数单测：请求序列化（含 SystemSection、ReasoningBlock、ToolCall/Result、harness 角色映射）、
   usage 缓存字段归一化（OpenAI + DeepSeek）、回环 URL 判断；
2. 假模型集成测试：流式文本、流式推理块（reasoning_content）、多工具并发分片拼装、
   HTTP 错误（429/500）、超时、malformed_stream、empty_reply、truncated、
   连接中途与流式中途 CancelToken 取消、以及代理环境变量绕过与架构依赖纪律。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.model import (
    ChatCompletionsProvider,
    ModelConnectionError,
    ModelHTTPError,
    ModelProvider,
    ModelStreamError,
    ModelTimeoutError,
    build_payload,
    is_loopback_url,
    parse_usage,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import export_script, parse_replies, parse_script, roundtrip_check
from meteor.types import (
    Message,
    MessageDone,
    ModelRequest,
    ModelStreamEvent,
    ReasoningDelta,
    SystemSection,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    ToolSpec,
    Usage,
)


def make_request(
    messages: tuple[Message, ...] | None = None,
    *,
    system: tuple[SystemSection, ...] | None = None,
    tools: tuple[ToolSpec, ...] = (),
    model: str = "deepseek-chat",
    cache_key: str | None = None,
) -> ModelRequest:
    resolved_system = (
        system if system is not None else (SystemSection("base", "You are Meteor."),)
    )
    return ModelRequest(
        system=resolved_system,
        messages=messages if messages is not None else (Message.user("你好"),),
        tools=tools,
        model=model,
        cache_key=cache_key,
    )


async def collect_stream(
    provider: ChatCompletionsProvider,
    request: ModelRequest,
    cancel: CancelToken | None = None,
) -> list[ModelStreamEvent]:
    token = cancel or CancelToken()
    events: list[ModelStreamEvent] = []
    async for event in provider.stream(request, token):
        events.append(event)
    return events


def assemble_events(
    events: list[ModelStreamEvent],
) -> tuple[str, str, list[ToolCallBlock], MessageDone]:
    """把流式增量还原成完整推理、正文、工具调用列表与收尾事件。"""
    reasoning_parts: list[str] = []
    text_parts: list[str] = []
    calls_by_index: dict[int, dict[str, str]] = {}
    done: MessageDone | None = None

    for event in events:
        if isinstance(event, ReasoningDelta):
            reasoning_parts.append(event.text)
        elif isinstance(event, TextDelta):
            text_parts.append(event.text)
        elif isinstance(event, ToolCallDelta):
            slot = calls_by_index.setdefault(event.index, {"id": "", "name": "", "args": ""})
            if event.id is not None:
                slot["id"] = event.id
            if event.name is not None:
                slot["name"] = event.name
            slot["args"] += event.arguments_delta
        elif isinstance(event, MessageDone):
            done = event

    assert done is not None, "流式响应末尾必须产出 MessageDone"
    tool_calls = [
        ToolCallBlock(id=slot["id"], name=slot["name"], arguments_raw=slot["args"])
        for _, slot in sorted(calls_by_index.items())
    ]
    return "".join(reasoning_parts), "".join(text_parts), tool_calls, done


class TestPureHelpers:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://127.0.0.1:8080/v1", True),
            ("http://127.0.0.5:9000/v1", True),
            ("http://localhost:11434/v1", True),
            ("http://sub.localhost:8000/v1", True),
            ("http://[::1]:8000/v1", True),
            ("https://api.deepseek.com/v1", False),
            ("https://192.168.1.10/v1", False),
            ("", False),
        ],
    )
    def test_is_loopback_url(self, url: str, expected: bool) -> None:
        assert is_loopback_url(url) is expected

    def test_parse_usage_openai_and_deepseek_formats(self) -> None:
        openai_usage = parse_usage(
            {
                "prompt_tokens": 200,
                "completion_tokens": 30,
                "total_tokens": 230,
                "prompt_tokens_details": {"cached_tokens": 150},
                "cache_creation_input_tokens": 50,
            }
        )
        assert openai_usage == Usage(
            prompt_tokens=200,
            completion_tokens=30,
            total_tokens=230,
            cached_tokens=150,
            cache_creation_tokens=50,
        )

        deepseek_usage = parse_usage(
            {
                "prompt_tokens": 300,
                "completion_tokens": 40,
                "prompt_cache_hit_tokens": 240,
                "prompt_cache_miss_tokens": 60,
            }
        )
        # M5-5 口径核实：DeepSeek 的 prompt_cache_miss_tokens 是「未命中缓存」，
        # 不是「缓存创建」——它已包含在 uncached_tokens（prompt - cached）里，
        # 不能映射到 cache_creation_tokens（否则成本会重复计算、按错单价计费）。
        assert deepseek_usage == Usage(
            prompt_tokens=300,
            completion_tokens=40,
            total_tokens=340,
            cached_tokens=240,
            cache_creation_tokens=0,
        )
        assert deepseek_usage.uncached_tokens == 60
        assert deepseek_usage.cache_hit_rate == pytest.approx(0.8)

        assert parse_usage(None) == Usage()

    def test_build_payload_serializes_all_message_roles_and_blocks(self) -> None:
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "README.md"}')
        req = ModelRequest(
            system=(
                SystemSection("identity", "You are Meteor."),
                SystemSection("rules", "Prefer read_file for reading files."),
            ),
            messages=(
                Message.user("看看 README"),
                Message.assistant("先读文件", reasoning="用户想看 README", tool_calls=(call,)),
                Message.tool_result("c1", "# Meteor"),
                Message.harness("turn 1 | context 120 tokens"),
            ),
            tools=(
                ToolSpec(
                    name="read_file",
                    description="读取文件",
                    parameters={"type": "object", "properties": {"path": {"type": "string"}}},
                ),
            ),
            model="deepseek-reasoner",
            cache_key="agent-root",
        )

        payload = build_payload(req, harness_role="user_prefix", cache_key_field="prompt_cache_key")
        assert payload["model"] == "deepseek-reasoner"
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        assert payload["prompt_cache_key"] == "agent-root"
        assert len(payload["tools"]) == 1
        assert payload["tools"][0]["function"]["name"] == "read_file"

        msgs = payload["messages"]
        assert msgs[0] == {
            "role": "system",
            "content": "You are Meteor.\n\nPrefer read_file for reading files.",
        }
        assert msgs[1] == {"role": "user", "content": "看看 README"}
        assert msgs[2]["role"] == "assistant"
        assert msgs[2]["reasoning_content"] == "用户想看 README"
        assert msgs[2]["tool_calls"][0]["id"] == "c1"
        assert msgs[3] == {"role": "tool", "tool_call_id": "c1", "content": "# Meteor"}
        assert msgs[4] == {"role": "user", "content": "[harness] turn 1 | context 120 tokens"}

        # developer 角色映射模式
        dev_payload = build_payload(req, harness_role="developer")
        assert dev_payload["messages"][4] == {
            "role": "developer",
            "content": "turn 1 | context 120 tokens",
        }

    def test_build_payload_requires_model_name(self) -> None:
        req = make_request(model="")
        with pytest.raises(ValueError, match="model"):
            build_payload(req, default_model="")


class TestStreamingSuccess:
    async def test_streams_text_and_usage_with_prefix_cache(self) -> None:
        script = parse_replies(
            [
                {"text": "第一轮回复：你好世界！"},
                {"text": "第二轮回复：继续处理。"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(
                base_url=fake.base_url,
                api_key="test-key",
            ) as provider:
                req1 = make_request((Message.user("第一步"),))
                events1 = await collect_stream(provider, req1)
                reasoning1, text1, calls1, done1 = assemble_events(events1)

                req2 = make_request(
                    (
                        Message.user("第一步"),
                        Message.assistant(text1),
                        Message.user("第二步"),
                    )
                )
                events2 = await collect_stream(provider, req2)
                _r2, text2, _c2, done2 = assemble_events(events2)

            assert fake.captures[0].stream is True

        assert reasoning1 == ""
        assert text1 == "第一轮回复：你好世界！"
        assert calls1 == []
        assert done1.finish_reason == "stop"
        assert done1.usage.prompt_tokens > 0
        assert done1.usage.cached_tokens == 0

        assert text2 == "第二轮回复：继续处理。"
        assert done2.usage.cached_tokens > 0
        assert done2.usage.cache_hit_rate > 0.0

    async def test_streams_reasoning_content_and_roundtrips_in_script(self) -> None:
        script = parse_replies(
            [
                {
                    "reasoning": "先分析用户意图，再决定直接回答。",
                    "text": "答案是 42。",
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
            captures = list(fake.captures)

        reasoning, text, calls, done = assemble_events(events)
        assert reasoning == "先分析用户意图，再决定直接回答。"
        assert text == "答案是 42。"
        assert calls == []
        assert done.finish_reason == "stop"
        # 验证 M0 的导出与往返自检也无损支持 reasoning
        exported = export_script(captures)
        assert exported[0]["reasoning"] == "先分析用户意图，再决定直接回答。"
        assert roundtrip_check(captures) == []
        assert roundtrip_check(captures, script) == []

    async def test_streams_multiple_tool_calls_with_reasoning(self) -> None:
        script = parse_replies(
            [
                {
                    "reasoning": "需要同时读文件和列目录。",
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "README.md"}},
                        {"id": "c2", "name": "bash", "arguments": {"command": "ls -1"}},
                    ],
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())

        reasoning, text, calls, done = assemble_events(events)
        assert reasoning == "需要同时读文件和列目录。"
        assert text == ""
        assert done.finish_reason == "tool_calls"
        assert len(calls) == 2
        assert calls[0].id == "c1"
        assert calls[0].name == "read_file"
        assert json.loads(calls[0].arguments_raw) == {"path": "README.md"}
        assert calls[1].id == "c2"
        assert calls[1].name == "bash"
        assert json.loads(calls[1].arguments_raw) == {"command": "ls -1"}

    async def test_deepseek_cache_usage_override_normalized(self) -> None:
        script = parse_replies(
            [
                {
                    "text": "ok",
                    "usage": {
                        "prompt_tokens": 400,
                        "completion_tokens": 20,
                        "prompt_tokens_details": {},
                        "cache_creation_input_tokens": None,
                        "prompt_cache_hit_tokens": 320,
                        "prompt_cache_miss_tokens": 80,
                    },
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
        _, _, _, done = assemble_events(events)
        assert done.usage.prompt_tokens == 400
        assert done.usage.cached_tokens == 320
        assert done.usage.cache_creation_tokens == 0, "miss 是未命中，不是缓存创建（M5-5）"
        assert done.usage.uncached_tokens == 80
        assert done.usage.cache_hit_rate == pytest.approx(0.8)


class TestFaultsAndErrors:
    async def test_http_error_raises_model_http_error(self) -> None:
        script = parse_script(
            [
                {
                    "type": "fault",
                    "fault": "http_error",
                    "status": 429,
                    "body": {"error": {"message": "rate limited"}},
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect_stream(provider, make_request())
        assert exc_info.value.status_code == 429
        assert "rate limited" in str(exc_info.value)

    async def test_timeout_raises_model_timeout_error(self) -> None:
        script = parse_script([{"type": "fault", "fault": "timeout", "seconds": 2.0}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url, timeout=0.1) as provider:
                with pytest.raises(ModelTimeoutError):
                    await collect_stream(provider, make_request())

    async def test_malformed_stream_raises_model_stream_error(self) -> None:
        script = parse_script([{"type": "fault", "fault": "malformed_stream"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelStreamError, match="JSON"):
                    await collect_stream(provider, make_request())

    async def test_empty_reply_stream_yields_done_with_empty_content(self) -> None:
        script = parse_script([{"type": "fault", "fault": "empty_reply"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
        reasoning, text, calls, done = assemble_events(events)
        assert reasoning == ""
        assert text == ""
        assert calls == []
        assert done.finish_reason == "stop"

    async def test_truncated_stream_preserves_broken_json_and_length_reason(self) -> None:
        """截断时适配器忠实透传残缺 JSON 与 finish_reason='length'，由循环层整批拒执行。"""
        script = parse_script([{"type": "fault", "fault": "truncated"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
        _reasoning, _text, calls, done = assemble_events(events)
        assert done.finish_reason == "length"
        assert len(calls) == 1
        with pytest.raises(json.JSONDecodeError):
            json.loads(calls[0].arguments_raw)

    async def test_connection_error_when_server_down(self) -> None:
        fake = FakeModel(parse_replies([{"text": "x"}]))
        with fake:
            dead_url = fake.base_url
        async with ChatCompletionsProvider(base_url=dead_url, timeout=1.0) as provider:
            with pytest.raises(ModelConnectionError):
                await collect_stream(provider, make_request())

    async def test_loopback_bypasses_env_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """回环端点即使在恶劣代理环境变量下也能直连。"""
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        with FakeModel(parse_replies([{"text": "直连成功"}])) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
        _, text, _, _ = assemble_events(events)
        assert text == "直连成功"


    async def test_in_stream_error_chunk_raises_model_stream_error(self) -> None:
        """HTTP 200 建立后 SSE 流中夹带 {"error": ...} 分片时必须明确报错。"""
        import http.server
        import threading

        class ErrorStreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"error": {"message": "upstream overloaded"}}\n\n')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ErrorStreamHandler)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            host, port = server.server_address[:2]
            base_url = f"http://{host}:{port}/v1"
            async with ChatCompletionsProvider(base_url=base_url) as provider:
                with pytest.raises(ModelStreamError, match="upstream overloaded"):
                    await collect_stream(provider, make_request())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class TestCancellation:
    async def test_already_cancelled_token_fails_before_request(self) -> None:
        token = CancelToken()
        token.cancel("提前取消")
        with FakeModel(parse_replies([{"text": "不应发出"}])) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(CancelError, match="提前取消"):
                    await collect_stream(provider, make_request(), cancel=token)
            assert fake.captures == []

    async def test_cancel_while_waiting_for_headers(self) -> None:
        """服务器挂起未吐响应头时触发取消，应立刻抛出 CancelError 而不死等超时。"""
        import asyncio

        token = CancelToken()
        script = parse_script([{"type": "fault", "fault": "timeout", "seconds": 5.0}])

        async def cancel_soon() -> None:
            await asyncio.sleep(0.05)
            token.cancel("用户中断连接")

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url, timeout=5.0) as provider:
                canceller = asyncio.create_task(cancel_soon())
                with pytest.raises(CancelError, match="用户中断连接"):
                    await asyncio.wait_for(
                        collect_stream(provider, make_request(), cancel=token),
                        timeout=1.0,
                    )
                await canceller

    async def test_cancel_mid_stream_stops_reading_promptly(self) -> None:
        """流式读到一半触发取消：能收到前面分片，取消后立刻抛 CancelError 且不挂起。"""
        token = CancelToken()
        long_text = "这是一段很长的流式输出，用来测试中途取消能力。" * 4
        with FakeModel(parse_replies([{"text": long_text}]), chunk_delay=0.02) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url, timeout=5.0) as provider:
                received: list[str] = []
                with pytest.raises(CancelError, match="中途停止"):
                    async for event in provider.stream(make_request(), token):
                        if isinstance(event, TextDelta):
                            received.append(event.text)
                            if len(received) >= 2:
                                token.cancel("中途停止")
                assert len(received) == 2


class TestModelLayerDiscipline:
    def test_chat_completions_provider_satisfies_protocol(self) -> None:
        """静态类型与运行期契约验证：ChatCompletionsProvider 必须满足 ModelProvider 协议。"""
        provider: ModelProvider = ChatCompletionsProvider(base_url="http://127.0.0.1:9999/v1")
        assert hasattr(provider, "stream")

    def test_model_layer_does_not_import_agent_or_tools_or_app(self) -> None:
        """按架构分层图，model/ 不得向上依赖 agent/、tools/、context/、app/。"""
        forbidden = ("meteor.agent", "meteor.tools", "meteor.context", "meteor.app")
        for path in sorted(Path("src/meteor/model").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden), f"{path} 导入了 {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden), f"{path} 导入了 {node.module}"
