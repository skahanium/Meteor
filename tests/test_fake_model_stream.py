"""流式 SSE 与既有故障的测试（新故障见 test_m5_faults.py）。

流式最关键的性质：**把 chunk 拼起来必须等于非流式的结果**。
假模型流式写错，M1 的循环会拿到残缺的内容而测试却发现不了。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx

from meteor.testing.fake_model import FakeModel
from meteor.testing.script import ScriptStep, parse_replies, parse_script


def post(fake: FakeModel, timeout: float = 5, **extra: object) -> httpx.Response:
    body: dict[str, object] = {"model": "fake", "messages": [], **extra}
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        return client.post(f"{fake.base_url}/chat/completions", json=body)


def iter_chunks(response: httpx.Response) -> Iterator[dict[str, Any]]:
    """解析 SSE 响应，逐个产出 chunk 对象。"""
    for line in response.text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :]
        if payload == "[DONE]":
            return
        yield json.loads(payload)


class TestStreamText:
    def test_content_type_is_event_stream(self) -> None:
        with FakeModel(parse_replies([{"text": "你好"}])) as fake:
            response = post(fake, stream=True)
        assert response.headers["content-type"] == "text/event-stream"

    def test_stream_ends_with_done(self) -> None:
        with FakeModel(parse_replies([{"text": "你好"}])) as fake:
            response = post(fake, stream=True)
        assert response.text.rstrip().endswith("data: [DONE]")

    def test_chunks_reassemble_to_full_text(self) -> None:
        """把 delta.content 拼起来，必须等于原始文本。"""
        text = "你好世界，这是一段用于验证流式拼装的文本。"
        with FakeModel(parse_replies([{"text": text}])) as fake:
            response = post(fake, stream=True)
        assembled = "".join(
            chunk["choices"][0]["delta"].get("content", "")
            for chunk in iter_chunks(response)
            if chunk["choices"]
        )
        assert assembled == text

    def test_first_chunk_has_role(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            response = post(fake, stream=True)
        first = next(iter_chunks(response))
        assert first["choices"][0]["delta"]["role"] == "assistant"

    def test_text_arrives_in_multiple_chunks(self) -> None:
        """长文本要真的分片，不能一次性全给——否则测不出流式解析的问题。"""
        with FakeModel(parse_replies([{"text": "一二三四五六七八九十甲乙丙丁"}])) as fake:
            response = post(fake, stream=True)
        content_chunks = [
            c
            for c in iter_chunks(response)
            if c["choices"] and c["choices"][0]["delta"].get("content")
        ]
        assert len(content_chunks) > 1

    def test_finish_reason_in_last_choice_chunk(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            response = post(fake, stream=True)
        with_choices = [c for c in iter_chunks(response) if c["choices"]]
        assert with_choices[-1]["choices"][0]["finish_reason"] == "stop"

    def test_usage_chunk_separate(self) -> None:
        """usage 在 choices 为空的单独 chunk 里。"""
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            response = post(fake, stream=True)
        usage_chunks = [c for c in iter_chunks(response) if "usage" in c and not c["choices"]]
        assert len(usage_chunks) == 1
        assert usage_chunks[0]["usage"]["total_tokens"] > 0


class TestStreamToolCalls:
    def _tool_script(self) -> list[ScriptStep]:
        return parse_replies(
            [{"tool_calls": [{"id": "call_a", "name": "bash", "arguments": {"command": "ls -1"}}]}]
        )

    def test_tool_call_reassembles(self) -> None:
        """把分片的 arguments 拼起来，必须等于完整 JSON。"""
        with FakeModel(self._tool_script()) as fake:
            response = post(fake, stream=True)
        name, args = "", ""
        for chunk in iter_chunks(response):
            if not chunk["choices"]:
                continue
            for call in chunk["choices"][0]["delta"].get("tool_calls") or []:
                fn = call.get("function", {})
                name = fn.get("name") or name
                args += fn.get("arguments", "")
        assert name == "bash"
        assert json.loads(args) == {"command": "ls -1"}

    def test_id_and_name_only_once(self) -> None:
        """id 和 name 只在第一个分片给出，后续分片只有 arguments。"""
        with FakeModel(self._tool_script()) as fake:
            response = post(fake, stream=True)
        with_id = [
            call
            for chunk in iter_chunks(response)
            if chunk["choices"]
            for call in chunk["choices"][0]["delta"].get("tool_calls") or []
            if call.get("id")
        ]
        assert len(with_id) == 1

    def test_index_identifies_call_position(self) -> None:
        """多个工具调用时靠 index 区分是第几个。"""
        script = parse_replies(
            [{"tool_calls": [{"id": "a", "name": "one"}, {"id": "b", "name": "two"}]}]
        )
        with FakeModel(script) as fake:
            response = post(fake, stream=True)
        indices = {
            call["index"]
            for chunk in iter_chunks(response)
            if chunk["choices"]
            for call in chunk["choices"][0]["delta"].get("tool_calls") or []
            if "index" in call
        }
        assert indices == {0, 1}

    def test_finish_reason_is_tool_calls(self) -> None:
        with FakeModel(self._tool_script()) as fake:
            response = post(fake, stream=True)
        with_choices = [c for c in iter_chunks(response) if c["choices"]]
        assert with_choices[-1]["choices"][0]["finish_reason"] == "tool_calls"


class TestStreamMatchesNonStream:
    def test_same_text(self) -> None:
        """同一步剧本，流式与非流式拼出来的文本必须相同。

        两次请求要各用一个独立的服务器：剧本只有一步，同一个服务器发第二次会耗尽。
        """
        text = "流式与非流式应当一致。"
        with FakeModel(parse_replies([{"text": text}])) as fake:
            plain = post(fake, stream=False).json()["choices"][0]["message"]["content"]
        with FakeModel(parse_replies([{"text": text}])) as fake:
            response = post(fake, stream=True)
        streamed = "".join(
            c["choices"][0]["delta"].get("content", "") for c in iter_chunks(response) if c["choices"]
        )
        assert streamed == plain == text

    def test_same_tool_call(self) -> None:
        script = parse_replies([{"tool_calls": [{"id": "x", "name": "bash", "arguments": {"command": "ls"}}]}])
        with FakeModel(script) as fake:
            plain_call = post(fake, stream=False).json()["choices"][0]["message"]["tool_calls"][0]
        with FakeModel(script) as fake:
            response = post(fake, stream=True)
        name, args = "", ""
        for chunk in iter_chunks(response):
            if not chunk["choices"]:
                continue
            for call in chunk["choices"][0]["delta"].get("tool_calls") or []:
                fn = call.get("function", {})
                name = fn.get("name") or name
                args += fn.get("arguments", "")
        assert name == plain_call["function"]["name"]
        assert json.loads(args) == json.loads(plain_call["function"]["arguments"])

    def test_capture_records_stream_flag(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            post(fake, stream=True)
            assert fake.captures[0].stream is True


class TestFaults:
    def test_timeout_hangs_then_504(self) -> None:
        """timeout 会挂住——调用方必须自己超时放弃。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "timeout", "seconds": 0.3}])) as fake:
            response = post(fake)
        assert response.status_code == 504

    def test_timeout_caller_gives_up(self) -> None:
        """挂得比调用方超时久时，调用方应当抛出超时，且服务器退出时立刻唤醒不卡顿。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "timeout", "seconds": 2.0}])) as fake:
            try:
                post(fake, timeout=0.1)
            except httpx.TimeoutException:
                return
        raise AssertionError("调用方应当超时")

    def test_http_error_returns_status(self) -> None:
        script = parse_script([{"type": "fault", "fault": "http_error", "status": 429}])
        with FakeModel(script) as fake:
            response = post(fake)
        assert response.status_code == 429

    def test_http_error_custom_body(self) -> None:
        script = parse_script(
            [{"type": "fault", "fault": "http_error", "status": 500, "body": {"error": {"code": "boom"}}}]
        )
        with FakeModel(script) as fake:
            response = post(fake)
        assert response.json()["error"]["code"] == "boom"

    def test_empty_reply(self) -> None:
        """200 但内容为空、也没有工具调用——harness 必须重试而不是当成结束。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "empty_reply"}])) as fake:
            body = post(fake).json()
        choice = body["choices"][0]
        assert choice["message"]["content"] == ""
        assert "tool_calls" not in choice["message"]
        assert choice["finish_reason"] == "stop"

    def test_truncated_has_broken_json(self) -> None:
        """finish_reason=length 且工具参数是残缺 JSON——harness 必须整批不执行。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "truncated"}])) as fake:
            body = post(fake).json()
        choice = body["choices"][0]
        assert choice["finish_reason"] == "length"
        args = choice["message"]["tool_calls"][0]["function"]["arguments"]
        try:
            json.loads(args)
        except json.JSONDecodeError:
            return
        raise AssertionError(f"参数应当是残缺 JSON，实际：{args!r}")

    def test_malformed_stream_emits_garbage(self) -> None:
        """SSE 流里混入非 JSON 的行——harness 的解析必须容错。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "malformed_stream"}])) as fake:
            response = post(fake, stream=True)
        assert "这不是 JSON" in response.text

    def test_fault_still_recorded_in_capture(self) -> None:
        """故障也要抓包，否则出问题时无法回溯。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "http_error", "status": 500}])) as fake:
            post(fake)
            capture = fake.captures[0]
        assert capture.reply["fault"] == "http_error"

    def test_fault_consumes_one_step(self) -> None:
        """故障占一步剧本，下一步照常。"""
        script = parse_script([{"type": "fault", "fault": "http_error", "status": 500}, {"text": "恢复"}])
        with FakeModel(script) as fake:
            assert post(fake).status_code == 500
            assert post(fake).json()["choices"][0]["message"]["content"] == "恢复"


    def test_empty_reply_stream(self) -> None:
        """stream=True 时，empty_reply 必须按 SSE 流式返回空内容与 stop。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "empty_reply"}])) as fake:
            response = post(fake, stream=True)
        assert response.headers["content-type"] == "text/event-stream"
        chunks = list(iter_chunks(response))
        with_choices = [c for c in chunks if c["choices"]]
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in with_choices)
        assert text == ""
        assert with_choices[-1]["choices"][0]["finish_reason"] == "stop"

    def test_truncated_stream(self) -> None:
        """stream=True 时，truncated 必须按 SSE 流式返回残缺 JSON 与 finish_reason=length。"""
        with FakeModel(parse_script([{"type": "fault", "fault": "truncated"}])) as fake:
            response = post(fake, stream=True)
        assert response.headers["content-type"] == "text/event-stream"
        chunks = list(iter_chunks(response))
        with_choices = [c for c in chunks if c["choices"]]
        args = "".join(
            call.get("function", {}).get("arguments", "")
            for c in with_choices
            for call in c["choices"][0]["delta"].get("tool_calls") or []
        )
        assert with_choices[-1]["choices"][0]["finish_reason"] == "length"
        try:
            json.loads(args)
        except json.JSONDecodeError:
            return
        raise AssertionError(f"流式参数应当是残缺 JSON，实际：{args!r}")
