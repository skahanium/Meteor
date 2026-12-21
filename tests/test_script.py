"""剧本模块的测试。

剧本是纯函数，不碰网络，所以这些测试很快，也不依赖任何外部状态。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meteor.testing.script import (
    FAULTS,
    FaultStep,
    ScriptStep,
    load_script,
    parse_replies,
    parse_script,
)


class TestParseScript:
    def test_empty_script(self) -> None:
        assert parse_script([]) == []

    def test_text_reply(self) -> None:
        step = parse_script([{"text": "目录里有一个 notes.md。"}])[0]
        assert isinstance(step, ScriptStep)
        assert step.text == "目录里有一个 notes.md。"
        assert step.tool_calls == ()

    def test_tool_call_with_object_arguments(self) -> None:
        """arguments 写成对象时，要转成 API 那样的 JSON 字符串。"""
        step = parse_script([{"tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]}])[0]
        assert isinstance(step, ScriptStep)
        call = step.tool_calls[0]
        assert call["function"]["name"] == "bash"
        assert json.loads(call["function"]["arguments"]) == {"command": "ls -1"}

    def test_tool_call_with_string_arguments(self) -> None:
        """arguments 已经写成字符串时，原样保留。"""
        step = parse_script([{"tool_calls": [{"name": "bash", "arguments": '{"command": "ls"}'}]}])[0]
        assert isinstance(step, ScriptStep)
        assert step.tool_calls[0]["function"]["arguments"] == '{"command": "ls"}'

    def test_tool_call_id_generated_in_order(self) -> None:
        """没写 id 时自动生成，格式是 call_<第几步>_<第几个>。"""
        steps = parse_replies(
            [
                {"tool_calls": [{"name": "a"}, {"name": "b"}]},
                {"tool_calls": [{"name": "c"}]},
            ]
        )
        assert steps[0].tool_calls[0]["id"] == "call_1_1"
        assert steps[0].tool_calls[1]["id"] == "call_1_2"
        assert steps[1].tool_calls[0]["id"] == "call_2_1"

    def test_explicit_id_is_kept(self) -> None:
        step = parse_script([{"tool_calls": [{"id": "my_id", "name": "bash"}]}])[0]
        assert isinstance(step, ScriptStep)
        assert step.tool_calls[0]["id"] == "my_id"

    def test_missing_arguments_defaults_to_empty_object(self) -> None:
        step = parse_script([{"tool_calls": [{"name": "ping"}]}])[0]
        assert isinstance(step, ScriptStep)
        assert step.tool_calls[0]["function"]["arguments"] == "{}"

    def test_non_ascii_arguments_are_not_escaped(self) -> None:
        """中文参数要原样保留，不要变成 \\uXXXX。"""
        step = parse_script([{"tool_calls": [{"name": "bash", "arguments": {"command": "cat 笔记.md"}}]}])[0]
        assert isinstance(step, ScriptStep)
        assert "笔记.md" in step.tool_calls[0]["function"]["arguments"]


class TestFinishReason:
    def test_tool_calls_implies_tool_calls(self) -> None:
        step = ScriptStep(tool_calls=({"id": "x", "type": "function", "function": {"name": "a", "arguments": "{}"}},))
        assert step.resolved_finish_reason() == "tool_calls"

    def test_text_only_implies_stop(self) -> None:
        assert ScriptStep(text="完成").resolved_finish_reason() == "stop"

    def test_explicit_finish_reason_wins(self) -> None:
        """剧本写了 length（被截断）时，即使有工具调用也用它。"""
        step = ScriptStep(
            tool_calls=({"id": "x", "type": "function", "function": {"name": "a", "arguments": "{}"}},),
            finish_reason="length",
        )
        assert step.resolved_finish_reason() == "length"


class TestRejectsInvalid:
    def test_not_a_list(self) -> None:
        with pytest.raises(ValueError, match="数组"):
            parse_script({"text": "不是数组"})

    def test_item_not_an_object(self) -> None:
        with pytest.raises(ValueError, match="第 2 项"):
            parse_script([{"text": "ok"}, "不是对象"])

    def test_unsupported_type(self) -> None:
        """不认识的 type 要明确报错，而不是悄悄忽略。"""
        with pytest.raises(ValueError, match="尚未支持"):
            parse_script([{"type": "banana"}])

    def test_unknown_fault_name(self) -> None:
        """不认识的故障名要报错，并列出可用的。"""
        with pytest.raises(ValueError, match="不认识"):
            parse_script([{"type": "fault", "fault": "meteor_strike"}])

    def test_tool_call_without_name(self) -> None:
        with pytest.raises(ValueError, match="name"):
            parse_script([{"tool_calls": [{"arguments": {}}]}])


class TestLoadScript:
    def test_reads_json_file(self, tmp_path: Path) -> None:
        path = tmp_path / "script.json"
        path.write_text('[{"text": "你好"}]', encoding="utf-8")
        step = load_script(path)[0]
        assert isinstance(step, ScriptStep)
        assert step.text == "你好"

    def test_invalid_json_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{不是 JSON", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            load_script(path)


class TestFaultStep:
    def test_all_five_faults_parse(self) -> None:
        steps = parse_script([{"type": "fault", "fault": name} for name in FAULTS])
        assert [s.fault for s in steps if isinstance(s, FaultStep)] == list(FAULTS)

    def test_http_error_keeps_status(self) -> None:
        step = parse_script([{"type": "fault", "fault": "http_error", "status": 429}])[0]
        assert isinstance(step, FaultStep)
        assert step.status == 429

    def test_timeout_keeps_seconds(self) -> None:
        step = parse_script([{"type": "fault", "fault": "timeout", "seconds": 1.5}])[0]
        assert isinstance(step, FaultStep)
        assert step.seconds == 1.5

    def test_defaults(self) -> None:
        step = parse_script([{"type": "fault", "fault": "empty_reply"}])[0]
        assert isinstance(step, FaultStep)
        assert step.status == 500
        assert step.body is None

    def test_reply_type_still_works(self) -> None:
        """显式写 type: reply 的正常步骤照旧解析。"""
        step = parse_script([{"type": "reply", "text": "ok"}])[0]
        assert isinstance(step, ScriptStep)
        assert step.text == "ok"

    def test_mixed_script_keeps_order(self) -> None:
        steps = parse_script(
            [
                {"text": "a"},
                {"type": "fault", "fault": "timeout"},
                {"text": "b"},
            ]
        )
        assert [type(s).__name__ for s in steps] == ["ScriptStep", "FaultStep", "ScriptStep"]


class TestParseReplies:
    def test_returns_only_reply_steps(self) -> None:
        steps = parse_replies([{"text": "a"}, {"tool_calls": [{"name": "bash"}]}])
        assert len(steps) == 2
        assert all(isinstance(s, ScriptStep) for s in steps)

    def test_rejects_fault(self) -> None:
        """parse_replies 只接受正常回复，遇到故障要报错而不是悄悄丢掉。"""
        with pytest.raises(ValueError, match="只接受正常回复"):
            parse_replies([{"text": "a"}, {"type": "fault", "fault": "timeout"}])


class TestUsageOverrideParsing:
    def test_parses_usage_override(self) -> None:
        step = parse_replies([{"text": "ok", "usage": {"prompt_tokens": 123}}])[0]
        assert step.usage == {"prompt_tokens": 123}

    def test_rejects_non_object_usage(self) -> None:
        with pytest.raises(ValueError, match="usage"):
            parse_script([{"text": "ok", "usage": 123}])
