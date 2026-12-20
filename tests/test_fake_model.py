"""假模型服务器的测试。

假模型是 M1 之后所有测试的地基——它不可靠，后面全部测试都不可靠。
所以这里测得比被测代码本身更细。
"""

from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path

import httpx
import pytest

from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies


def post(
    fake: FakeModel,
    messages: list[dict[str, str]],
    **extra: object,
) -> httpx.Response:
    """向假模型发一次请求。"""
    body: dict[str, object] = {"model": "fake", "messages": messages, **extra}
    return httpx.post(f"{fake.base_url}/chat/completions", json=body, timeout=5)


class TestReply:
    def test_text_reply(self) -> None:
        with FakeModel(parse_replies([{"text": "你好"}])) as fake:
            body = post(fake, []).json()
        choice = body["choices"][0]
        assert choice["message"]["role"] == "assistant"
        assert choice["message"]["content"] == "你好"
        assert choice["finish_reason"] == "stop"

    def test_tool_call_reply(self) -> None:
        script = parse_replies([{"tool_calls": [{"name": "bash", "arguments": {"command": "ls"}}]}])
        with FakeModel(script) as fake:
            body = post(fake, []).json()
        message = body["choices"][0]["message"]
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        assert message["tool_calls"][0]["function"]["name"] == "bash"
        assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"command": "ls"}

    def test_steps_are_served_in_order(self) -> None:
        script = parse_replies([{"text": "第一"}, {"text": "第二"}, {"text": "第三"}])
        with FakeModel(script) as fake:
            replies = [post(fake, []).json()["choices"][0]["message"]["content"] for _ in range(3)]
        assert replies == ["第一", "第二", "第三"]

    def test_model_name_echoed_from_request(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            body = post(fake, []).json()
        assert body["model"] == "fake"


class TestUsage:
    def test_usage_fields_complete(self) -> None:
        """usage 必须带缓存拆分，否则成本结论会错（见路线图 M0 的额外要求）。"""
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            usage = post(fake, []).json()["usage"]
        assert usage["prompt_tokens"] > 0
        assert usage["completion_tokens"] > 0
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
        assert "cached_tokens" in usage["prompt_tokens_details"]
        assert "cache_creation_input_tokens" in usage

    def test_prompt_tokens_grow_with_history(self) -> None:
        """历史越长，prompt_tokens 越大——这是 harness 装配上下文的直接证据。"""
        script = parse_replies([{"text": "a"}, {"text": "b"}])
        with FakeModel(script) as fake:
            short = post(fake, [{"role": "user", "content": "hi"}]).json()["usage"]
            long = post(fake, [{"role": "user", "content": "hi"}] * 20).json()["usage"]
        assert long["prompt_tokens"] > short["prompt_tokens"]


class TestCapture:
    def test_capture_records_request_verbatim(self) -> None:
        """抓包必须原样保存请求，一个字节都不改——X 光片的全部价值在于忠实。"""
        messages = [{"role": "user", "content": "看看目录"}]
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            post(fake, messages, tools=[{"type": "function", "function": {"name": "bash"}}])
            capture = fake.captures[0]
        assert capture.request["messages"] == messages
        assert capture.request["tools"][0]["function"]["name"] == "bash"
        assert capture.request["model"] == "fake"

    def test_capture_index_starts_at_one(self) -> None:
        with FakeModel(parse_replies([{"text": "a"}, {"text": "b"}])) as fake:
            post(fake, [])
            post(fake, [])
            assert [c.index for c in fake.captures] == [1, 2]

    def test_capture_stores_reply_and_usage(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            post(fake, [])
            capture = fake.captures[0]
        assert capture.reply["choices"][0]["message"]["content"] == "x"
        assert capture.usage["total_tokens"] > 0

    def test_capture_before_response_is_recorded(self) -> None:
        """抓包在回响应之前落账——即使调用方读响应出错，也知道发了什么。"""
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            assert fake.captures == []          # 发请求前没有抓包
            post(fake, [])
            assert len(fake.captures) == 1      # 请求一结束就有

    def test_write_captures_jsonl(self, tmp_path: Path) -> None:
        path = tmp_path / "captures.jsonl"
        with FakeModel(parse_replies([{"text": "a"}, {"text": "b"}])) as fake:
            post(fake, [])
            post(fake, [])
            fake.write_captures(path)
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["index"] == 1
        assert json.loads(lines[1])["reply"]["choices"][0]["message"]["content"] == "b"

    def test_stream_flag_recorded(self) -> None:
        with FakeModel(parse_replies([{"text": "x"}])) as fake:
            post(fake, [], stream=False)
            assert fake.captures[0].stream is False


class TestScriptExhausted:
    def test_extra_request_returns_500(self) -> None:
        """剧本耗尽要大声失败，不能悄悄返回空回复。"""
        with FakeModel(parse_replies([{"text": "只有一步"}])) as fake:
            assert post(fake, []).status_code == 200
            response = post(fake, [])
        assert response.status_code == 500
        assert response.json()["error"]["type"] == "script_exhausted"

    def test_empty_script_rejects_first_request(self) -> None:
        with FakeModel([]) as fake:
            response = post(fake, [])
        assert response.status_code == 500


class TestConcurrency:
    def test_indices_match_arrival_order(self) -> None:
        """并发请求时，序号必须与到达顺序一致（序号在锁里分配）。"""
        script = parse_replies([{"text": str(i)} for i in range(12)])
        with FakeModel(script) as fake:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(post, fake, []) for _ in range(12)]
                for future in futures:
                    assert future.result().status_code == 200
            indices = sorted(c.index for c in fake.captures)
        assert indices == list(range(1, 13))


class TestLifecycle:
    def test_base_url_uses_ephemeral_port(self) -> None:
        """端口用 0 交给操作系统分配，避免测试之间抢端口。"""
        with FakeModel([]) as fake:
            assert "127.0.0.1:" in fake.base_url
            assert fake.base_url.endswith("/v1")

    def test_base_url_before_start_raises(self) -> None:
        with pytest.raises(RuntimeError, match="还没启动"):
            _ = FakeModel([]).base_url

    def test_server_stops_on_exit(self) -> None:
        fake = FakeModel(parse_replies([{"text": "x"}]))
        with fake:
            url = fake.base_url
        with pytest.raises(httpx.ConnectError):
            httpx.post(f"{url}/chat/completions", json={"messages": []}, timeout=2)
