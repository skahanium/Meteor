"""M4-5 活锁检测的**端到端**验证：真实循环 + 真实 read_file + 真实装配器。

`test_livelock_detection.py` 用手搓日志验证判定逻辑；这里跑真实的 ``run_agent``
与真实的 ``read_file``，让"压缩 → 丢文件 → 模型重读 → 又压缩"的循环真的发生，
再断言它**停下来**——这是最高验收标准 2 的硬证据（2612.29384 实测有一次
发了 1.32 亿输入 token 却没有结果）。

**场景为什么要这么造**：买断费是"被扫内容**之后**所有内容"的重算成本。
若每条内容一样大、对话匀速增长，租金/买断比值恒定在 1:10 附近，**永远**达不到
买断价——清扫不发生，活锁也就无从发生（实测过：反复读同一个大文件 12 次，
标记 12 条、清扫 0 次）。真实活锁的前提是"早期一大块死内容 + 之后小步增量"，
所以这里先读两次大文件，再跑十几步小读取。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.livelock import is_paused
from meteor.context.recovery import validate_log
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    HarnessMessageEvent,
    ToolResultEvent,
)

#: 一大块内容（估算约 900 token）——早期读入、之后被取代。
BIG_FILE_LINES = 6000
#: 清扫后再重读几次大文件——模型"忘了内容"的样子。
REREAD_TIMES = 3


def _agent(tmp_path: Path, provider: ChatCompletionsProvider) -> AgentHandle:
    return AgentHandle(
        id="root",
        spec=AgentSpec(
            name="root",
            model="fake-model",
            boundary=Boundary(workspace=tmp_path),
            budget=Budget(max_steps=60),
        ),
        model=provider,
        tools=create_builtin_registry(),
        assembler=CompactingAssembler(
            inner=DefaultContextAssembler(), trigger="lazy_sweep"
        ),
    )


def _read(call_id: str, name: str) -> dict[str, Any]:
    return {"tool_calls": [{"id": call_id, "name": "read_file", "arguments": {"path": name}}]}


def _livelock_script() -> list[dict[str, Any]]:
    """先读两次大文件（第一次成为死内容），再跑小步增量，最后又重读大文件。"""
    replies: list[dict[str, Any]] = [_read("a1", "a.py"), _read("a2", "a.py")]
    replies += [_read(f"b{index}", "b.py") for index in range(12)]
    replies += [_read(f"a-reread-{index}", "a.py") for index in range(REREAD_TIMES)]
    replies.append({"text": "读完了。"})
    return replies


def _workspace(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("value = 1\n" * BIG_FILE_LINES, encoding="utf-8")
    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")


async def _run(tmp_path: Path, replies: list[dict[str, Any]]) -> tuple[AgentHandle, Any]:
    _workspace(tmp_path)
    with FakeModel(parse_replies(replies)) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            agent = _agent(tmp_path, provider)
            agent.add_user_message("反复读文件")
            result = await run_agent(agent)
            requests = [capture.request for capture in fake.captures]
    return agent, (result, requests)


class TestLivelockDoesNotDivergeEndToEnd:
    async def test_read_sweep_reread_stops(self, tmp_path: Path) -> None:
        """真实循环里的活锁：压缩清掉大文件 → 模型重读 → 必须停下来。

        断言：出现暂停标记、清扫次数有上限、循环按预算收尾而不是撞步数上限。
        """
        agent, (result, _requests) = await _run(tmp_path, _livelock_script())

        events = agent.log.all_events()
        sweeps = [e for e in events if isinstance(e, CompactionSummaryEvent)]
        pauses = [e for e in events if isinstance(e, CompactionPausedEvent)]
        notices = [
            e
            for e in events
            if isinstance(e, HarnessMessageEvent) and "重读了被清理掉的文件" in e.message.text
        ]

        assert sweeps, "这个场景应触发清扫（否则活锁无从发生）"
        assert pauses, "压缩后重读同一路径必须命中活锁并暂停"
        assert notices, "命中后必须给模型发提示（第三个声音）"
        assert len(sweeps) <= 2, f"清扫发生了 {len(sweeps)} 次——活锁在发散"
        assert result.steps < 60, "循环应在预算内收尾，而不是撞步数上限"
        assert validate_log(events) == [], "活锁处理不得破坏日志不变量"

    async def test_pause_actually_stops_further_sweeps(self, tmp_path: Path) -> None:
        """暂停是真的：命中之后模型再重读多少次，都不再有新清扫。"""
        agent, _ = await _run(tmp_path, _livelock_script())

        events = agent.log.all_events()
        sweeps = [e for e in events if isinstance(e, CompactionSummaryEvent)]
        pauses = [e for e in events if isinstance(e, CompactionPausedEvent)]
        assert pauses, "前提：必须命中活锁"
        first_pause_seq = min(p.seq for p in pauses)
        later_sweeps = [s for s in sweeps if s.seq > first_pause_seq]
        assert later_sweeps == [], "暂停期间不得再清扫"

    async def test_notice_and_summary_reach_the_model(self, tmp_path: Path) -> None:
        """提示与压缩摘要真的进了请求：被抓包证明模型看到了。"""
        _agent_handle, (_result, requests) = await _run(tmp_path, _livelock_script())

        dumped = repr(requests)
        assert "重读了被清理掉的文件" in dumped, "提示必须真的进到发给模型的请求里"
        assert "上下文已压缩" in dumped, "压缩摘要必须让模型知道"

    async def test_normal_edit_then_reread_is_not_flagged(self, tmp_path: Path) -> None:
        """正常"改完再读一遍"（没有任何压缩）：不误报。"""
        replies: list[dict[str, Any]] = [
            {
                "tool_calls": [
                    {
                        "id": "w1",
                        "name": "write_file",
                        "arguments": {"path": "b.py", "content": "value = 2\n"},
                    }
                ]
            },
            _read("r1", "b.py"),
            {"text": "改完读过了。"},
        ]
        agent, _ = await _run(tmp_path, replies)

        events = agent.log.all_events()
        assert [e for e in events if isinstance(e, CompactionPausedEvent)] == []
        assert not is_paused(tuple(e for e in events if e.agent_id == "root"))

    async def test_swept_content_stays_in_the_log(self, tmp_path: Path) -> None:
        """压缩不删历史：被扫的工具结果仍在日志里（可逆到日志）。"""
        agent, _ = await _run(tmp_path, _livelock_script())

        events = agent.log.all_events()
        results = {e.seq: e for e in events if isinstance(e, ToolResultEvent)}
        swept = [e for e in events if isinstance(e, CompactionSummaryEvent)]
        assert swept, "前提：必须发生过清扫"
        for sweep in swept:
            for seq in sweep.swept_seqs:
                if seq in results:
                    assert results[seq].result.content, "被扫的原始事件必须完好留在日志里"

    async def test_uniform_growth_never_sweeps(self, tmp_path: Path) -> None:
        """对照：匀速增长时清扫永不触发——买断价随对话一起涨，租金追不上。

        这不是缺陷而是 ADR-0014 公式的推论，如实测出并写进测试：
        它说明"什么时候扫"真的由账算决定，而不是由长度阈值决定。
        """
        (tmp_path / "a.py").write_text("value = 1\n" * 2000, encoding="utf-8")
        replies = [_read(f"c{index}", "a.py") for index in range(12)] + [{"text": "读完了。"}]
        with FakeModel(parse_replies(replies)) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _agent(tmp_path, provider)
                agent.add_user_message("反复读同一个文件")
                await run_agent(agent)

        events = agent.log.all_events()
        assert [e for e in events if isinstance(e, CompactionSummaryEvent)] == []
        assert [e for e in events if isinstance(e, CompactionPausedEvent)] == []
