"""剧本模块的测试。

剧本是纯函数，不碰网络，所以这些测试很快，也不依赖任何外部状态。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meteor.testing.script import ScriptStep, load_script, parse_script


class TestParseScript:
    def test_empty_script(self) -> None:
        assert parse_script([]) == []

    def test_text_reply(self) -> None:
        steps = parse_script([{"text": "目录里有一个 notes.md。"}])
        assert len(steps) == 1
        assert steps[0].text == "目录里有一个 notes.md。"
        assert steps[0].tool_calls == ()

    def test_tool_call_with_object_arguments(self) -> None:
        """arguments 写成对象时，要转成 API 那样的 JSON 字符串。"""
        steps = parse_script([{"tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]}])
        call = steps[0].tool_calls[0]
        assert call["function"]["name"] == "bash"
        assert json.loads(call["function"]["arguments"]) == {"command": "ls -1"}

    def test_tool_call_with_string_arguments(self) -> None:
        """arguments 已经写成字符串时，原样保留。"""
        steps = parse_script([{"tool_calls": [{"name": "bash", "arguments": '{"command": "ls"}'}]}])
        assert steps[0].tool_calls[0]["function"]["arguments"] == '{"command": "ls"}'

    def test_tool_call_id_generated_in_order(self) -> None:
        """没写 id 时自动生成，格式是 call_<第几步>_<第几个>。"""
        steps = parse_script(
            [
                {"tool_calls": [{"name": "a"}, {"name": "b"}]},
                {"tool_calls": [{"name": "c"}]},
            ]
        )
        assert steps[0].tool_calls[0]["id"] == "call_1_1"
        assert steps[0].tool_calls[1]["id"] == "call_1_2"
        assert steps[1].tool_calls[0]["id"] == "call_2_1"

    def test_explicit_id_is_kept(self) -> None:
        steps = parse_script([{"tool_calls": [{"id": "my_id", "name": "bash"}]}])
        assert steps[0].tool_calls[0]["id"] == "my_id"

    def test_missing_arguments_defaults_to_empty_object(self) -> None:
        steps = parse_script([{"tool_calls": [{"name": "ping"}]}])
        assert steps[0].tool_calls[0]["function"]["arguments"] == "{}"

    def test_non_ascii_arguments_are_not_escaped(self) -> None:
        """中文参数要原样保留，不要变成 \\uXXXX。"""
        steps = parse_script([{"tool_calls": [{"name": "bash", "arguments": {"command": "cat 笔记.md"}}]}])
        assert "笔记.md" in steps[0].tool_calls[0]["function"]["arguments"]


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
        """故障类型本版本还没实现，要明确报错而不是悄悄忽略。"""
        with pytest.raises(ValueError, match="尚未支持"):
            parse_script([{"type": "fault", "fault": "timeout"}])

    def test_tool_call_without_name(self) -> None:
        with pytest.raises(ValueError, match="name"):
            parse_script([{"tool_calls": [{"arguments": {}}]}])


class TestLoadScript:
    def test_reads_json_file(self, tmp_path: Path) -> None:
        path = tmp_path / "script.json"
        path.write_text('[{"text": "你好"}]', encoding="utf-8")
        steps = load_script(path)
        assert steps[0].text == "你好"

    def test_invalid_json_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{不是 JSON", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            load_script(path)
