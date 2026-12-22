"""FileSessionLog（append-only JSONL 落盘日志）的测试。

三条关键纪律各有专项用例：
1. **与 InMemoryLog 行为等价**——同一批事件，两种实现投影出的 ModelRequest 逐字段相同；
2. **尾部半行容错、中间行损坏报错**——严格区分"崩溃产物"与"真损坏"；
3. **seq 续接**——重开日志后序号连续且唯一。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from meteor.context import (
    LOG_HEADER_MARKER,
    EventLog,
    FileSessionLog,
    InMemoryLog,
    LogCorruptedError,
    LogFormatError,
    SessionLogError,
)
from meteor.context.assembler import DefaultContextAssembler
from meteor.types import (
    LOG_FORMAT_VERSION,
    LogEvent,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Message,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    UserMessageEvent,
    utc_now,
)


def sample_events() -> list[LogEvent]:
    """一批覆盖多智能体血缘、推理块、工具结果与用量的非平凡事件。"""
    call = ToolCallBlock(id="c1", name="read_file", arguments_raw='{"path": "a.py"}')
    return [
        TurnStartedEvent(agent_id="root", turn_id="turn-1"),
        UserMessageEvent(agent_id="root", message=Message.user("读一下 a.py")),
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant("好的", reasoning="先读文件", tool_calls=(call,)),
            finish_reason="tool_calls",
        ),
        ToolResultEvent(
            agent_id="root",
            name="read_file",
            result=ToolResultBlock(
                tool_call_id="c1",
                content="x = 1",
                metadata={"path": Path("/tmp/a.py"), "lines": (1, 1)},
            ),
            duration_ms=7,
        ),
        AssistantMessageEvent(
            agent_id="root",
            message=Message.assistant("读完了：x = 1"),
            finish_reason="stop",
        ),
        UserMessageEvent(agent_id="child-1", parent_id="root", message=Message.user("子任务")),
        TurnFinishedEvent(agent_id="root", turn_id="turn-1", finish_reason="stop"),
    ]


def first_user_message_text(log: FileSessionLog) -> str:
    """取出日志里第一条用户消息的文本（带类型收窄，供断言使用）。"""
    for event in log.all_events():
        if isinstance(event, UserMessageEvent):
            return event.message.text
    raise AssertionError("日志里没有用户消息事件")


def make_spec(tmp_path: Path) -> AgentSpec:
    return AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=tmp_path),
    )


class TestEquivalenceWithInMemoryLog:
    """施工单最核心的验收：两种实现行为等价，用参数化测试防漂移。"""

    @pytest.fixture(params=["memory", "file"])
    def log(self, request: pytest.FixtureRequest, tmp_path: Path) -> EventLog:
        if request.param == "memory":
            return InMemoryLog()
        return FileSessionLog(tmp_path / "events.jsonl")

    def test_append_returns_stamped_event_with_sequential_seq(self, log: EventLog) -> None:
        for expected_seq, event in enumerate(sample_events(), start=1):
            stamped = log.append(event)
            assert stamped.seq == expected_seq

    def test_caller_supplied_seq_is_always_overwritten(self, log: EventLog) -> None:
        stamped = log.append(UserMessageEvent(agent_id="root", seq=999, message=Message.user("x")))
        assert stamped.seq == 1

    def test_all_events_preserves_order(self, log: EventLog) -> None:
        for event in sample_events():
            log.append(event)
        events = log.all_events()
        assert len(events) == len(sample_events())
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert [type(e) for e in events] == [type(e) for e in sample_events()]

    def test_events_for_filters_by_agent(self, log: EventLog) -> None:
        for event in sample_events():
            log.append(event)
        assert len(log.events_for("root")) == 6
        assert len(log.events_for("child-1")) == 1
        assert log.events_for("unknown") == ()

    def test_projection_is_identical_between_implementations(self, log: EventLog) -> None:
        """两种实现必须投影出逐字段相同的 ModelRequest（防漂移的关键断言）。"""
        for event in sample_events():
            log.append(event)
        request = DefaultContextAssembler().assemble(log, "root", make_spec(Path(".")), ())
        # root 的可投影事件：user / assistant(工具调用) / tool 结果 / assistant(回答)
        assert [m.role for m in request.messages] == ["user", "assistant", "tool", "assistant"]
        assert request.messages[1].reasoning == "先读文件"
        assert request.messages[1].tool_calls[0].name == "read_file"
        assert request.messages[2].tool_results[0].content == "x = 1"
        assert request.cache_key == "root"


class TestFileFormat:
    def test_header_is_first_line_and_ignored_by_readers(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        log = FileSessionLog(path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("hi")))
        log.close()

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        header = json.loads(lines[0])
        assert header["__meteor__"] == LOG_HEADER_MARKER
        assert header["version"] == LOG_FORMAT_VERSION
        assert "created" in header
        assert len(lines) == 2

        reopened = FileSessionLog(path)
        assert len(reopened.all_events()) == 1
        assert reopened.all_events()[0].seq == 1
        reopened.close()

    def test_each_event_is_one_json_line(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            for event in sample_events():
                log.append(event)

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1 + len(sample_events())
        for line in lines:
            assert isinstance(json.loads(line), dict)

    def test_non_ascii_is_not_escaped(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("中文内容")))

        assert "中文内容" in path.read_text(encoding="utf-8")

    def test_version_mismatch_raises_clear_error(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        path.write_text(
            json.dumps({"__meteor__": LOG_HEADER_MARKER, "version": 99, "created": utc_now()})
            + "\n",
            encoding="utf-8",
        )
        with pytest.raises(LogFormatError) as exc_info:
            FileSessionLog(path)
        assert "99" in str(exc_info.value)
        assert str(LOG_FORMAT_VERSION) in str(exc_info.value)

    def test_missing_header_raises_clear_error(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        path.write_text('{"type": "user_message"}\n', encoding="utf-8")
        with pytest.raises(LogFormatError, match="日志头"):
            FileSessionLog(path)

    def test_create_false_on_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            FileSessionLog(tmp_path / "nope.jsonl", create=False)

    def test_append_after_close_raises(self, tmp_path: Path) -> None:
        log = FileSessionLog(tmp_path / "events.jsonl")
        log.close()
        log.close()  # 重复关闭安全
        with pytest.raises(SessionLogError, match="已关闭"):
            log.append(UserMessageEvent(agent_id="root", message=Message.user("x")))


class TestSeqContinuation:
    def test_reopen_continues_seq(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))
            log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))

        with FileSessionLog(path) as reopened:
            assert [e.seq for e in reopened.all_events()] == [1, 2]
            stamped = reopened.append(UserMessageEvent(agent_id="root", message=Message.user("三")))
            assert stamped.seq == 3
            assert [e.seq for e in reopened.all_events()] == [1, 2, 3]

        with FileSessionLog(path) as third:
            assert [e.seq for e in third.all_events()] == [1, 2, 3]

    def test_events_survive_multiple_reopens_unchanged(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        original: list[Any] = []
        with FileSessionLog(path) as log:
            for event in sample_events():
                original.append(log.append(event))

        for _ in range(3):
            with FileSessionLog(path) as reopened:
                assert reopened.all_events() == tuple(original)


class TestTailRepair:
    """崩溃留下的尾部残行分两种，必须区别对待。"""

    def test_incomplete_tail_line_is_dropped_with_warning(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("完整")))

        # 模拟写到一半被杀
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_message", "agent_id": "root", "se')

        log = FileSessionLog(path)
        assert len(log.all_events()) == 1
        assert first_user_message_text(log) == "完整"
        assert len(log.warnings) == 1
        assert "尾部半行" in log.warnings[0]

        # 关键：修复后仍能正常追加，且新行是完整 JSON
        stamped = log.append(UserMessageEvent(agent_id="root", message=Message.user("新事件")))
        assert stamped.seq == 2
        log.close()

        with FileSessionLog(path) as reopened:
            assert len(reopened.all_events()) == 2

    def test_complete_tail_line_missing_newline_is_kept(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("完整")))

        # 模拟写完内容、崩溃在换行之前：这是真实事件，不能丢
        content = path.read_text(encoding="utf-8")
        path.write_text(content.rstrip("\n"), encoding="utf-8")

        log = FileSessionLog(path)
        assert len(log.all_events()) == 1
        assert first_user_message_text(log) == "完整"
        assert any("补上换行" in w for w in log.warnings)
        log.close()

    def test_tail_half_line_does_not_corrupt_next_append(self, tmp_path: Path) -> None:
        """不修复的话，下一行会接在半行后面变成垃圾，进而被误判成中间行损坏。"""
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))

        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "user_mess')

        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 3  # 头 + 两条完整事件
        for line in lines:
            json.loads(line)  # 每行都必须能解析


class TestCorruptionInMiddle:
    def test_middle_line_corruption_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))
            log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))
            log.append(UserMessageEvent(agent_id="root", message=Message.user("三")))

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        lines[2] = '{"type": "user_message", "agent_id": "root", "seq": 2, "message": {"role":'
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with pytest.raises(LogCorruptedError) as exc_info:
            FileSessionLog(path)
        assert "第 3 行" in str(exc_info.value)

    def test_middle_line_with_invalid_event_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))
            log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        lines[2] = json.dumps({"type": "text_delta", "agent_id": "root", "seq": 2, "text": "x"})
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with pytest.raises(LogCorruptedError) as exc_info:
            FileSessionLog(path)
        assert "第 3 行" in str(exc_info.value)
        assert "text_delta" in str(exc_info.value)

    def test_blank_lines_are_skipped(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))
            log.append(UserMessageEvent(agent_id="root", message=Message.user("二")))

        content = path.read_text(encoding="utf-8")
        path.write_text(content.replace("\n", "\n\n"), encoding="utf-8")

        with FileSessionLog(path) as reopened:
            assert len(reopened.all_events()) == 2


class TestConcurrency:
    def test_concurrent_appends_produce_complete_unique_lines(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        count = 40
        barrier = threading.Barrier(8)

        def worker(log: FileSessionLog, index: int) -> int:
            barrier.wait(timeout=5)
            return log.append(
                UserMessageEvent(agent_id="root", message=Message.user(f"msg-{index}"))
            ).seq

        with FileSessionLog(path) as log:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(worker, log, i) for i in range(count)]
                seqs = [f.result() for f in futures]

        assert sorted(seqs) == list(range(1, count + 1))

        lines = path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1 + count
        for line in lines:
            assert isinstance(json.loads(line), dict)

        with FileSessionLog(path) as reopened:
            assert [e.seq for e in reopened.all_events()] == list(range(1, count + 1))
            texts = {
                e.message.text for e in reopened.all_events() if isinstance(e, UserMessageEvent)
            }
            assert texts == {f"msg-{i}" for i in range(count)}


class TestTurnBoundarySync:
    def test_turn_finished_triggers_fsync_without_breaking_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """turn 边界才 fsync；普通事件只 flush（磁盘同步很贵）。"""
        calls: list[int] = []
        real_fsync = os.fsync
        def spy(fd: int) -> None:
            calls.append(fd)
            real_fsync(fd)

        monkeypatch.setattr("meteor.context.log.os.fsync", spy)

        with FileSessionLog(tmp_path / "events.jsonl") as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("普通事件")))
            before = len(calls)
            log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))

        # 头部写入 1 次 + turn 边界 1 次；中间那条普通事件不触发
        assert len(calls) == before + 1
        assert before == 1


class TestIntegrationWithAgentLoop:
    async def test_full_turn_persists_and_reopens_identically(self, tmp_path: Path) -> None:
        """真实跑一轮循环 → 落盘 → 新日志对象读回 → 事件逐条相等。"""
        from meteor.agent import AgentHandle, run_agent
        from meteor.model import ChatCompletionsProvider
        from meteor.testing.fake_model import FakeModel
        from meteor.testing.script import parse_replies
        from meteor.tools import create_builtin_registry

        (tmp_path / "notes.md").write_text("牛奶\n鸡蛋\n", encoding="utf-8")
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {"path": "notes.md"}}
                    ]
                },
                {"text": "读完了。"},
            ]
        )
        path = tmp_path / "events.jsonl"

        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                log = FileSessionLog(path)
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(
                        name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path)
                    ),
                    model=provider,
                    tools=create_builtin_registry(),
                    log=log,
                )
                agent.add_user_message("读 notes.md")
                result = await run_agent(agent)
                original = log.all_events()
                log.close()

        assert result.text == "读完了。"

        with FileSessionLog(path) as reopened:
            assert reopened.all_events() == original
            assert len(reopened) == len(original)


class TestReadEventsReadonlySemantics:
    def test_corrupted_last_line_with_newline_raises(self, tmp_path: Path) -> None:
        """带换行符的损坏末行说明已经写完却内容损坏，不能当成崩溃半行悄悄跳过。"""
        from meteor.context import read_events_readonly

        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("一")))

        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "text_delta", "agent_id": "root", "seq": 2, "text": "x"}\n')

        with pytest.raises(LogCorruptedError):
            read_events_readonly(path)

    def test_unterminated_invalid_utf8_tail_is_skipped_without_touching_file(
        self, tmp_path: Path
    ) -> None:
        """写多字节 UTF-8 到一半被杀（无末尾换行）：只读跳过并告警，原文件一字不动。"""
        from meteor.context import read_events_readonly

        path = tmp_path / "events.jsonl"
        with FileSessionLog(path) as log:
            log.append(UserMessageEvent(agent_id="root", message=Message.user("中文")))

        with path.open("ab") as fh:
            fh.write(b'{"type": "user_message", "text": "\xe4\xb8')
        before = path.read_bytes()

        events, warnings = read_events_readonly(path)
        assert len(events) == 1
        assert any("尾部残行" in w for w in warnings)
        assert path.read_bytes() == before
