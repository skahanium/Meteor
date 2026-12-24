"""M4-1 记账事件：标记与压缩摘要。

最重要的三条：
* **标记不改写历史**——这是 ADR-0014 "标记廉价"的定义；
* **paths 读回仍是 tuple[Path, ...]**——活锁检测要跨平台比较路径，str 会出错；
* **不进模型上下文**——标记是给清扫用的，不是给模型看的。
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
    CompactionSummaryEvent,
    ContextMarkedEvent,
    Message,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
    event_from_dict,
)


def marked(**overrides: Any) -> ContextMarkedEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 10,
        "target_seq": 5,
        "kind": "superseded",
        "reason": "同一路径被重新读取",
        "paths": (Path("/tmp/ws/a.py"),),
        "source": "rule",
    }
    base.update(overrides)
    return ContextMarkedEvent(**base)


def summary(**overrides: Any) -> CompactionSummaryEvent:
    base: dict[str, Any] = {
        "agent_id": "root",
        "seq": 11,
        "swept_seqs": (3, 4, 5),
        "kept_seqs": (1, 2, 6),
        "paths": (Path("/tmp/ws/a.py"),),
        "reason": "累计租金达到买断价",
        "saved_tokens_estimate": 1200,
    }
    base.update(overrides)
    return CompactionSummaryEvent(**base)


class TestRoundTrip:
    def test_marked_event_roundtrips(self) -> None:
        event = marked()
        assert event_from_dict(event.to_dict()) == event

    def test_summary_event_roundtrips(self) -> None:
        event = summary()
        assert event_from_dict(event.to_dict()) == event

    def test_roundtrip_survives_json(self) -> None:
        for event in (marked(), summary()):
            encoded = json.dumps(event.to_dict(), ensure_ascii=False)
            assert event_from_dict(json.loads(encoded)) == event

    def test_paths_survive_as_path_objects(self) -> None:
        """``paths`` 必须是 ``tuple[Path, ...]``，不能退化成 ``list[str]``。"""
        restored = event_from_dict(marked().to_dict())
        assert isinstance(restored, ContextMarkedEvent)
        assert isinstance(restored.paths, tuple)
        assert all(isinstance(p, Path) for p in restored.paths)
        assert restored.paths == (Path("/tmp/ws/a.py"),)

    def test_empty_paths_roundtrip(self) -> None:
        """没有路径的标记（如 duplicate）也要能往返。"""
        event = marked(paths=(), kind="duplicate", reason="输出签名完全重复")
        restored = event_from_dict(event.to_dict())
        assert isinstance(restored, ContextMarkedEvent)
        assert restored.paths == ()

    def test_seqs_survive_as_tuple_of_int(self) -> None:
        restored = event_from_dict(summary().to_dict())
        assert isinstance(restored, CompactionSummaryEvent)
        assert isinstance(restored.swept_seqs, tuple)
        assert all(isinstance(n, int) and not isinstance(n, bool) for n in restored.swept_seqs)

    def test_optional_fields_default(self) -> None:
        restored = event_from_dict({
            "type": "compaction_summary",
            "agent_id": "root",
            "seq": 1,
            "swept_seqs": [3],
        })
        assert isinstance(restored, CompactionSummaryEvent)
        assert restored.kept_seqs == ()
        assert restored.paths == ()
        assert restored.reason == ""
        assert restored.saved_tokens_estimate == 0

    def test_format_version_stays_one(self) -> None:
        """纯增量不改版本号：M3 写出的日志仍能被 M4 读。"""
        from meteor.types import LOG_FORMAT_VERSION

        assert LOG_FORMAT_VERSION == 1


class TestStrictRejection:
    @pytest.mark.parametrize("bad", ["nope", "SUPERSEDED", "old"])
    def test_unknown_mark_kind_is_rejected(self, bad: str) -> None:
        """不认识的 kind 不能猜——猜错会让清扫清掉不该清的东西。"""
        row = marked().to_dict()
        row["kind"] = bad
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(row)
        assert "kind" in str(exc_info.value)

    @pytest.mark.parametrize("bad", ["auto", "RULE", "harness"])
    def test_unknown_source_is_rejected(self, bad: str) -> None:
        """``source`` 区分规则标记与模型标记——2×2 实验靠它，猜错会污染实验。"""
        row = marked().to_dict()
        row["source"] = bad
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(row)
        assert "source" in str(exc_info.value)

    def test_paths_must_be_array(self) -> None:
        row = marked().to_dict()
        row["paths"] = "/tmp/ws/a.py"
        with pytest.raises(ValueError, match="paths"):
            event_from_dict(row)

    def test_paths_items_must_be_strings(self) -> None:
        row = marked().to_dict()
        row["paths"] = [123]
        with pytest.raises(ValueError, match=r"paths\[0\]"):
            event_from_dict(row)

    def test_target_seq_must_be_int_not_bool(self) -> None:
        """``isinstance(True, int)`` 为真——必须显式排除 bool。"""
        row = marked().to_dict()
        row["target_seq"] = True
        with pytest.raises(ValueError, match="target_seq"):
            event_from_dict(row)

    def test_swept_seqs_items_must_be_int(self) -> None:
        row = summary().to_dict()
        row["swept_seqs"] = ["3"]
        with pytest.raises(ValueError, match=r"swept_seqs\[0\]"):
            event_from_dict(row)

    def test_missing_required_field_reports_missing_not_undefined(self) -> None:
        """漏加解码分支时 M2 的严格契约会报"未定义字段"——那是 bug 的信号。"""
        row = marked().to_dict()
        del row["reason"]
        with pytest.raises(ValueError) as exc_info:
            event_from_dict(row)
        message = str(exc_info.value)
        assert "缺少必填字段" in message
        assert "未定义的字段" not in message


class TestMarkingNeverRewritesHistory:
    """ADR-0014 的核心定义：标记廉价 = 只追加，不改写。"""

    def test_marking_leaves_existing_events_untouched(self) -> None:
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(UserMessageEvent(agent_id="root", message=Message.user("读文件")))
        log.append(ToolResultEvent(
            agent_id="root", name="read_file",
            result=ToolResultBlock(tool_call_id="c1", content="内容"),
        ))
        before = tuple(e.to_dict() for e in log.all_events())

        log.append(marked(target_seq=3))

        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before, "标记不能改动已有事件"
        assert len(after) == len(before) + 1, "标记只追加一条"

    def test_marked_event_does_not_break_invariants(self) -> None:
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(UserMessageEvent(agent_id="root", message=Message.user("hi")))
        log.append(marked(target_seq=2))
        log.append(summary())
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        assert validate_log(log.all_events()) == []

    def test_marked_event_is_not_treated_as_tool_result(self) -> None:
        """标记有 ``target_seq``，但**不是**工具结果——不能拿去配对提议。

        反例：若校验器把标记当成结果，一个"提议了但从未执行"的调用会被误判成已配对，
        悬空 tool_call_id 就漏检了。
        """
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(marked(target_seq=1))
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        # 没有工具提议也没有工具结果——校验应通过（标记不参与配对）
        assert validate_log(log.all_events()) == []


class TestWhatEntersModelContext:
    """两类事件在上下文里的待遇**相反**——这是 ADR-0014 与 M3 审计数据的区别。

    * **标记不进**：它给清扫器用的内部信号。模型看到"某条历史被标记为无用了"
      没有意义，只会被误导；
    * **摘要必须进**（ADR-0014 的共同原则"让模型知道"）：模型不知道自己的历史
      被清掉了，就会重读被清掉的文件——**这正是活锁的起点**。
      投影由 M4-4 的装配器实现（追加一条 HarnessMessageEvent）。
    """

    def test_marks_never_enter_model_context(self) -> None:
        from meteor.types import AgentSpec, Boundary

        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("看看目录")))
        log.append(marked(target_seq=1, reason="MARK_REASON_SENTINEL",
                          paths=(Path("/tmp/SENTINEL_PATH"),)))
        log.append(summary(reason="SWEEP_REASON_SENTINEL"))

        spec = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))
        request = DefaultContextAssembler().assemble(log, "root", spec, ())

        dumped = json.dumps(
            [{"role": m.role, "text": m.text} for m in request.messages],
            ensure_ascii=False, default=str,
        )
        # 前置条件：投影器确实产出了内容（否则断言是空转）
        assert "看看目录" in dumped
        # 标记绝不进上下文
        for sentinel in ("MARK_REASON_SENTINEL", "SENTINEL_PATH", "context_marked"):
            assert sentinel not in dumped, f"标记泄漏进模型上下文：{sentinel}"

    def test_summary_enters_context_as_harness_message(self) -> None:
        """摘要**必须让模型知道**（ADR-0014 的共同原则，M4-4 已实现）。

        模型不知道自己的历史被清掉了，就会重读被清掉的文件——
        **这正是活锁的起点**（2612.29384 实测六个 harness 里四个转到超时）。
        摘要以 ``HarnessMessageEvent`` 的形式追加在末尾（原则 4：只追加）。
        """
        from meteor.types import AgentSpec, Boundary

        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("看看目录")))
        log.append(summary(reason="SWEEP_REASON_SENTINEL"))

        spec = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))
        request = DefaultContextAssembler().assemble(log, "root", spec, ())
        dumped = json.dumps(
            [{"role": m.role, "text": m.text} for m in request.messages],
            ensure_ascii=False, default=str,
        )
        assert "SWEEP_REASON_SENTINEL" in dumped, "摘要必须让模型知道"
        assert "上下文已压缩" in dumped
        # 以 harness 声音出现（原理 02 规律 4 的"第三个声音"）
        assert any(m.role == "harness" for m in request.messages)

    def test_summary_can_be_turned_off_for_comparison(self) -> None:
        """关掉压缩开关能对比"压缩前后"的请求差异（调试用）。"""
        from meteor.types import AgentSpec, Boundary

        log = InMemoryLog()
        log.append(UserMessageEvent(agent_id="root", message=Message.user("看看目录")))
        log.append(summary(reason="SWEEP_REASON_SENTINEL"))

        spec = AgentSpec(name="root", model="m", boundary=Boundary(workspace=Path("/tmp")))
        request = DefaultContextAssembler(apply_compaction=False).assemble(
            log, "root", spec, ()
        )
        dumped = json.dumps(
            [{"role": m.role, "text": m.text} for m in request.messages],
            ensure_ascii=False, default=str,
        )
        assert "SWEEP_REASON_SENTINEL" not in dumped

    def test_mark_and_summary_are_distinguished_in_docs(self) -> None:
        """两者的文档字符串必须写明待遇不同——防止后人照搬错。"""
        from meteor.types import CompactionSummaryEvent, ContextMarkedEvent

        mark_doc = ContextMarkedEvent.__doc__ or ""
        summary_doc = CompactionSummaryEvent.__doc__ or ""
        assert "不投影进模型上下文" in mark_doc
        assert "必须让模型知道" in summary_doc
        assert "绝不能进模型上下文" in summary_doc, "摘要文档要说明它与审计事件的区别"
