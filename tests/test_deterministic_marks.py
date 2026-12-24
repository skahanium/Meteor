"""M4-2 确定性标记器：识别四类死内容（ADR-0014 决定 1 第一层）。

三条最关键的纪律：
* **标记不改写历史**——只追加事件，已有事件逐字不变（ADR-0014 "标记廉价"）；
* **幂等**——跑两次不产生重复标记；
* **无 I/O、不导入 tools/**——只读日志，通过事件里的 metadata 拿路径。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from meteor.context import InMemoryLog
from meteor.context.marks import (
    SIMILAR_PREFIX_CHARS,
    find_marks,
    mark_context,
    normalize_signature,
)
from meteor.types import ContextMarkedEvent, ToolResultBlock, ToolResultEvent


def result_event(
    seq: int,
    name: str,
    content: str,
    *,
    is_error: bool = False,
    **metadata: Any,
) -> ToolResultEvent:
    return ToolResultEvent(
        agent_id="root",
        seq=seq,
        name=name,
        result=ToolResultBlock(
            tool_call_id=f"c{seq}",
            content=content,
            is_error=is_error,
            metadata=metadata or None,
        ),
    )


def log_of(*events: ToolResultEvent) -> InMemoryLog:
    log = InMemoryLog()
    for event in events:
        log.append(event)
    return log


def marks_by_seq(log: InMemoryLog) -> dict[int, ContextMarkedEvent]:
    return {m.target_seq: m for m in find_marks(log.all_events())}


class TestNormalizeSignature:
    def test_strips_whitespace_variations(self) -> None:
        assert normalize_signature("  a  b  ") == normalize_signature("a b")
        assert normalize_signature("a\n\nb") == normalize_signature("a b")

    def test_preserves_substantive_content(self) -> None:
        """只去易变部分，不改实质——把不同内容判成重复比漏判更危险。"""
        assert normalize_signature("value = 1") != normalize_signature("value = 2")
        assert normalize_signature("abc") != normalize_signature("abd")

    def test_empty_and_whitespace_only(self) -> None:
        assert normalize_signature("") == ""
        assert normalize_signature("   \n  ") == ""


class TestSuperseded:
    def test_reread_marks_old_read(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1}, "只标旧的那条，新读不标"
        assert marks[1].kind == "superseded"
        assert marks[1].paths == (Path("/ws/a.py"),)

    def test_three_reads_mark_first_two(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
            result_event(3, "read_file", "v3", path=Path("/ws/a.py")),
        )
        assert set(marks_by_seq(log)) == {1, 2}

    def test_different_paths_are_independent(self) -> None:
        log = log_of(
            result_event(1, "read_file", "a", path=Path("/ws/a.py")),
            result_event(2, "read_file", "b", path=Path("/ws/b.py")),
        )
        assert marks_by_seq(log) == {}

    def test_same_command_rerun_marks_old_output(self) -> None:
        log = log_of(
            result_event(1, "bash", "out1", command="pytest"),
            result_event(2, "bash", "out2", command="pytest"),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1}
        assert marks[1].kind == "superseded"

    def test_different_commands_are_independent(self) -> None:
        log = log_of(
            result_event(1, "bash", "o1", command="pytest"),
            result_event(2, "bash", "o2", command="ruff"),
        )
        assert marks_by_seq(log) == {}


class TestStale:
    def test_write_after_read_makes_read_stale(self) -> None:
        log = log_of(
            result_event(1, "read_file", "old content", path=Path("/ws/a.py")),
            result_event(2, "write_file", "written", path=Path("/ws/a.py")),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1}
        assert marks[1].kind == "stale"

    def test_read_after_write_is_not_stale(self) -> None:
        """写入之后的读取是最新的，不该标 stale。"""
        log = log_of(
            result_event(1, "write_file", "written", path=Path("/ws/a.py")),
            result_event(2, "read_file", "new content", path=Path("/ws/a.py")),
        )
        assert marks_by_seq(log) == {}

    def test_edit_also_makes_reads_stale(self) -> None:
        log = log_of(
            result_event(1, "read_file", "old", path=Path("/ws/a.py")),
            result_event(2, "edit_file", "edited", path=Path("/ws/a.py")),
        )
        marks = marks_by_seq(log)
        assert marks[1].kind == "stale"

    def test_write_to_other_file_does_not_affect(self) -> None:
        log = log_of(
            result_event(1, "read_file", "old", path=Path("/ws/a.py")),
            result_event(2, "write_file", "written", path=Path("/ws/b.py")),
        )
        assert marks_by_seq(log) == {}


class TestDuplicate:
    def test_identical_output_marks_old(self) -> None:
        log = log_of(
            result_event(1, "bash", "same output", command="cmd1"),
            result_event(2, "bash", "same output", command="cmd2"),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1}
        assert marks[1].kind == "duplicate"

    def test_whitespace_variation_counts_as_duplicate(self) -> None:
        log = log_of(
            result_event(1, "bash", "same   output", command="cmd1"),
            result_event(2, "bash", "  same output  ", command="cmd2"),
        )
        assert 1 in marks_by_seq(log)

    def test_different_content_is_not_duplicate(self) -> None:
        log = log_of(
            result_event(1, "bash", "output A", command="cmd1"),
            result_event(2, "bash", "output B", command="cmd2"),
        )
        assert marks_by_seq(log) == {}

    def test_empty_output_not_marked_duplicate(self) -> None:
        """空输出不判重复——两条空输出没有"信息被取代"的意义。"""
        log = log_of(
            result_event(1, "bash", "", command="cmd1"),
            result_event(2, "bash", "   ", command="cmd2"),
        )
        assert marks_by_seq(log) == {}

    def test_three_identical_outputs_mark_both_old_ones(self) -> None:
        """三条相同输出：前两条都该标 duplicate，只有最后一条保留。"""
        log = log_of(
            result_event(1, "bash", "same output", command="cmd1"),
            result_event(2, "bash", "same output", command="cmd2"),
            result_event(3, "bash", "same output", command="cmd3"),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1, 2}
        assert all(m.kind == "duplicate" for m in marks.values())


class TestSimilar:
    def test_same_prefix_different_content_marks_similar(self) -> None:
        head = "x" * SIMILAR_PREFIX_CHARS
        log = log_of(
            result_event(1, "bash", head + "AAA", command="cmd1"),
            result_event(2, "bash", head + "BBB", command="cmd2"),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1}
        assert marks[1].kind == "similar"

    def test_short_output_not_marked_similar(self) -> None:
        """太短的输出不判相似——避免把 "OK" 之类的判成相似。"""
        log = log_of(
            result_event(1, "bash", "OK", command="cmd1"),
            result_event(2, "bash", "OK then more", command="cmd2"),
        )
        assert marks_by_seq(log) == {}

    def test_three_similar_outputs_mark_both_old_ones(self) -> None:
        head = "x" * SIMILAR_PREFIX_CHARS
        log = log_of(
            result_event(1, "bash", head + "AAA", command="cmd1"),
            result_event(2, "bash", head + "BBB", command="cmd2"),
            result_event(3, "bash", head + "CCC", command="cmd3"),
        )
        marks = marks_by_seq(log)
        assert set(marks) == {1, 2}
        assert all(m.kind == "similar" for m in marks.values())

    def test_identical_output_is_duplicate_not_similar(self) -> None:
        """完全相同是 duplicate，不是 similar——优先级更高。"""
        head = "x" * SIMILAR_PREFIX_CHARS
        log = log_of(
            result_event(1, "bash", head + "AAA", command="cmd1"),
            result_event(2, "bash", head + "AAA", command="cmd2"),
        )
        marks = marks_by_seq(log)
        assert marks[1].kind == "duplicate"


class TestPriority:
    def test_superseded_beats_duplicate(self) -> None:
        """同一目标被多类规则命中时保留优先级最高的（ADR-0014 决定 3）。"""
        log = log_of(
            result_event(1, "read_file", "same", path=Path("/ws/a.py")),
            result_event(2, "read_file", "same", path=Path("/ws/a.py")),
        )
        marks = marks_by_seq(log)
        assert marks[1].kind == "superseded", "已被取代优先于重复"

    def test_each_target_marked_at_most_once(self) -> None:
        log = log_of(
            result_event(1, "read_file", "same", path=Path("/ws/a.py")),
            result_event(2, "read_file", "same", path=Path("/ws/a.py")),
            result_event(3, "write_file", "w", path=Path("/ws/a.py")),
        )
        marks = find_marks(log.all_events())
        targets = [m.target_seq for m in marks]
        assert len(targets) == len(set(targets)), "同一目标不能标两次"


class TestFailedResultsNotMarked:
    def test_error_results_are_not_marked(self) -> None:
        """失败的工具结果不标——模型要看到"上次为什么失败"才能改对。"""
        log = log_of(
            result_event(1, "read_file", "错误：文件不存在", path=Path("/ws/a.py"),
                         is_error=True),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        assert marks_by_seq(log) == {}


class TestMarkingNeverRewritesHistory:
    def test_append_preserves_existing_events(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        before = tuple(e.to_dict() for e in log.all_events())

        mark_context(log, "root")

        after = tuple(e.to_dict() for e in log.all_events())
        assert after[: len(before)] == before, "标记不能改动已有事件"

    def test_marks_have_rule_source(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        appended = mark_context(log, "root")
        assert all(m.source == "rule" for m in appended)

    def test_marked_events_carry_agent_id(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        appended = mark_context(log, "root")
        assert all(m.agent_id == "root" for m in appended)


class TestIdempotent:
    def test_rule_marker_skips_target_already_marked_by_model(self) -> None:
        """同一目标只留一条标记：模型先标了，规则标记不再重复写。"""
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        log.append(
            ContextMarkedEvent(
                agent_id="root", target_seq=1, kind="explicit",
                reason="模型先标了", source="model",
            )
        )
        assert mark_context(log, "root") == ()
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert len(marks) == 1, "同一目标不能既有一条模型标记又有一条规则标记"

    def test_second_run_appends_nothing(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        first = mark_context(log, "root")
        second = mark_context(log, "root")
        assert len(first) == 1
        assert second == (), "已标记过的目标不重复标"

    def test_no_duplicate_mark_events_in_log(self) -> None:
        log = log_of(
            result_event(1, "read_file", "v1", path=Path("/ws/a.py")),
            result_event(2, "read_file", "v2", path=Path("/ws/a.py")),
        )
        mark_context(log, "root")
        mark_context(log, "root")
        mark_context(log, "root")
        marks = [e for e in log.all_events() if isinstance(e, ContextMarkedEvent)]
        assert len(marks) == 1


class TestNoIOAndNoToolsDependency:
    def test_marks_module_does_not_import_tools(self) -> None:
        """架构纪律：标记器通过事件里的 metadata 拿路径，不依赖工具实现。"""
        source = Path("src/meteor/context/marks.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("meteor.tools"), (
                    f"context/marks.py 不应导入 {node.module}"
                )
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("meteor.tools")

    def test_finding_marks_does_no_file_io(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        """标记器只读日志——跑测试时目录可能已被删，不能因此崩。"""
        def _boom(*_a: Any, **_k: Any) -> None:
            raise AssertionError("标记器不应做 I/O")

        monkeypatch.setattr(Path, "read_text", _boom)
        monkeypatch.setattr(Path, "open", _boom)

        log = log_of(
            result_event(1, "read_file", "v1", path=tmp_path / "a.py"),
            result_event(2, "read_file", "v2", path=tmp_path / "a.py"),
        )
        assert len(find_marks(log.all_events())) == 1


class TestBashHonesty:
    def test_bash_output_marks_have_no_paths(self) -> None:
        """bash 的路径无法追踪——标记的 paths 为空，不假装能判。"""
        log = log_of(
            result_event(1, "bash", "out", command="cat /ws/a.py"),
            result_event(2, "bash", "out", command="cat /ws/a.py"),
        )
        marks = marks_by_seq(log)
        assert marks[1].paths == (), "bash 绕道读文件无法追踪路径"
