"""M5-2 记账事件：五类新事件 + ``SideEffectEvent.snapshot_ref``。

守三条：
* **往返无损且类型保真**：``Path`` / ``tuple`` 读回仍是原类型；
* **严格拒绝**：不认识的枚举值、错类型、多余字段一律报可读错误；
* **投影隔离**：五类新事件都不进模型上下文，也不破坏 ``validate_log`` 的不变量。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from meteor.context.assembler import DefaultContextAssembler
from meteor.context.log import InMemoryLog
from meteor.context.recovery import validate_log
from meteor.types import (
    LOG_FORMAT_VERSION,
    AgentSpec,
    Boundary,
    BudgetExhaustedEvent,
    Message,
    ModelAttemptEvent,
    ModelDegradedEvent,
    SideEffectEvent,
    SnapshotEvent,
    UndoEvent,
    UserMessageEvent,
    event_from_dict,
)


def attempt(**overrides: Any) -> ModelAttemptEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 1,
        "attempt": 2,
        "max_attempts": 3,
        "delay_ms": 500,
        "error_kind": "ModelHTTPError",
        "status_code": 429,
    }
    base.update(overrides)
    return ModelAttemptEvent(**base)


def degraded(**overrides: Any) -> ModelDegradedEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 2,
        "from_model": "deepseek-chat",
        "to_model": "deepseek-reasoner",
        "reason": "主模型重试耗尽",
        "attempts": 3,
    }
    base.update(overrides)
    return ModelDegradedEvent(**base)


def exhausted(**overrides: Any) -> BudgetExhaustedEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 3,
        "limit": "max_cost",
        "used": 125,
        "limit_value": 100,
    }
    base.update(overrides)
    return BudgetExhaustedEvent(**base)


def snapshot(**overrides: Any) -> SnapshotEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 4,
        "tool_call_id": "call_1",
        "path": Path("/tmp/workspace/a.py"),
        "ref": "snap-a1b2",
        "existed": True,
        "bytes_before": 128,
    }
    base.update(overrides)
    return SnapshotEvent(**base)


def undo(**overrides: Any) -> UndoEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 5,
        "restored": (10, 11),
        "skipped": (12,),
        "paths": (Path("/tmp/workspace/a.py"),),
        "reason": "用户撤销最近两次写",
    }
    base.update(overrides)
    return UndoEvent(**base)


def all_samples() -> list[Any]:
    return [attempt(), degraded(), exhausted(), snapshot(), undo()]


class TestRoundTrip:
    @pytest.mark.parametrize(
        "event", all_samples(), ids=lambda e: type(e).__name__
    )
    def test_event_roundtrips(self, event: Any) -> None:
        assert event_from_dict(event.to_dict()) == event

    def test_roundtrip_survives_json(self) -> None:
        for event in all_samples():
            encoded = json.dumps(event.to_dict(), ensure_ascii=False)
            assert event_from_dict(json.loads(encoded)) == event

    def test_snapshot_path_survives_as_path_object(self) -> None:
        """顶层 ``Path`` 没有 metadata 的类型标签，读回必须仍是 ``Path``。"""
        restored = event_from_dict(snapshot().to_dict())
        assert isinstance(restored, SnapshotEvent)
        assert isinstance(restored.path, Path)
        assert restored.path == Path("/tmp/workspace/a.py")

    def test_undo_tuples_survive_as_tuples(self) -> None:
        restored = event_from_dict(undo().to_dict())
        assert isinstance(restored, UndoEvent)
        assert isinstance(restored.restored, tuple)
        assert isinstance(restored.skipped, tuple)
        assert isinstance(restored.paths, tuple)
        assert all(isinstance(p, Path) for p in restored.paths)
        assert restored.restored == (10, 11)
        assert restored.skipped == (12,)

    def test_optional_fields_use_defaults(self) -> None:
        restored = event_from_dict(
            {
                "type": "model_attempt",
                "agent_id": "root",
                "seq": 1,
                "attempt": 1,
                "max_attempts": 1,
            }
        )
        assert isinstance(restored, ModelAttemptEvent)
        assert restored.delay_ms == 0
        assert restored.error_kind == ""
        assert restored.status_code is None

        restored_undo = event_from_dict(
            {
                "type": "undo",
                "agent_id": "root",
                "seq": 2,
                "restored": [],
                "skipped": [],
                "paths": [],
                "reason": "没有可撤销项",
            }
        )
        assert isinstance(restored_undo, UndoEvent)
        assert restored_undo.restored == ()
        assert restored_undo.paths == ()

    def test_format_version_stays_one(self) -> None:
        assert LOG_FORMAT_VERSION == 1


class TestSideEffectSnapshotRef:
    def test_snapshot_ref_roundtrips(self) -> None:
        event = SideEffectEvent(
            agent_id="root", seq=1, tool_call_id="c1", tool_name="write_file",
            kind="file_write", target="/tmp/ws/a.py", reversible=True,
            snapshot_ref="snap-a1b2",
        )
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, SideEffectEvent)
        assert restored == event
        assert restored.reversible is True
        assert restored.snapshot_ref == "snap-a1b2"

    def test_old_log_without_snapshot_ref_decodes_to_none(self) -> None:
        """M3 写出的日志没有 snapshot_ref 字段——必须能读回并默认 None。"""
        row = {
            "type": "side_effect",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "write_file",
            "kind": "file_write",
            "target": "/tmp/ws/a.py",
            "reversible": False,
        }
        restored = event_from_dict(row)
        assert isinstance(restored, SideEffectEvent)
        assert restored.snapshot_ref is None
        assert restored.reversible is False

    def test_reversible_without_snapshot_ref_is_rejected(self) -> None:
        """没有快照不能记可逆——构造期与解码期都要拦住。"""
        with pytest.raises(ValueError, match="snapshot_ref"):
            SideEffectEvent(
                agent_id="root", seq=1, tool_call_id="c1", tool_name="write_file",
                kind="file_write", target="/tmp/ws/a.py", reversible=True,
            )
        row = {
            "type": "side_effect",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "write_file",
            "kind": "file_write",
            "target": "/tmp/ws/a.py",
            "reversible": True,
        }
        with pytest.raises(ValueError, match="snapshot_ref"):
            event_from_dict(row)

    def test_non_string_snapshot_ref_is_rejected(self) -> None:
        row = {
            "type": "side_effect",
            "agent_id": "root",
            "seq": 1,
            "tool_call_id": "c1",
            "tool_name": "write_file",
            "kind": "file_write",
            "target": "/tmp/ws/a.py",
            "snapshot_ref": 123,
        }
        with pytest.raises(ValueError, match="snapshot_ref"):
            event_from_dict(row)


class TestStrictRejection:
    def test_unknown_budget_limit_is_rejected(self) -> None:
        """猜错 limit 会把"预算停了"记成错误的维度。"""
        row = exhausted().to_dict()
        row["limit"] = "tokens_are_hard"
        with pytest.raises(ValueError, match="limit"):
            event_from_dict(row)

    def test_budget_used_must_be_int_not_bool(self) -> None:
        row = exhausted().to_dict()
        row["used"] = True
        with pytest.raises(ValueError, match="used"):
            event_from_dict(row)

    def test_snapshot_path_must_be_string_in_json(self) -> None:
        row = snapshot().to_dict()
        row["path"] = ["/tmp/a.py"]
        with pytest.raises(ValueError, match="path"):
            event_from_dict(row)

    def test_snapshot_existed_must_be_bool(self) -> None:
        row = snapshot().to_dict()
        row["existed"] = "yes"
        with pytest.raises(ValueError, match="existed"):
            event_from_dict(row)

    def test_attempt_status_code_must_be_int_or_none(self) -> None:
        row = attempt().to_dict()
        row["status_code"] = "429"
        with pytest.raises(ValueError, match="status_code"):
            event_from_dict(row)

    def test_degraded_missing_reason_reports_missing(self) -> None:
        row = degraded().to_dict()
        del row["reason"]
        with pytest.raises(ValueError, match="缺少必填字段"):
            event_from_dict(row)

    def test_undo_missing_fields_reports_missing(self) -> None:
        for field in ("restored", "skipped", "paths", "reason"):
            row = undo().to_dict()
            del row[field]
            with pytest.raises(ValueError, match="缺少必填字段"):
                event_from_dict(row)

    def test_degraded_attempts_is_required(self) -> None:
        row = degraded().to_dict()
        del row["attempts"]
        with pytest.raises(ValueError, match="attempts"):
            event_from_dict(row)

    def test_snapshot_bytes_before_is_required(self) -> None:
        row = snapshot().to_dict()
        del row["bytes_before"]
        with pytest.raises(ValueError, match="bytes_before"):
            event_from_dict(row)

    def test_undo_restored_items_must_be_ints(self) -> None:
        row = undo().to_dict()
        row["restored"] = ["10"]
        with pytest.raises(ValueError, match=r"restored\[0\]"):
            event_from_dict(row)

    def test_extra_field_is_rejected(self) -> None:
        row = degraded().to_dict()
        row["surprise"] = 1
        with pytest.raises(ValueError, match="surprise"):
            event_from_dict(row)


class TestProjectionIsolation:
    def test_new_events_never_enter_model_context(self) -> None:
        """五类新事件 + SideEffectEvent 都是审计/信号，不进模型上下文。"""
        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("看看目录")))
        log.append(SideEffectEvent(
            agent_id="root", tool_call_id="c1", tool_name="write_file",
            kind="file_write", target="SIDE_EFFECT_SENTINEL", reversible=True,
            snapshot_ref="SNAPSHOT_REF_SENTINEL",
        ))
        log.append(ModelAttemptEvent(
            agent_id="root", attempt=2, max_attempts=3, delay_ms=500,
            error_kind="ATTEMPT_KIND_SENTINEL", status_code=429,
        ))
        log.append(ModelDegradedEvent(
            agent_id="root", from_model="FROM_MODEL_SENTINEL",
            to_model="TO_MODEL_SENTINEL", reason="DEGRADED_REASON_SENTINEL",
            attempts=3,
        ))
        log.append(BudgetExhaustedEvent(
            agent_id="root", limit="max_cost", used=1, limit_value=2,
        ))
        log.append(SnapshotEvent(
            agent_id="root", tool_call_id="c1", path=Path("/tmp/SNAPSHOT_PATH_SENTINEL"),
            ref="SNAPSHOT_EVENT_REF_SENTINEL", existed=True, bytes_before=3,
        ))
        log.append(UndoEvent(
            agent_id="root", restored=(1,), skipped=(2,),
            paths=(Path("/tmp/UNDO_PATH_SENTINEL"),), reason="UNDO_REASON_SENTINEL",
        ))

        spec = AgentSpec(
            name="root", model="deepseek-chat",
            boundary=Boundary(workspace=Path("/tmp")),
        )
        request = DefaultContextAssembler().assemble(log, "root", spec, ())
        dumped = " ".join(
            str(getattr(block, "text", ""))
            for message in request.messages
            for block in message.content
        )
        assert "看看目录" in dumped
        for sentinel in (
            "SIDE_EFFECT_SENTINEL",
            "SNAPSHOT_REF_SENTINEL",
            "ATTEMPT_KIND_SENTINEL",
            "FROM_MODEL_SENTINEL",
            "TO_MODEL_SENTINEL",
            "DEGRADED_REASON_SENTINEL",
            "SNAPSHOT_PATH_SENTINEL",
            "SNAPSHOT_EVENT_REF_SENTINEL",
            "UNDO_PATH_SENTINEL",
            "UNDO_REASON_SENTINEL",
            "model_attempt",
            "model_degraded",
            "budget_exhausted",
            "snapshot",
            "undo",
        ):
            assert sentinel not in dumped, f"审计数据泄漏进模型上下文：{sentinel}"


class TestLogInvariantsUnaffected:
    def _log(self) -> InMemoryLog:
        from meteor.types import TurnFinishedEvent, TurnStartedEvent

        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(UserMessageEvent(agent_id="root", message=Message.user("写文件")))
        for event in all_samples():
            log.append(event)
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        return log

    def test_validate_log_is_clean_with_new_events(self) -> None:
        assert validate_log(self._log().all_events()) == []

    def test_new_events_are_not_treated_as_side_effects_or_tool_results(self) -> None:
        """新事件有 tool_call_id / path，但不是工具结果或副作用——不参与配对。"""
        log = InMemoryLog()
        for event in all_samples():
            log.append(event)
        # 只有新事件、没有 turn/工具提议：不变量校验只报缺 TurnFinished（若有 TurnStarted），
        # 这里没有任何 turn 事件，所以应为空。
        assert validate_log(log.all_events()) == []


class TestRegistry:
    def test_new_events_are_registered(self) -> None:
        from meteor.types import EVENT_REGISTRY

        for event in all_samples():
            assert EVENT_REGISTRY.get(event.event_type) is type(event)
