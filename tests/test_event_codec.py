"""事件编解码对称化（meteor.types 的 to_dict ↔ event_from_dict）的测试。

M2-1 的地基：只有 ``to_dict()`` 的系统等于只能写不能读，落盘只是单向倾倒。
这里守三条：
1. **往返无损**：9 种持久化事件写出去再读回来，逐字段相等；
2. **类型保真**：metadata 里的 ``Path`` / ``tuple`` 读回仍是原类型；
3. **严格拒绝**：未知类型、流式增量事件、缺字段、多余字段一律报可读错误。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from meteor.types import (
    EVENT_REGISTRY,
    LOG_FORMAT_VERSION,
    METADATA_TYPE_KEY,
    AgentCancelledEvent,
    AgentEvent,
    AssistantMessageEvent,
    BaseEvent,
    ErrorEvent,
    HarnessMessageEvent,
    LogEvent,
    Message,
    ReasoningBlock,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolCallBlock,
    ToolCallStartedEvent,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
    UserMessageEvent,
    decode_metadata,
    encode_metadata,
    event_from_dict,
)


def all_log_event_classes() -> list[type[BaseEvent]]:
    """取出 ``LogEvent`` 联合类型的全部成员。"""
    return list(LogEvent.__args__)  # type: ignore[attr-defined]


def sample_events() -> list[BaseEvent]:
    """每种持久化事件各造一个字段非平凡的样例。"""
    call = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "a.py"}')
    assistant_msg = Message.assistant(
        "我先读文件。",
        reasoning="用户想看 a.py 的内容。",
        reasoning_opaque="sig_abc123",
        tool_calls=(call,),
    )
    usage = Usage(
        prompt_tokens=312,
        completion_tokens=48,
        total_tokens=360,
        cached_tokens=240,
        cache_creation_tokens=72,
    )
    return [
        TurnStartedEvent(agent_id="root", parent_id=None, seq=1, ts="2026-12-21T10:00:00+00:00", turn_id="turn-1"),
        UserMessageEvent(
            agent_id="root", parent_id=None, seq=2, ts="2026-12-21T10:00:01+00:00",
            message=Message.user("看看目录里有什么，再读一下 notes.md。"),
        ),
        AssistantMessageEvent(
            agent_id="child-1", parent_id="root", seq=3, ts="2026-12-21T10:00:02+00:00",
            message=assistant_msg, finish_reason="tool_calls", usage=usage,
        ),
        ToolCallStartedEvent(
            agent_id="child-1", parent_id="root", seq=4, ts="2026-12-21T10:00:03+00:00",
            tool_call_id="c1", name="read_file", arguments_raw='{"path": "a.py"}',
        ),
        ToolResultEvent(
            agent_id="child-1", parent_id="root", seq=5, ts="2026-12-21T10:00:04+00:00",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id="c1",
                content="a.py | 行 1-3 / 共 3 行",
                is_error=False,
                metadata={
                    "path": Path("/tmp/workspace/a.py"),
                    "lines": (1, 3),
                    "nested": {"inner_path": Path("/tmp/workspace/inner.py"), "pairs": [(1, 2), (3, 4)]},
                    "truncated": False,
                    "original_chars": 42,
                },
            ),
            duration_ms=12,
        ),
        HarnessMessageEvent(
            agent_id="root", parent_id=None, seq=6, ts="2026-12-21T10:00:05+00:00",
            message=Message.harness("[harness] turn 1 | context 312 tokens"),
        ),
        TurnFinishedEvent(
            agent_id="root", parent_id=None, seq=7, ts="2026-12-21T10:00:06+00:00",
            turn_id="turn-1", finish_reason="stop", usage=usage,
        ),
        AgentCancelledEvent(
            agent_id="root", parent_id=None, seq=8, ts="2026-12-21T10:00:07+00:00",
            reason="用户按下 Ctrl-C",
        ),
        ErrorEvent(
            agent_id="root", parent_id=None, seq=9, ts="2026-12-21T10:00:08+00:00",
            code="ModelHTTPError", message="模型请求失败（HTTP 429）：rate limited",
        ),
    ]


class TestRegistryCompleteness:
    def test_registry_covers_every_log_event_and_nothing_else(self) -> None:
        """新增事件忘记注册是典型漏法；这条测试在漏掉时立刻失败。"""
        for cls in all_log_event_classes():
            assert cls.event_type in EVENT_REGISTRY, f"{cls.__name__} 未注册到 EVENT_REGISTRY"
            assert EVENT_REGISTRY[cls.event_type] is cls

        assert len(EVENT_REGISTRY) == len(all_log_event_classes())

    def test_streaming_delta_events_are_deliberately_not_registered(self) -> None:
        """流式增量描述传输过程而非发生过什么，写进日志会让恢复重建出碎片消息。"""
        for cls in (TextDeltaEvent, ReasoningDeltaEvent):
            assert cls.event_type not in EVENT_REGISTRY

    def test_every_registered_class_is_in_log_event_union(self) -> None:
        members = set(all_log_event_classes())
        for cls in EVENT_REGISTRY.values():
            assert cls in members, f"{cls.__name__} 注册了但不在 LogEvent 联合类型里"

    def test_format_version_is_positive_int(self) -> None:
        assert isinstance(LOG_FORMAT_VERSION, int)
        assert LOG_FORMAT_VERSION >= 1


class TestRoundTripLossless:
    @pytest.mark.parametrize("event", sample_events(), ids=lambda e: type(e).__name__)
    def test_roundtrip_equals_original(self, event: BaseEvent) -> None:
        assert event_from_dict(event.to_dict()) == event

    def test_roundtrip_survives_json_encoding(self) -> None:
        """经 json.dumps / loads 一趟之后仍然无损（落盘路径必然经过 JSON）。"""
        for event in sample_events():
            encoded = json.dumps(event.to_dict(), ensure_ascii=False)
            assert event_from_dict(json.loads(encoded)) == event

    def test_all_nine_event_types_covered(self) -> None:
        covered = {type(e).event_type for e in sample_events()}
        assert covered == set(EVENT_REGISTRY)

    def test_reasoning_block_opaque_survives(self) -> None:
        assistant = next(e for e in sample_events() if isinstance(e, AssistantMessageEvent))
        restored = event_from_dict(assistant.to_dict())
        assert isinstance(restored, AssistantMessageEvent)
        block = restored.message.content[0]
        assert isinstance(block, ReasoningBlock)
        assert block.opaque == "sig_abc123"

    def test_usage_cache_split_survives(self) -> None:
        finished = next(e for e in sample_events() if isinstance(e, TurnFinishedEvent))
        restored = event_from_dict(finished.to_dict())
        assert isinstance(restored, TurnFinishedEvent)
        assert restored.usage == finished.usage
        assert restored.usage.cached_tokens == 240
        assert restored.usage.cache_creation_tokens == 72
        assert restored.usage.cache_hit_rate == pytest.approx(240 / 312)

    def test_missing_optional_fields_use_defaults(self) -> None:
        """缺 usage / duration_ms / ts 时走默认值，不报错。"""
        restored = event_from_dict(
            {
                "type": "turn_finished",
                "agent_id": "root",
                "parent_id": None,
                "seq": 1,
                "turn_id": "t1",
                "finish_reason": "stop",
            }
        )
        assert isinstance(restored, TurnFinishedEvent)
        assert restored.usage == Usage()
        assert restored.ts


class TestMetadataTypeFidelity:
    def test_path_and_tuple_survive_roundtrip(self) -> None:
        original = {
            "path": Path("/tmp/workspace/a.py"),
            "lines": (1, 3),
            "plain": "字符串",
            "count": 3,
            "flag": True,
            "nothing": None,
            "list_of_paths": [Path("/a"), Path("/b")],
            "tuple_of_tuples": ((1, 2), (3, 4)),
        }
        decoded = decode_metadata(encode_metadata(original))

        assert decoded == original
        assert isinstance(decoded["path"], Path)
        assert isinstance(decoded["lines"], tuple)
        assert isinstance(decoded["list_of_paths"][0], Path)
        assert isinstance(decoded["tuple_of_tuples"], tuple)
        assert isinstance(decoded["tuple_of_tuples"][0], tuple)

    def test_nested_metadata_survives_through_event(self) -> None:
        result_event = next(e for e in sample_events() if isinstance(e, ToolResultEvent))
        restored = event_from_dict(result_event.to_dict())
        assert isinstance(restored, ToolResultEvent)
        metadata = restored.result.metadata
        assert metadata is not None
        assert isinstance(metadata["path"], Path)
        assert isinstance(metadata["lines"], tuple)
        assert isinstance(metadata["nested"]["inner_path"], Path)
        # pairs 原本是 list：列表保持 list，其中元素是 tuple 仍还原为 tuple
        assert isinstance(metadata["nested"]["pairs"], list)
        assert metadata["nested"]["pairs"][0] == (1, 2)
        assert isinstance(metadata["nested"]["pairs"][0], tuple)

    def test_encoded_form_is_json_serializable_and_tagged(self) -> None:
        encoded = encode_metadata({"path": Path("/a"), "lines": (1, 2)})
        assert json.loads(json.dumps(encoded, ensure_ascii=False)) == encoded
        assert encoded["path"] == {METADATA_TYPE_KEY: "path", "value": "/a"}
        assert encoded["lines"] == {METADATA_TYPE_KEY: "tuple", "value": [1, 2]}

    def test_plain_values_are_not_tagged(self) -> None:
        """普通值不打标签，否则日志膨胀且难读。"""
        encoded = encode_metadata({"a": "x", "b": 1, "c": 1.5, "d": True, "e": None})
        assert encoded == {"a": "x", "b": 1, "c": 1.5, "d": True, "e": None}
        assert METADATA_TYPE_KEY not in json.dumps(encoded)

    def test_unknown_type_tag_raises_instead_of_guessing(self) -> None:
        """猜错类型会让恢复后的会话带着变形元数据继续跑，所以宁可报错。"""
        with pytest.raises(ValueError, match="不认识的类型标签"):
            decode_metadata({"x": {METADATA_TYPE_KEY: "set", "value": []}})

    def test_malformed_tuple_tag_raises(self) -> None:
        with pytest.raises(ValueError, match="tuple 标签"):
            decode_metadata({"x": {METADATA_TYPE_KEY: "tuple", "value": "not-a-list"}})


    def test_malformed_path_tag_raises(self) -> None:
        with pytest.raises(ValueError, match="path 标签"):
            decode_metadata({"p": {METADATA_TYPE_KEY: "path"}})
        with pytest.raises(ValueError, match="path 标签"):
            decode_metadata({"p": {METADATA_TYPE_KEY: "path", "value": 123}})
        with pytest.raises(ValueError, match="未定义字段"):
            decode_metadata({"p": {METADATA_TYPE_KEY: "path", "value": "/a", "extra": 1}})

    def test_tuple_tag_missing_value_or_extra_field_raises(self) -> None:
        with pytest.raises(ValueError, match="缺少必填字段"):
            decode_metadata({"t": {METADATA_TYPE_KEY: "tuple"}})
        with pytest.raises(ValueError, match="未定义字段"):
            decode_metadata({"t": {METADATA_TYPE_KEY: "tuple", "value": [1], "extra": 1}})


class TestStrictRejection:
    def test_streaming_delta_event_is_rejected(self) -> None:
        for raw_type in ("text_delta", "reasoning_delta"):
            with pytest.raises(ValueError) as exc_info:
                event_from_dict({"type": raw_type, "agent_id": "root", "seq": 1, "text": "x"})
            assert raw_type in str(exc_info.value)
            assert "未注册" in str(exc_info.value)

    def test_unknown_type_names_the_offender_and_lists_known(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            event_from_dict({"type": "meteor_strike", "agent_id": "root", "seq": 1})
        message = str(exc_info.value)
        assert "meteor_strike" in message
        assert "user_message" in message

    def test_missing_type_field(self) -> None:
        with pytest.raises(ValueError, match="缺少字符串字段 'type'"):
            event_from_dict({"agent_id": "root", "seq": 1})

    def test_non_dict_row(self) -> None:
        with pytest.raises(ValueError, match="必须是 JSON 对象"):
            event_from_dict(["not", "a", "dict"])

    @pytest.mark.parametrize(
        ("event_type", "missing_field"),
        [
            ("user_message", "message"),
            ("assistant_message", "finish_reason"),
            ("turn_started", "turn_id"),
            ("turn_finished", "turn_id"),
            ("tool_call_started", "tool_call_id"),
            ("tool_result", "result"),
            ("agent_cancelled", "reason"),
            ("error", "code"),
        ],
    )
    def test_missing_required_field_names_the_field(
        self, event_type: str, missing_field: str
    ) -> None:
        base: dict[str, Any] = {"type": event_type, "agent_id": "root", "seq": 1}
        base.update(
            {
                "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                "finish_reason": "stop",
                "turn_id": "t1",
                "tool_call_id": "c1",
                "name": "read_file",
                "arguments_raw": "{}",
                "result": {"tool_call_id": "c1", "content": "x", "is_error": False},
                "reason": "x",
                "code": "E",
            }
        )
        del base[missing_field]
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(base)
        assert missing_field in str(exc_info.value)
        assert event_type in str(exc_info.value)

    def test_wrong_field_type_is_reported(self) -> None:
        with pytest.raises(ValueError, match="必须是字符串"):
            event_from_dict(
                {"type": "agent_cancelled", "agent_id": "root", "seq": 1, "reason": 42}
            )

    def test_unexpected_extra_field_is_rejected(self) -> None:
        """日志格式是严格契约：悄悄丢弃多余字段等于伪造历史。"""
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(
                {
                    "type": "agent_cancelled",
                    "agent_id": "root",
                    "seq": 1,
                    "reason": "x",
                    "surprise": "不该出现的字段",
                }
            )
        assert "surprise" in str(exc_info.value)
        assert str(LOG_FORMAT_VERSION) in str(exc_info.value)

    def test_unknown_content_block_type_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="内容块类型"):
            event_from_dict(
                {
                    "type": "user_message",
                    "agent_id": "root",
                    "seq": 1,
                    "message": {"role": "user", "content": [{"type": "mystery"}]},
                }
            )

    def test_unknown_message_role_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="消息角色"):
            event_from_dict(
                {
                    "type": "user_message",
                    "agent_id": "root",
                    "seq": 1,
                    "message": {"role": "wizard", "content": []},
                }
            )

    def test_usage_wrong_type_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="usage.prompt_tokens"):
            event_from_dict(
                {
                    "type": "turn_finished",
                    "agent_id": "root",
                    "seq": 1,
                    "turn_id": "t1",
                    "finish_reason": "stop",
                    "usage": {"prompt_tokens": "很多"},
                }
            )


class TestNoRegressionForJsonMode:
    def test_to_dict_output_shape_is_unchanged_for_plain_metadata(self) -> None:
        """--json 模式零回归：普通 metadata 的输出仍是朴素 JSON。"""
        event = ToolResultEvent(
            agent_id="root",
            name="bash",
            result=ToolResultBlock(
                tool_call_id="c1",
                content="hi",
                metadata={"exit_code": 0, "timed_out": False, "shell": "bash"},
            ),
        )
        payload = event.to_dict()
        assert payload["result"]["metadata"] == {
            "exit_code": 0,
            "timed_out": False,
            "shell": "bash",
        }
        assert METADATA_TYPE_KEY not in json.dumps(payload)

    def test_agent_event_union_still_covers_delta_events(self) -> None:
        members = set(AgentEvent.__args__)  # type: ignore[attr-defined]
        assert TextDeltaEvent in members
        assert ReasoningDeltaEvent in members


class TestReadFileMetadataIsPath:
    """M1 遗留问题：read_file 曾把 metadata["path"] 写成 str，
    导致 M2-1 的类型保真对真实数据无效、M4 活锁检测拿不到可比较的路径。"""

    async def test_read_file_metadata_path_is_pathlib_path(self, tmp_path: Path) -> None:
        from meteor.cancel import CancelToken
        from meteor.tools import ToolContext, make_read_file_tool

        target = tmp_path / "a.py"
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")

        tool = make_read_file_tool()
        result = await tool.execute(
            {"path": "a.py"},
            ToolContext(agent_id="root", workspace=tmp_path, cancel=CancelToken()),
        )
        assert result.metadata is not None
        assert isinstance(result.metadata["path"], Path)
        assert result.metadata["path"] == target.resolve()

    async def test_read_file_metadata_survives_event_roundtrip_as_path(
        self, tmp_path: Path
    ) -> None:
        from meteor.cancel import CancelToken
        from meteor.tools import ToolContext, ToolRegistry, execute_tool_call, make_read_file_tool

        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        registry = ToolRegistry((make_read_file_tool(),))
        ctx = ToolContext(agent_id="root", workspace=tmp_path, cancel=CancelToken())
        block = await execute_tool_call(
            ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "a.py"}'),
            registry,
            ctx,
        )
        event = ToolResultEvent(agent_id="root", name="read_file", result=block)

        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, ToolResultEvent)
        assert restored.result.metadata is not None
        assert isinstance(restored.result.metadata["path"], Path)
        assert restored == event


class TestContentBlockStrictContract:
    """事件层严格，内容块与工具结果层也必须同样严格。

    静默把缺失字段补成空串是恢复路径的隐患：损坏的块会被读成空文本或空
    ``tool_call_id``，模型照常接收，而日志校验完全发现不了。
    """

    def _user_msg(self, block: Any) -> dict[str, Any]:
        return {
            "type": "user_message",
            "agent_id": "root",
            "seq": 1,
            "message": {"role": "user", "content": [block]},
        }

    def _assistant_msg(self, block: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "assistant_message",
            "agent_id": "root",
            "seq": 1,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": [block]},
        }

    @pytest.mark.parametrize(
        ("block", "missing"),
        [
            ({"type": "text"}, "text"),
            ({"type": "reasoning"}, "text"),
            ({"type": "tool_call"}, "id"),
            ({"type": "tool_call", "id": "c1"}, "name"),
            ({"type": "tool_call", "id": "c1", "name": "bash"}, "arguments_raw"),
        ],
    )
    def test_missing_block_field_is_rejected(self, block: dict[str, Any], missing: str) -> None:
        row = self._user_msg(block) if block["type"] != "tool_call" else self._assistant_msg(block)
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(row)
        assert missing in str(exc_info.value)

    def test_extra_block_field_is_rejected(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(self._user_msg({"type": "text", "text": "hi", "surprise": 1}))
        assert "surprise" in str(exc_info.value)

    def test_non_string_block_field_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="必须是字符串"):
            event_from_dict(self._user_msg({"type": "text", "text": 42}))

    def test_non_dict_block_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="内容块必须是对象"):
            event_from_dict(self._user_msg(["not", "a", "block"]))


class TestToolResultStrictContract:
    def _row(self, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "tool_result",
            "agent_id": "root",
            "seq": 1,
            "name": "read_file",
            "result": result,
        }

    @pytest.mark.parametrize("missing", ["tool_call_id", "content"])
    def test_missing_result_field_is_rejected(self, missing: str) -> None:
        result = {"tool_call_id": "c1", "content": "x"}
        del result[missing]
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(self._row(result))
        assert missing in str(exc_info.value)

    def test_non_bool_is_error_is_rejected(self) -> None:
        """``bool('yes')`` 会静默变成 True——错误标志必须严格是布尔值。"""
        with pytest.raises(ValueError, match="is_error"):
            event_from_dict(
                self._row({"tool_call_id": "c1", "content": "x", "is_error": "yes"})
            )

    def test_non_dict_metadata_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="metadata"):
            event_from_dict(
                self._row({"tool_call_id": "c1", "content": "x", "metadata": "字符串"})
            )

    def test_null_metadata_is_accepted(self) -> None:
        restored = event_from_dict(
            self._row({"tool_call_id": "c1", "content": "x", "metadata": None})
        )
        assert isinstance(restored, ToolResultEvent)
        assert restored.result.metadata is None

    def test_embedded_tool_result_block_is_equally_strict(self) -> None:
        """消息内容块里的 tool_result 走同一条严格路径。"""
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(
                {
                    "type": "user_message",
                    "agent_id": "root",
                    "seq": 1,
                    "message": {
                        "role": "tool",
                        "content": [{"type": "tool_result", "content": "x"}],
                    },
                }
            )
        assert "tool_call_id" in str(exc_info.value)
