"""M5-1 可靠性测试基座：新故障、错误响应头与剧本往返。

每个新故障一个独立用例，并且都在真实 `ChatCompletionsProvider` 下复现——
故障在假模型里能造出来不算数，适配器必须先接得住。
"""

from __future__ import annotations

import json

import httpx
import pytest

from meteor.cancel import CancelToken
from meteor.model import (
    ChatCompletionsProvider,
    ModelConnectionError,
    ModelHTTPError,
    ModelStreamError,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import (
    FAULTS,
    FaultStep,
    export_script,
    parse_script,
    roundtrip_check,
)
from meteor.types import Message, ModelRequest, ModelStreamEvent, TextDelta


def make_request() -> ModelRequest:
    return ModelRequest(
        system=(),
        messages=(Message.user("你好"),),
        tools=(),
        model="deepseek-chat",
    )


async def collect_stream(
    provider: ChatCompletionsProvider, request: ModelRequest
) -> list[ModelStreamEvent]:
    events: list[ModelStreamEvent] = []
    async for event in provider.stream(request, CancelToken()):
        events.append(event)
    return events


def post(fake: FakeModel, *, stream: bool = True, **extra: object) -> httpx.Response:
    body: dict[str, object] = {"model": "fake", "messages": [], "stream": stream, **extra}
    with httpx.Client(trust_env=False, timeout=5) as client:
        return client.post(f"{fake.base_url}/chat/completions", json=body)


class TestNewFaults:
    async def test_stream_cut_raises_premature_end_and_keeps_emitted_delta(self) -> None:
        """流提前结束：先产出 delta，再报"提前结束"（重试必须考虑已产出 delta）。"""
        script = parse_script([{"type": "fault", "fault": "stream_cut"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                received: list[ModelStreamEvent] = []
                with pytest.raises(ModelStreamError, match="提前结束"):
                    async for event in provider.stream(make_request(), CancelToken()):
                        received.append(event)
            assert fake.captures[0].reply["fault"] == "stream_cut"
        assert sum(isinstance(e, TextDelta) for e in received) == 1

    async def test_empty_stream_raises_empty_error(self) -> None:
        """空流：200 的 SSE 响应零 chunk，报"为空"。"""
        script = parse_script([{"type": "fault", "fault": "empty_stream"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelStreamError, match="为空"):
                    await collect_stream(provider, make_request())
            assert fake.captures[0].reply["fault"] == "empty_stream"

    async def test_connection_reset_raises_connection_error(self) -> None:
        """断连：响应头发出后连接被截断，适配器必须抛 ModelConnectionError。"""
        script = parse_script([{"type": "fault", "fault": "connection_reset"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelConnectionError):
                    await collect_stream(provider, make_request())
            assert fake.captures[0].reply["fault"] == "connection_reset"

    async def test_retry_after_raises_http_error_with_header(self) -> None:
        """retry_after：429 + Retry-After 响应头，错误对象必须保留它。"""
        script = parse_script(
            [{"type": "fault", "fault": "retry_after", "headers": {"Retry-After": "3"}}]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect_stream(provider, make_request())
            assert fake.captures[0].reply["fault"] == "retry_after"
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers["Retry-After"] == "3"

    async def test_retry_after_default_header_is_one_second(self) -> None:
        script = parse_script([{"type": "fault", "fault": "retry_after"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect_stream(provider, make_request())
        assert exc_info.value.headers.get("Retry-After") == "1"


class TestHTTPErrorHeaders:
    async def test_http_error_carries_response_headers(self) -> None:
        script = parse_script(
            [
                {
                    "type": "fault",
                    "fault": "http_error",
                    "status": 429,
                    "headers": {"Retry-After": "7", "X-Trace": "abc"},
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect_stream(provider, make_request())
        error = exc_info.value
        assert error.status_code == 429
        assert error.headers["Retry-After"] == "7"
        assert error.headers["X-Trace"] == "abc"

    async def test_no_retry_after_header_means_no_key(self) -> None:
        """没给 Retry-After 时错误对象仍有字典可查（含基础响应头），不会抛键错误。"""
        script = parse_script([{"type": "fault", "fault": "http_error", "status": 500}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                with pytest.raises(ModelHTTPError) as exc_info:
                    await collect_stream(provider, make_request())
        assert isinstance(exc_info.value.headers, dict)
        assert "Retry-After" not in exc_info.value.headers

    def test_model_http_error_direct_construction_signature(self) -> None:
        """带默认值的扩展不破坏既有三参数调用。"""
        old_style = ModelHTTPError(429, {"error": {"message": "slow down"}})
        assert old_style.headers == {}
        with_headers = ModelHTTPError(429, {}, headers={"Retry-After": "2"})
        assert with_headers.headers == {"Retry-After": "2"}


class TestScriptRoundtripOfNewFields:
    def test_headers_roundtrip_through_export_and_parse(self) -> None:
        """抓包 → 剧本 dict → 解析：headers 与 status 不丢（to_dict 往返）。"""
        script = parse_script(
            [{"type": "fault", "fault": "retry_after", "headers": {"Retry-After": "5"}}]
        )
        with FakeModel(script) as fake:
            assert post(fake, stream=False).status_code == 429
            captures = list(fake.captures)
        exported = export_script(captures)
        assert exported[0]["headers"] == {"Retry-After": "5"}
        assert exported[0]["status"] == 429
        reparsed = parse_script(exported)[0]
        assert isinstance(reparsed, FaultStep)
        assert reparsed.headers == {"Retry-After": "5"}
        assert roundtrip_check(captures) == []
        assert roundtrip_check(captures, script) == []

    def test_headers_roundtrip_detects_mismatch(self) -> None:
        script = parse_script(
            [{"type": "fault", "fault": "retry_after", "headers": {"Retry-After": "5"}}]
        )
        with FakeModel(script) as fake:
            post(fake, stream=False)
            captures = list(fake.captures)
        wrong = parse_script(
            [{"type": "fault", "fault": "retry_after", "headers": {"Retry-After": "9"}}]
        )
        assert any("响应头" in p for p in roundtrip_check(captures, wrong))

    def test_export_parse_keeps_truncated_tool_config(self) -> None:
        script = parse_script(
            [
                {
                    "type": "fault",
                    "fault": "truncated",
                    "tool_name": "write_file",
                    "arguments_raw": '{"path": "a.txt", "content": "半',
                }
            ]
        )
        with FakeModel(script) as fake:
            assert post(fake, stream=False).status_code == 200
            captures = list(fake.captures)
        exported = export_script(captures)
        assert exported[0]["tool_name"] == "write_file"
        assert exported[0]["arguments_raw"] == '{"path": "a.txt", "content": "半'
        reparsed = parse_script(exported)[0]
        assert isinstance(reparsed, FaultStep)
        assert reparsed.tool_name == "write_file"
        assert roundtrip_check(captures) == []

    def test_times_expands_into_consecutive_faults_and_recovers(self) -> None:
        """times=2：前两次失败，第三次成功——重试测试的现成素材。"""
        script = parse_script(
            [
                {"type": "fault", "fault": "http_error", "status": 500, "times": 2},
                {"text": "恢复了"},
            ]
        )
        faults = [s for s in script if isinstance(s, FaultStep)]
        assert len(faults) == 2
        assert all(s.times == 1 for s in faults)
        with FakeModel(script) as fake:
            assert post(fake, stream=False).status_code == 500
            assert post(fake, stream=False).status_code == 500
            last = post(fake, stream=False)
            assert last.status_code == 200
            assert last.json()["choices"][0]["message"]["content"] == "恢复了"
            assert len(fake.captures) == 3
            assert roundtrip_check(fake.captures, script) == []

    def test_times_must_be_positive_integer(self) -> None:
        for bad in (0, -1, True, 1.5, "2"):
            with pytest.raises(ValueError, match="times"):
                parse_script([{"type": "fault", "fault": "timeout", "times": bad}])

    def test_headers_must_be_string_mapping(self) -> None:
        with pytest.raises(ValueError, match="headers"):
            parse_script(
                [{"type": "fault", "fault": "http_error", "headers": {"Retry-After": 1}}]
            )
        with pytest.raises(ValueError, match="headers"):
            parse_script([{"type": "fault", "fault": "http_error", "headers": ["Retry-After"]}])

    def test_truncated_defaults_unchanged_for_old_scripts(self) -> None:
        step = parse_script([{"type": "fault", "fault": "truncated"}])[0]
        assert isinstance(step, FaultStep)
        assert step.tool_name == "bash"
        assert step.arguments_raw == '{"command": "ls -1 && wc'

    def test_all_nine_faults_parse(self) -> None:
        assert len(FAULTS) == 9
        steps = [s for s in parse_script([{"type": "fault", "fault": f} for f in FAULTS])]
        assert [s.fault for s in steps if isinstance(s, FaultStep)] == list(FAULTS)


class TestMalformedStreamObeysStreamFlag:
    def test_malformed_stream_non_stream_returns_invalid_json_body(self) -> None:
        """stream=False 时行为明确：200 但响应体不是合法 JSON（不假装正常回复）。"""
        script = parse_script([{"type": "fault", "fault": "malformed_stream"}])
        with FakeModel(script) as fake:
            response = post(fake, stream=False)
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/json"
            assert response.text == "这不是 JSON"
            with pytest.raises(json.JSONDecodeError):
                response.json()

    def test_malformed_stream_stream_true_still_emits_garbage(self) -> None:
        script = parse_script([{"type": "fault", "fault": "malformed_stream"}])
        with FakeModel(script) as fake:
            response = post(fake, stream=True)
        assert response.headers["content-type"] == "text/event-stream"
        assert "这不是 JSON" in response.text


class TestTruncatedConfiguration:
    async def test_truncated_stream_uses_configured_tool_and_args(self) -> None:
        script = parse_script(
            [
                {
                    "type": "fault",
                    "fault": "truncated",
                    "tool_name": "write_file",
                    "arguments_raw": '{"path": "a.txt", "content": "半',
                }
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                events = await collect_stream(provider, make_request())
        done = events[-1]
        assert getattr(done, "finish_reason") == "length"
        from meteor.types import ToolCallDelta

        calls = [e for e in events if isinstance(e, ToolCallDelta)]
        assert calls[0].name == "write_file"
        assert "".join(e.arguments_delta for e in calls) == '{"path": "a.txt", "content": "半'
