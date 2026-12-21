"""剧本导出与往返自检的测试。

导出的价值：M0 产出的场景能被 M1 的循环直接复用。
自检的价值：证明「抓包 → 剧本 → 请求」的往返没有信息损失。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from meteor.testing.capture import Capture
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import (
    ScriptStep,
    export_script,
    parse_replies,
    parse_script,
    roundtrip_check,
)


def make_capture(reply_message: dict[str, Any], index: int = 1) -> Capture:
    """构造一条抓包，回复是给定的 assistant message。"""
    return Capture(
        index=index,
        ts="2026-12-20T00:00:00+00:00",
        path="/v1/chat/completions",
        request={"model": "m", "messages": []},
        reply={"choices": [{"index": 0, "message": reply_message, "finish_reason": "stop"}]},
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        stream=False,
        latency_ms=1,
    )


class TestExportText:
    def test_text_reply(self) -> None:
        step = export_script([make_capture({"role": "assistant", "content": "你好"})])[0]
        assert step["text"] == "你好"
        assert "tool_calls" not in step

    def test_empty_content_omits_text(self) -> None:
        """content 为空时不写 text 字段，而不是写空串。"""
        step = export_script([make_capture({"role": "assistant", "content": ""})])[0]
        assert "text" not in step

    def test_preserves_order(self) -> None:
        captures = [
            make_capture({"role": "assistant", "content": "一"}, index=1),
            make_capture({"role": "assistant", "content": "二"}, index=2),
        ]
        assert [s["text"] for s in export_script(captures)] == ["一", "二"]


class TestExportToolCalls:
    def test_tool_call_exported(self) -> None:
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}],
        }
        step = export_script([make_capture(message)])[0]
        assert len(step["tool_calls"]) == 1
        assert step["tool_calls"][0]["name"] == "bash"
        assert step["tool_calls"][0]["id"] == "c1"

    def test_arguments_kept_as_string(self) -> None:
        """导出时 arguments 保持字符串形式——与 API 一致，且往返无损。"""
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}],
        }
        step = export_script([make_capture(message)])[0]
        assert step["tool_calls"][0]["arguments"] == '{"command": "ls"}'

    def test_explicit_finish_reason_kept(self) -> None:
        """length（被截断）必须导出，否则往返会丢掉这个信息。"""
        capture = make_capture({"role": "assistant", "content": "x"})
        capture.reply["choices"][0]["finish_reason"] = "length"
        assert export_script([capture])[0]["finish_reason"] == "length"

    def test_default_finish_reason_not_exported(self) -> None:
        """stop / tool_calls 是推导出来的，不必写进剧本。"""
        capture = make_capture({"role": "assistant", "content": "x"})
        assert "finish_reason" not in export_script([capture])[0]


class TestExportFaults:
    def test_fault_exported(self) -> None:
        capture = make_capture({"role": "assistant", "content": ""})
        capture.reply = {"fault": "timeout"}
        step = export_script([capture])[0]
        assert step["type"] == "fault"
        assert step["fault"] == "timeout"

    def test_unknown_fault_raises(self) -> None:
        """抓包里出现不认识的故障名要报错，不能悄悄导出成正常回复。"""
        capture = make_capture({"role": "assistant", "content": ""})
        capture.reply = {"fault": "meteor_strike"}
        try:
            export_script([capture])
        except ValueError as exc:
            assert "meteor_strike" in str(exc)
            return
        raise AssertionError("应当报错")


class TestExportRoundtrip:
    def test_exported_script_parses_back(self) -> None:
        message = {
            "role": "assistant",
            "content": "我先看看",
            "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}],
        }
        exported = export_script([make_capture(message)])
        step = parse_script(exported)[0]
        assert isinstance(step, ScriptStep)
        assert step.text == "我先看看"
        assert step.tool_calls[0]["function"]["name"] == "bash"

    def test_json_serializable(self) -> None:
        """导出的剧本必须能写成 JSON 文件。"""
        exported = export_script([make_capture({"role": "assistant", "content": "你好"})])
        assert json.loads(json.dumps(exported, ensure_ascii=False)) == exported


class TestRoundtripCheck:
    def test_identical_script_passes(self) -> None:
        script = parse_replies([{"text": "a"}, {"text": "b"}])
        with FakeModel(script) as fake:
            for _ in range(2):
                with httpx.Client(trust_env=False, timeout=5) as client:
                    client.post(
                        f"{fake.base_url}/chat/completions",
                        json={"model": "m", "messages": []},
                    )
            problems = roundtrip_check(fake.captures)
        assert problems == []

    def test_export_parse_roundtrip_is_lossless(self) -> None:
        """抓包导出再解析，文本必须原样回来。"""
        script = parse_replies([{"text": "原文"}])
        with FakeModel(script) as fake:
            with httpx.Client(trust_env=False, timeout=5) as client:
                client.post(
                    f"{fake.base_url}/chat/completions",
                    json={"model": "m", "messages": []},
                )
            captures = fake.captures
        step = parse_script(export_script(captures))[0]
        assert isinstance(step, ScriptStep)
        assert step.text == "原文"

    def test_given_matching_script_passes(self) -> None:
        """拿抓包对应的剧本比对，应当通过。"""
        script = parse_replies([{"text": "a"}, {"text": "b"}])
        with FakeModel(script) as fake:
            for _ in range(2):
                with httpx.Client(trust_env=False, timeout=5) as client:
                    client.post(
                        f"{fake.base_url}/chat/completions",
                        json={"model": "m", "messages": []},
                    )
            assert roundtrip_check(fake.captures, script) == []

    def test_given_script_with_wrong_text_detected(self) -> None:
        """剧本和抓包对不上时要报出来——这是自检的核心用途。"""
        script = parse_replies([{"text": "原文"}])
        with FakeModel(script) as fake:
            with httpx.Client(trust_env=False, timeout=5) as client:
                client.post(
                    f"{fake.base_url}/chat/completions",
                    json={"model": "m", "messages": []},
                )
            captures = fake.captures
        problems = roundtrip_check(captures, parse_replies([{"text": "改过了"}]))
        assert len(problems) == 1
        assert "原文" in problems[0] and "改过了" in problems[0]

    def test_given_script_with_wrong_length_detected(self) -> None:
        """剧本比抓包少一步时要报出来。"""
        script = parse_replies([{"text": "a"}, {"text": "b"}])
        with FakeModel(script) as fake:
            for _ in range(2):
                with httpx.Client(trust_env=False, timeout=5) as client:
                    client.post(
                        f"{fake.base_url}/chat/completions",
                        json={"model": "m", "messages": []},
                    )
            captures = fake.captures
        problems = roundtrip_check(captures, parse_replies([{"text": "a"}]))
        assert any("步" in p for p in problems)

    def test_given_script_with_wrong_tool_detected(self) -> None:
        """工具名或参数对不上时要报出来。"""
        script = parse_replies([{"tool_calls": [{"name": "bash", "arguments": {"command": "ls"}}]}])
        with FakeModel(script) as fake:
            with httpx.Client(trust_env=False, timeout=5) as client:
                client.post(
                    f"{fake.base_url}/chat/completions",
                    json={"model": "m", "messages": []},
                )
            captures = fake.captures
        wrong = parse_replies([{"tool_calls": [{"name": "python", "arguments": {"command": "ls"}}]}])
        problems = roundtrip_check(captures, wrong)
        assert any("bash" in p and "python" in p for p in problems)


class TestExportFile:
    def test_writes_json_file(self, tmp_path: Path) -> None:
        from meteor.testing.script import write_script

        path = tmp_path / "script.json"
        write_script([{"text": "你好"}], path)
        assert json.loads(path.read_text(encoding="utf-8"))[0]["text"] == "你好"

    def test_written_script_loads(self, tmp_path: Path) -> None:
        from meteor.testing.script import load_script, write_script

        path = tmp_path / "script.json"
        write_script([{"text": "你好"}, {"tool_calls": [{"name": "bash", "arguments": {"command": "ls"}}]}], path)
        steps = load_script(path)
        assert len(steps) == 2


class TestLosslessFaultAndStrictRoundtrip:
    def test_http_error_params_preserved_in_export_and_roundtrip(self) -> None:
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
            with httpx.Client(trust_env=False, timeout=5) as client:
                resp = client.post(f"{fake.base_url}/chat/completions", json={"model": "m", "messages": []})
            assert resp.status_code == 429
            captures = list(fake.captures)
        exported = export_script(captures)
        assert exported[0]["status"] == 429
        assert exported[0]["body"] == {"error": {"message": "rate limited"}}
        assert roundtrip_check(captures) == []
        assert roundtrip_check(captures, script) == []
        wrong_status = parse_script([{"type": "fault", "fault": "http_error", "status": 500}])
        assert any("状态码" in p for p in roundtrip_check(captures, wrong_status))

    def test_roundtrip_detects_finish_reason_mismatch(self) -> None:
        capture = make_capture({"role": "assistant", "content": "截断了"})
        capture.reply["choices"][0]["finish_reason"] = "length"
        wrong = parse_replies([{"text": "截断了"}])  # resolved_finish_reason = "stop"
        problems = roundtrip_check([capture], wrong)
        assert any("finish_reason" in p for p in problems)

    def test_roundtrip_detects_tool_call_id_mismatch(self) -> None:
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_a", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
            ],
        }
        capture = make_capture(message)
        capture.reply["choices"][0]["finish_reason"] = "tool_calls"
        wrong = parse_replies([{"tool_calls": [{"id": "call_b", "name": "bash", "arguments": "{}"}]}])
        problems = roundtrip_check([capture], wrong)
        assert any("id" in p for p in problems)
