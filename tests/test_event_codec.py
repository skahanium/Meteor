"""事件编解码对称化（meteor.types 的 to_dict ↔ event_from_dict）的测试。

M2-1 的地基：只有 ``to_dict()`` 的系统等于只能写不能读，落盘只是单向倾倒。
这里守三条：
1. **往返无损**：每种持久化事件写出去再读回来，逐字段相等；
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
    BudgetExhaustedEvent,
    ErrorEvent,
    ModelAttemptEvent,
    ModelDegradedEvent,
    SandboxDegradedEvent,
    HookEvent,
    McpServerEvent,
    McpToolCallEvent,
    AgentSpawnedEvent,
    AgentFinishedEvent,
    WorktreeEvent,
    ToolRegisteredEvent,
    ToolRemovedEvent,
    SkillLoadedEvent,
    SnapshotEvent,
    UndoEvent,
    HarnessMessageEvent,
    LogEvent,
    Message,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    PermissionDecisionEvent,
    SideEffectEvent,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    SweepRequestedEvent,
    ContextMarkedEvent,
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


def _serialize_for_test(value: Any) -> Any:
    """把内容块递归摊平成可 JSON 化的结构（测试专用，只为让断言不空转）。"""
    from dataclasses import fields as _fields
    from dataclasses import is_dataclass as _is_dataclass

    if _is_dataclass(value) and not isinstance(value, type):
        return {item.name: _serialize_for_test(getattr(value, item.name)) for item in _fields(value)}
    if isinstance(value, (list, tuple)):
        return [_serialize_for_test(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_for_test(v) for k, v in value.items()}
    return value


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
        ApprovalRequestedEvent(
            agent_id="child-1", parent_id="root", seq=9, ts="2026-12-21T10:00:08+00:00",
            tool_call_id="c2", tool_name="read_file", action="read",
            targets=("/etc/hosts", "/etc/hosts.bak"),
            reason="路径 /etc/hosts 在工作区之外，需要一次性批准",
        ),
        ApprovalResolvedEvent(
            agent_id="child-1", parent_id="root", seq=11, ts="2026-12-21T10:00:10+00:00",
            tool_call_id="c2", tool_name="read_file", approved=True,
            targets=("/etc/hosts",), approver="tui",
        ),
        PermissionDecisionEvent(
            agent_id="child-1", parent_id="root", seq=10, ts="2026-12-21T10:00:09+00:00",
            tool_call_id="c2", tool_name="read_file", action="read", verdict="ask",
            reason="路径 /etc/hosts 在工作区之外，需要一次性批准",
            targets=("/etc/hosts", "/etc/hosts.bak"),
            approver="terminal",
            decide_ms=3, approve_ms=12_480,
        ),
        SideEffectEvent(
            agent_id="child-1", parent_id="root", seq=11, ts="2026-12-21T10:00:10+00:00",
            tool_call_id="c3", tool_name="write_file", kind="file_write",
            target="/tmp/workspace/a.py", reversible=False,
        ),
        ContextMarkedEvent(
            agent_id="root", parent_id=None, seq=12, ts="2026-12-21T10:00:11+00:00",
            target_seq=5, kind="superseded",
            reason="路径 /tmp/workspace/a.py 被 read_file 重新读取，旧读已无价值",
            paths=(Path("/tmp/workspace/a.py"),),
            source="rule",
        ),
        CompactionSummaryEvent(
            agent_id="root", parent_id=None, seq=13, ts="2026-12-21T10:00:12+00:00",
            swept_seqs=(3, 4, 5), kept_seqs=(1, 2, 6),
            paths=(Path("/tmp/workspace/a.py"), Path("/tmp/workspace/b.py")),
            reason="累计租金达到买断价",
            saved_tokens_estimate=1200,
        ),
        CompactionPausedEvent(
            agent_id="root", parent_id=None, seq=14, ts="2026-12-21T10:00:13+00:00",
            summary_seq=13,
            paths=(Path("/tmp/workspace/a.py"),),
            reason="路径 /tmp/workspace/a.py 在清扫（seq=13）后 1 个用户轮次内被 read_file 重读",
            until_turn=2,
        ),
        SweepRequestedEvent(
            agent_id="root", parent_id=None, seq=15, ts="2026-12-21T10:00:14+00:00",
            requested_seqs=(3, 5),
            reason="这两条输出已经用不上了",
        ),
        ModelAttemptEvent(
            agent_id="root", parent_id=None, seq=16, ts="2026-12-21T10:00:15+00:00",
            attempt=2, max_attempts=3, delay_ms=500,
            error_kind="ModelHTTPError", status_code=429,
        ),
        ModelDegradedEvent(
            agent_id="root", parent_id=None, seq=17, ts="2026-12-21T10:00:16+00:00",
            from_model="deepseek-chat", to_model="deepseek-reasoner",
            reason="主模型重试耗尽", attempts=3,
        ),
        BudgetExhaustedEvent(
            agent_id="root", parent_id=None, seq=18, ts="2026-12-21T10:00:17+00:00",
            limit="max_cost", used=125, limit_value=100,
        ),
        SandboxDegradedEvent(
            agent_id="root", parent_id=None, seq=19, ts="2026-12-21T10:00:18+00:00",
            platform="linux", reason="非 macOS 平台（linux）：第 2 级沙箱只在 macOS Seatbelt 上实现",
            level=1,
        ),
        SnapshotEvent(
            agent_id="root", parent_id=None, seq=20, ts="2026-12-21T10:00:19+00:00",
            tool_call_id="c1", path=Path("/tmp/workspace/a.py"),
            ref="snap-a1b2", existed=True, bytes_before=128,
        ),
        UndoEvent(
            agent_id="root", parent_id=None, seq=21, ts="2026-12-21T10:00:20+00:00",
            restored=(11, 12), skipped=(13,),
            paths=(Path("/tmp/workspace/a.py"),), reason="用户撤销",
        ),
        HookEvent(
            agent_id="root", parent_id=None, seq=22, ts="2026-12-21T10:00:21+00:00",
            point="permission", hook="no-write", kind="gate", outcome="deny",
            reason="这个文件不许改", error="", duration_ms=3, tool_call_id="c1",
        ),
        SkillLoadedEvent(
            agent_id="root", parent_id=None, seq=23, ts="2026-12-21T10:00:22+00:00",
            name="writing-tests", bytes=2048, has_verification=True,
        ),
        McpServerEvent(
            agent_id="root", parent_id=None, seq=24, ts="2026-12-21T10:00:23+00:00",
            server="files", ok=True, tools=2, duration_ms=42,
        ),
        McpToolCallEvent(
            agent_id="root", parent_id=None, seq=25, ts="2026-12-21T10:00:24+00:00",
            server="files", tool="read_file", ok=False, error_kind="tool",
            error="disk full", duration_ms=7,
        ),
        AgentSpawnedEvent(
            agent_id="root", parent_id=None, seq=26, ts="2026-12-21T10:00:25+00:00",
            child_id="child-a", child_name="child-a", depth=1, max_depth=2,
            model="deepseek-chat",
        ),
        AgentFinishedEvent(
            agent_id="child-a", parent_id="root", seq=27, ts="2026-12-21T10:00:26+00:00",
            reason="completed",
        ),
        WorktreeEvent(
            agent_id="root", parent_id=None, seq=28, ts="2026-12-21T10:00:27+00:00",
            action="created", child_id="child-a", path="/tmp/ws/.meteor/worktrees/child-a",
            branch="meteor/child-a", reason="工程档",
        ),
        ToolRegisteredEvent(
            agent_id="root", parent_id=None, seq=29, ts="2026-12-21T10:00:28+00:00",
            tool_name="count_lines",
            description="统计一个文件的行数",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string", "minLength": 1}},
                "required": ["path"],
                "additionalProperties": False,
            },
            command="wc -l {{path}}",
            tool_count=10,
        ),
        ToolRemovedEvent(
            agent_id="root", parent_id=None, seq=30, ts="2026-12-21T10:00:29+00:00",
            tool_name="count_lines", reason="idle", idle_turns=6, tool_count=9,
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

    def test_all_registered_event_types_are_covered(self) -> None:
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


class TestAuditEventsM3:
    """M3-1：判定与副作用的记账事件。

    两条纪律最重要：
    * **审计事件不进模型上下文**——它们是给人查的，不是给模型看的；
    * **顶层字段没有 metadata 那样的类型标签**——``targets`` 读回必须仍是 ``tuple``。
    """

    def test_permission_decision_roundtrip_keeps_targets_as_tuple(self) -> None:
        event = next(e for e in sample_events() if isinstance(e, PermissionDecisionEvent))
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, PermissionDecisionEvent)
        assert restored == event
        assert isinstance(restored.targets, tuple)
        assert restored.targets == ("/etc/hosts", "/etc/hosts.bak")

    def test_decide_and_approve_durations_stay_separate(self) -> None:
        """判定快、等人久——两个耗时混在一起就分不清是谁慢（ADR-0018 决定四）。"""
        event = next(e for e in sample_events() if isinstance(e, PermissionDecisionEvent))
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, PermissionDecisionEvent)
        assert restored.decide_ms == 3
        assert restored.approve_ms == 12_480

    def test_audit_events_default_fields(self) -> None:
        decision = event_from_dict(
            {
                "type": "permission_decision",
                "agent_id": "root",
                "seq": 1,
                "tool_call_id": "c1",
                "tool_name": "bash",
                "action": "exec",
                "verdict": "allow",
                "reason": "工作区内",
                "targets": [],
            }
        )
        assert isinstance(decision, PermissionDecisionEvent)
        assert decision.targets == ()
        assert decision.approver is None
        assert decision.decide_ms == 0
        assert decision.approve_ms == 0

        effect = event_from_dict(
            {
                "type": "side_effect",
                "agent_id": "root",
                "seq": 2,
                "tool_call_id": "c1",
                "tool_name": "bash",
                "kind": "process_spawn",
                "target": "pytest -q",
            }
        )
        assert isinstance(effect, SideEffectEvent)
        assert effect.reversible is False

    def test_verdict_error_is_a_legal_verdict(self) -> None:
        """``error`` 表示判定自己失效、操作被拒——它不是"放行"，必须能如实落盘。"""
        event = PermissionDecisionEvent(
            agent_id="root", seq=1, tool_call_id="c1", tool_name="bash",
            action="exec", verdict="error", reason="判定模块抛异常（ValueError）",
        )
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, PermissionDecisionEvent)
        assert restored.verdict == "error"

    @pytest.mark.parametrize(
        ("field", "bad_value"),
        [
            ("verdict", "maybe"),
            ("verdict", "ALLOW"),
            ("action", "delete"),
            ("kind", "file_delete"),
        ],
    )
    def test_unknown_enum_value_is_rejected_not_guessed(
        self, field: str, bad_value: str
    ) -> None:
        """把不认识的 verdict 悄悄当成 allow，等于给失效的判定开后门。"""
        row: dict[str, Any] = {
            "type": "permission_decision",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "read_file",
            "action": "read",
            "verdict": "allow",
            "reason": "x",
            "targets": [],
        }
        if field == "kind":
            row = {
                "type": "side_effect",
                "agent_id": "root",
                "seq": 1,
                "tool_call_id": "c1",
                "tool_name": "write_file",
                "kind": "file_write",
                "target": "/tmp/a",
            }
        row[field] = bad_value
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(row)
        assert field in str(exc_info.value)
        assert bad_value in str(exc_info.value)

    def test_targets_must_be_a_string_array(self) -> None:
        base = {
            "type": "permission_decision",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "read_file",
            "action": "read",
            "verdict": "ask",
            "reason": "x",
        }
        with pytest.raises(ValueError, match="targets"):
            event_from_dict({**base, "targets": "/etc/hosts"})
        with pytest.raises(ValueError, match=r"targets\[0\]"):
            event_from_dict({**base, "targets": [123]})

    def test_missing_field_reports_missing_not_undefined(self) -> None:
        """漏加解码分支时 M2 的严格契约会报"未定义字段"——那是 bug 的信号，不是缺字段。

        这条用例锁死：缺字段必须报"缺少必填字段"。
        """
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(
                {
                    "type": "permission_decision",
                    "agent_id": "root",
                    "seq": 1,
                    "tool_call_id": "c1",
                    "tool_name": "read_file",
                    "action": "read",
                    "verdict": "allow",
                    # 故意缺 reason 与 targets
                }
            )
        message = str(exc_info.value)
        assert "缺少必填字段" in message
        assert "未定义的字段" not in message

    def test_non_bool_reversible_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="reversible"):
            event_from_dict(
                {
                    "type": "side_effect",
                    "agent_id": "root",
                    "seq": 1,
                    "tool_call_id": "c1",
                    "tool_name": "write_file",
                    "kind": "file_write",
                    "target": "/tmp/a",
                    "reversible": "yes",
                }
            )

    def test_duration_must_be_int_not_bool(self) -> None:
        row = {
            "type": "permission_decision",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "read_file",
            "action": "read",
            "verdict": "allow",
            "reason": "x",
            "targets": [],
            "decide_ms": True,
        }
        with pytest.raises(ValueError, match="decide_ms"):
            event_from_dict(row)

    def test_audit_events_never_enter_model_context(self) -> None:
        """审计数据不是上下文：投影出的 ModelRequest 里不能出现它们。

        这条用例曾经是空转的，两个原因叠加：
        1. 样例里的判定事件属于 ``child-1``，而投影的是 ``root``——事件根本不在范围内；
        2. 断言检查的关键词在样例文案里压根不存在。
        所以这里**自己造一条属于 root 的审计事件**，并断言它独有的字段值都不出现。
        """
        from meteor.context.assembler import DefaultContextAssembler
        from meteor.context.log import InMemoryLog
        from meteor.types import AgentSpec, Boundary

        decision = PermissionDecisionEvent(
            agent_id="root", seq=1, tool_call_id="c-audit",
            tool_name="read_file", action="read", verdict="ask",
            reason="AUDIT_REASON_SENTINEL",
            targets=("AUDIT_TARGET_SENTINEL",),
            approver="AUDIT_APPROVER_SENTINEL",
        )
        effect = SideEffectEvent(
            agent_id="root", seq=2, tool_call_id="c-audit",
            tool_name="write_file", kind="file_write",
            target="AUDIT_EFFECT_SENTINEL",
        )
        user = UserMessageEvent(agent_id="root", seq=3, message=Message.user("看看目录"))

        log = InMemoryLog()
        for event in (decision, effect, user):
            log.append(event)

        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=Path("/tmp"))
        )
        request = DefaultContextAssembler().assemble(log, "root", spec, ())

        def _dump(message: Message) -> str:
            parts: list[str] = [message.role]
            for block in message.content:
                parts.append(
                    json.dumps(_serialize_for_test(block), ensure_ascii=False, default=str)
                )
            return " ".join(parts)

        dumped = " ".join(_dump(message) for message in request.messages)

        # 前置条件：审计事件确实在投影范围内，且投影器确实产出了内容（否则断言是空转）
        assert {e.event_type for e in log.events_for("root")} >= {
            "permission_decision", "side_effect", "user_message"
        }
        assert "看看目录" in dumped, "投影器没产出用户消息——这条断言是空转"

        # 审计事件的独有字段值，一个都不许进上下文
        for sentinel in (
            "AUDIT_REASON_SENTINEL",
            "AUDIT_TARGET_SENTINEL",
            "AUDIT_APPROVER_SENTINEL",
            "AUDIT_EFFECT_SENTINEL",
            "permission_decision",
            "side_effect",
        ):
            assert sentinel not in dumped, f"审计数据泄漏进模型上下文：{sentinel}"


class TestAuditEventsDoNotBreakM2Invariants:
    """M3-1：新事件是纯增量——不得破坏 M2 的四条不变量，也不得让旧日志读不出来。"""

    def _audit_log(self) -> list[LogEvent]:
        return [
            UserMessageEvent(agent_id="root", seq=1, message=Message.user("读 a.py")),
            AssistantMessageEvent(
                agent_id="root", seq=2, finish_reason="tool_calls",
                message=Message.assistant(
                    "", tool_calls=(ToolCallBlock(id="c1", name="read_file", arguments_raw="{}"),)
                ),
            ),
            ToolCallStartedEvent(
                agent_id="root", seq=3, tool_call_id="c1", name="read_file", arguments_raw="{}"
            ),
            PermissionDecisionEvent(
                agent_id="root", seq=4, tool_call_id="c1", tool_name="read_file",
                action="read", verdict="ask", reason="路径在工作区之外",
                targets=("/etc/hosts",), approver="terminal", decide_ms=2, approve_ms=900,
            ),
            ToolResultEvent(
                agent_id="root", seq=5, name="read_file",
                result=ToolResultBlock(tool_call_id="c1", content="已拒绝", is_error=True),
            ),
            SideEffectEvent(
                agent_id="root", seq=6, tool_call_id="c1", tool_name="read_file",
                kind="process_spawn", target="ls",
            ),
            TurnStartedEvent(agent_id="root", seq=7, turn_id="t1"),
            TurnFinishedEvent(agent_id="root", seq=8, turn_id="t1", finish_reason="stop"),
        ]

    def test_validate_log_reports_nothing_for_audit_events(self) -> None:
        """新事件不参与 tool_call_id 配对、不参与 turn 配对，也不带 parent_id 血缘。"""
        from meteor.context.recovery import validate_log

        assert validate_log(self._audit_log()) == []

    def test_audit_events_are_not_treated_as_tool_results(self) -> None:
        """判定事件有 tool_call_id，但**不是**工具结果——不能拿去配对提议。

        反例：若校验器把判定事件当成结果，一个"提议了但从未执行"的调用
        会被误判成已配对，悬空 tool_call_id 就漏检了。
        """
        from meteor.context.recovery import validate_log

        events = [e for e in self._audit_log() if not isinstance(e, ToolResultEvent)]
        problems = validate_log(events)
        assert any("悬空 tool_call_id" in problem for problem in problems)

    def test_m2_style_log_without_audit_events_still_roundtrips(self) -> None:
        """旧日志（无新事件）读回行为完全不变——M3 日志向后兼容 M2。"""
        m2_only = [e for e in self._audit_log()
                   if not isinstance(e, (PermissionDecisionEvent, SideEffectEvent))]
        for event in m2_only:
            assert event_from_dict(event.to_dict()) == event
        assert not any(
            isinstance(event_from_dict(e.to_dict()), (PermissionDecisionEvent, SideEffectEvent))
            for e in m2_only
        )

    def test_format_version_stays_one(self) -> None:
        """纯增量不改版本号：改版本会让 M2 写出的日志被 M3 拒绝。"""
        assert LOG_FORMAT_VERSION == 1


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
