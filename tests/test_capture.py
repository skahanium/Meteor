"""X 光渲染器的测试。

X 光片的全部价值在于**忠实**：打印出来的东西必须和模型收到的一模一样。
所以这里重点测两件事——原样呈现、前缀对比正确。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from meteor.testing.capture import (
    Capture,
    compute_prefix_match,
    message_text,
    estimate_tokens,
    item_label,
    load_captures,
    prefix_status,
    render,
    token_ledger,
)


def make_capture(index: int, messages: list[dict[str, Any]], **extra: Any) -> Capture:
    """构造一条抓包（测试专用，不起服务器）。"""
    request: dict[str, Any] = {"model": "m", "messages": messages, **extra}
    return Capture(
        index=index,
        ts="2026-12-20T00:00:00+00:00",
        path="/v1/chat/completions",
        request=request,
        reply={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        usage={
            "prompt_tokens": estimate_tokens(request),
            "completion_tokens": 10,
            "total_tokens": estimate_tokens(request) + 10,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
        stream=False,
        latency_ms=1,
    )


SYSTEM = {"role": "system", "content": "You are a coding agent."}
USER = {"role": "user", "content": "看看目录"}


class TestLoadCaptures:
    def test_reads_jsonl(self, tmp_path: Path) -> None:
        path = tmp_path / "captures.jsonl"
        rows = [
            {"index": 1, "ts": "t", "path": "/p", "stream": False, "latency_ms": 1,
             "request": {"messages": []}, "reply": {}, "usage": {}},
            {"index": 2, "ts": "t", "path": "/p", "stream": False, "latency_ms": 1,
             "request": {"messages": []}, "reply": {}, "usage": {}},
        ]
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        assert len(load_captures(path)) == 2

    def test_skips_blank_lines(self, tmp_path: Path) -> None:
        path = tmp_path / "c.jsonl"
        path.write_text(
            '{"index": 1, "request": {"messages": []}, "reply": {}, "usage": {}}\n\n',
            encoding="utf-8",
        )
        assert len(load_captures(path)) == 1

    def test_empty_file(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.jsonl"
        path.write_text("", encoding="utf-8")
        assert load_captures(path) == []


class TestItemLabel:
    def test_message_roles(self) -> None:
        assert item_label({"role": "user", "content": "x"}) == "user"
        assert item_label({"role": "system", "content": "x"}) == "system"
        assert item_label({"role": "assistant", "content": "x"}) == "assistant"

    def test_tool_message(self) -> None:
        assert item_label({"role": "tool", "tool_call_id": "c1", "content": "out"}) == "tool 结果"

    def test_assistant_with_tool_calls(self) -> None:
        msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]}
        assert item_label(msg) == "工具调用"

    def test_multimodal_content(self) -> None:
        msg = {"role": "user", "content": [{"type": "text", "text": "看图"}]}
        assert item_label(msg) == "user"


class TestMessageText:
    def test_plain_string_content(self) -> None:
        assert message_text({"role": "user", "content": "你好"}) == "你好"

    def test_tool_calls_shown_when_content_empty(self) -> None:
        """assistant 请求工具时 content 常是空字符串，信息全在 tool_calls 里。"""
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}],
        }
        text = message_text(message)
        assert "bash" in text
        assert "ls" in text

    def test_tool_calls_shown_when_content_missing(self) -> None:
        message = {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "bash"}}]}
        assert "bash" in message_text(message)

    def test_text_and_tool_calls_both_shown(self) -> None:
        message = {
            "role": "assistant",
            "content": "我先看看目录",
            "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}],
        }
        text = message_text(message)
        assert "我先看看目录" in text
        assert "bash" in text

    def test_multimodal_blocks(self) -> None:
        message = {"role": "user", "content": [{"type": "text", "text": "看图"}]}
        assert "看图" in message_text(message)

    def test_multiple_tool_calls(self) -> None:
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "a", "function": {"name": "one", "arguments": "{}"}},
                {"id": "b", "function": {"name": "two", "arguments": "{}"}},
            ],
        }
        text = message_text(message)
        assert "one" in text and "two" in text


class TestPrefixStatus:
    def test_first_request_everything_is_new(self) -> None:
        current = [SYSTEM, USER]
        assert prefix_status(current, None) == ["新", "新"]

    def test_unchanged_prefix_marked_old(self) -> None:
        previous = [SYSTEM, USER]
        current = [SYSTEM, USER, {"role": "assistant", "content": "a"}]
        assert prefix_status(current, previous) == ["旧", "旧", "新"]

    def test_identical_requests_all_old(self) -> None:
        assert prefix_status([SYSTEM, USER], [SYSTEM, USER]) == ["旧", "旧"]

    def test_rewritten_middle_invalidates_everything_after(self) -> None:
        """改写中段会让它之后的全部失效——这正是"只追加不改写"要防的事。"""
        previous = [SYSTEM, USER, {"role": "assistant", "content": "a"}]
        current = [SYSTEM, {"role": "user", "content": "改过了"}, {"role": "assistant", "content": "a"}]
        status = prefix_status(current, previous)
        assert status[0] == "旧"
        assert status[1] == "新"   # 第 2 项被改写
        assert status[2] == "新"   # 之后的全部失效

    def test_dict_key_order_does_not_matter(self) -> None:
        """同一内容、键的顺序不同，不算改写。"""
        previous = [{"role": "user", "content": "x"}]
        current = [{"content": "x", "role": "user"}]
        assert prefix_status(current, previous) == ["旧"]

    def test_none_previous(self) -> None:
        assert prefix_status([USER], None) == ["新"]


class TestTokenLedger:
    def test_breaks_down_system_tools_messages(self) -> None:
        capture = make_capture(1, [SYSTEM, USER], tools=[{"type": "function", "function": {"name": "bash"}}])
        ledger = token_ledger(capture)
        assert ledger["messages"] > 0
        assert ledger["tools"] > 0
        assert ledger["total"] == ledger["messages"] + ledger["tools"]

    def test_no_tools(self) -> None:
        ledger = token_ledger(make_capture(1, [USER]))
        assert ledger["tools"] == 0

    def test_uses_reported_usage_when_available(self) -> None:
        """有真实 usage 时以它为准，估算值只作参考。"""
        capture = make_capture(1, [USER])
        capture.usage = {"prompt_tokens": 999, "completion_tokens": 1, "total_tokens": 1000,
                         "prompt_tokens_details": {"cached_tokens": 0}}
        assert token_ledger(capture)["reported_prompt"] == 999


class TestRender:
    def test_contains_every_request_index(self) -> None:
        captures = [make_capture(1, [USER]), make_capture(2, [USER, {"role": "assistant", "content": "a"}])]
        text = render(captures)
        assert "请求 #1" in text
        assert "请求 #2" in text

    def test_shows_message_content_verbatim(self) -> None:
        """忠实：消息内容必须原样出现。"""
        capture = make_capture(1, [{"role": "user", "content": "原文如此 abc123"}])
        assert "原文如此 abc123" in render([capture])

    def test_marks_old_and_new(self) -> None:
        captures = [
            make_capture(1, [SYSTEM, USER]),
            make_capture(2, [SYSTEM, USER, {"role": "assistant", "content": "a"}]),
        ]
        text = render(captures)
        assert "旧" in text and "新" in text

    def test_shows_tools(self) -> None:
        capture = make_capture(1, [USER], tools=[{"type": "function", "function": {"name": "bash"}}])
        assert "bash" in render([capture])

    def test_shows_token_ledger(self) -> None:
        text = render([make_capture(1, [USER])])
        assert "token" in text.lower()

    def test_long_content_truncated_not_hidden(self) -> None:
        """超长内容要截断显示，但必须说明被截断了——不能假装完整。"""
        capture = make_capture(1, [{"role": "user", "content": "x" * 500}])
        text = render([capture])
        assert "截断" in text

    def test_empty_captures(self) -> None:
        assert "没有" in render([])

    def test_fault_capture_marked(self) -> None:
        capture = make_capture(1, [USER])
        capture.reply = {"fault": "timeout"}
        assert "timeout" in render([capture])

    def test_stream_flag_shown(self) -> None:
        capture = make_capture(1, [USER])
        capture.stream = True
        assert "流式" in render([capture])


class TestEstimateTokens:
    def test_grows_with_length(self) -> None:
        assert estimate_tokens("x" * 100) > estimate_tokens("x" * 10)

    def test_never_zero(self) -> None:
        assert estimate_tokens("") >= 1


class TestToolsAndModelInvalidation:
    def test_tools_change_invalidates_all_messages(self) -> None:
        """tools 变更会让整个前缀缓存失效，即使 messages 前半段一字未改。"""
        t1 = [{"type": "function", "function": {"name": "bash", "description": "v1"}}]
        t2 = [{"type": "function", "function": {"name": "bash", "description": "v2"}}]
        c1 = make_capture(1, [SYSTEM, USER], tools=t1)
        c2 = make_capture(2, [SYSTEM, USER, {"role": "assistant", "content": "a"}], tools=t2)
        match = compute_prefix_match(c2.request, c1.request)
        assert match.tools_changed is True
        assert match.invalidated is True
        assert match.message_statuses == ("新", "新", "新")
        rendered = render([c1, c2])
        assert "前缀缓存失效" in rendered
        assert "前缀已失效" in rendered

    def test_model_change_invalidates_all_messages(self) -> None:
        c1 = make_capture(1, [SYSTEM, USER])
        c2 = make_capture(2, [SYSTEM, USER])
        c2.request["model"] = "other-model"
        match = compute_prefix_match(c2.request, c1.request)
        assert match.model_changed is True
        assert match.message_statuses == ("新", "新")
        assert "model 变更" in render([c1, c2])

    def test_ledger_supports_cache_split_and_deepseek_fields(self) -> None:
        c = make_capture(1, [SYSTEM, USER])
        c.usage = {
            "prompt_tokens": 200,
            "prompt_cache_hit_tokens": 150,
            "prompt_cache_miss_tokens": 50,
        }
        ledger = token_ledger(c)
        assert ledger["cached_tokens"] == 150
        # DeepSeek 的 miss 是未命中，不是缓存创建（M5-5 口径核实）
        assert ledger["cache_creation_tokens"] == 0
        assert ledger["uncached_tokens"] == 50
        assert ledger["cache_hit_rate"] == 0.75
        rendered = render([c])
        assert "缓存命中 150（75.0%）" in rendered


def test_message_text_displays_reasoning_content() -> None:
    msg = {"role": "assistant", "reasoning_content": "先想一步", "content": "再回答"}
    text = message_text(msg)
    assert "[思考] 先想一步" in text
    assert "再回答" in text
