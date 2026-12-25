"""M5-6 预算接线：配置/CLI/会话全链路、真实循环端到端、连续截断熔断与恢复/分叉回归。"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.budget import (
    DEFAULT_TRUNCATION_THRESHOLD,
    BudgetStop,
    PriceTable,
    check_stop,
    check_stop_detail,
    count_consecutive_truncations,
    finish_budget_stop,
    project_budget,
)
from meteor.app.cli import async_main, build_parser, create_agent
from meteor.app.session_wiring import fork_session, resume_session, start_new_session
from meteor.cancel import CancelToken
from meteor.config import Config, load_config
from meteor.context.fork import ForkPoint
from meteor.context.log import InMemoryLog
from meteor.context.recovery import validate_log
from meteor.model import ChatCompletionsProvider
from meteor.session import list_sessions
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    BudgetExhaustedEvent,
    Message,
    ModelRequest,
    ModelStreamEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
    UserMessageEvent,
)


def _json_lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _argv(tmp_path: Path, fake: FakeModel, *extra: str) -> list[str]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    state = tmp_path / "state"
    return [
        "-p",
        "任务",
        "--json",
        "--base-url",
        fake.base_url,
        "--workspace",
        str(ws),
        "--state-dir",
        str(state),
        *extra,
    ]


def _empty_toml(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    return path


def _make_agent(
    tmp_path: Path,
    provider: ChatCompletionsProvider,
    *,
    budget: Budget | None = None,
    prices: PriceTable | None = None,
) -> AgentHandle:
    spec = AgentSpec(
        name="root",
        model="deepseek-chat",
        boundary=Boundary(workspace=tmp_path),
        budget=budget if budget is not None else Budget(),
    )
    return AgentHandle(
        id="root",
        spec=spec,
        model=provider,
        tools=create_builtin_registry(),
        prices=prices,
    )


class _MinimalAgent:
    """满足 ``check_stop_detail`` 协议的最小智能体（不依赖真实 AgentHandle 的模型/工具）。"""

    id = "root"
    parent_id: str | None = None

    def __init__(self, log: InMemoryLog, spec: AgentSpec) -> None:
        self._log = log
        self.spec = spec

    @property
    def log(self) -> InMemoryLog:
        return self._log

    def record(self, event: Any) -> Any:
        return self._log.append(event)


def _usage(prompt: int, completion: int, *, cached: int = 0, creation: int = 0) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "prompt_tokens_details": {"cached_tokens": cached},
        "cache_creation_input_tokens": creation,
    }


# 2.0 元 / 百万输入，0.5 元 / 百万缓存读取，2.5 元 / 百万缓存创建，8.0 元 / 百万输出
PRICES = PriceTable(
    input_per_million=2.0,
    cached_per_million=0.5,
    cache_creation_per_million=2.5,
    output_per_million=8.0,
)
# 单步成本：plain=200k*2 + cached=600k*0.5 + creation=200k*2.5 + out=100k*8 = 2.0 元
COST_USAGE = _usage(1_000_000, 100_000, cached=600_000, creation=200_000)
# 单步成本 1.0 元（用于跨轮累计测试：两轮合计 2.0 >= 1.5）
HALF_COST_USAGE = _usage(500_000, 50_000, cached=300_000, creation=100_000)


class TestConfigBudgetAndPricing:
    def test_defaults_are_disabled(self, tmp_path: Path) -> None:
        cfg = load_config(env={}, config_path=_empty_toml(tmp_path))
        assert cfg.max_tokens is None
        assert cfg.max_cost is None
        assert cfg.pricing == PriceTable()
        assert cfg.pricing.is_complete is False

    def test_toml_parses_budget_and_pricing_per_million(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "max_tokens = 500",
                    "max_cost = 0.75",
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cfg = load_config(env={}, config_path=cfg_path)
        assert cfg.max_tokens == 500
        assert cfg.max_cost == 0.75
        assert cfg.pricing == PRICES
        assert cfg.pricing.is_complete is True

    def test_env_and_cli_precedence(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "max_tokens = 500",
                    "max_cost = 0.75",
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        env_cfg = load_config(
            env={"METEOR_MAX_TOKENS": "300", "METEOR_MAX_COST": "0.5"},
            config_path=cfg_path,
        )
        assert env_cfg.max_tokens == 300
        assert env_cfg.max_cost == 0.5

        cli_cfg = load_config(
            overrides={"max_tokens": 100, "max_cost": 0.25},
            env={"METEOR_MAX_TOKENS": "300", "METEOR_MAX_COST": "0.5"},
            config_path=cfg_path,
        )
        assert cli_cfg.max_tokens == 100
        assert cli_cfg.max_cost == 0.25

    def test_prompt_cache_miss_is_not_mapped_to_cache_creation(self) -> None:
        """M5-5 口径：DeepSeek miss 是未命中（在 uncached 里），不是缓存创建。"""
        from meteor.model.chat_completions import parse_usage

        usage = parse_usage(
            {
                "prompt_tokens": 300,
                "completion_tokens": 40,
                "prompt_cache_hit_tokens": 240,
                "prompt_cache_miss_tokens": 60,
            }
        )
        assert usage.cached_tokens == 240
        assert usage.uncached_tokens == 60
        assert usage.cache_creation_tokens == 0

    def test_validation_errors(self, tmp_path: Path) -> None:
        empty = _empty_toml(tmp_path)
        for overrides, match in [
            ({"max_tokens": 0}, "max_tokens"),
            ({"max_tokens": -5}, "max_tokens"),
            ({"max_tokens": "abc"}, "max_tokens"),
            ({"max_cost": 0}, "max_cost"),
            ({"max_cost": -1}, "max_cost"),
            ({"max_tokens": True}, "max_tokens"),
            ({"max_cost": float("nan")}, "max_cost"),
        ]:
            with pytest.raises(ValueError, match=match):
                load_config(overrides=overrides, env={}, config_path=empty)

    def test_max_cost_without_complete_pricing_is_inactive(self, tmp_path: Path) -> None:
        """缺省不启用成本上限：无价目表时 max_cost 可以加载，但 cost_of 为 None、不触发。"""
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text("max_cost = 1.5\n[pricing]\ninput = 2.0\n", encoding="utf-8")
        cfg = load_config(env={}, config_path=cfg_path)
        assert cfg.max_cost == 1.5
        assert cfg.pricing.is_complete is False

        cfg_path.write_text(
            "\n".join(
                [
                    "max_cost = 1.5",
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        complete = load_config(env={}, config_path=cfg_path)
        assert complete.max_cost == 1.5
        assert complete.pricing.is_complete is True

    def test_pricing_validation_errors(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.toml"
        for body, match in [
            ("[pricing]\ninput = -1\n", "pricing.input"),
            ("[pricing]\noutput = \"8\"\n", "pricing.output"),
            ("[pricing]\nfoo = 1\n", "未知字段"),
            ("pricing = \"x\"\n", "pricing"),
            ("[pricing]\ncached = true\n", "pricing.cached"),
        ]:
            cfg_path.write_text(body, encoding="utf-8")
            with pytest.raises(ValueError, match=match):
                load_config(env={}, config_path=cfg_path)

    def test_partial_pricing_loads_but_is_incomplete(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text("[pricing]\ninput = 2.0\n", encoding="utf-8")
        cfg = load_config(env={}, config_path=cfg_path)
        assert cfg.pricing.input_per_million == 2.0
        assert cfg.pricing.cached_per_million is None
        assert cfg.pricing.is_complete is False

    def test_parser_recognizes_budget_flags(self) -> None:
        args = build_parser().parse_args(["--max-tokens", "500", "--max-cost", "1.25"])
        assert args.max_tokens == 500
        assert args.max_cost == 1.25

    def test_create_agent_carries_budget_and_pricing(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        cfg = Config(
            workspace=ws,
            max_steps=7,
            max_tokens=500,
            max_cost=1.25,
            pricing=PRICES,
        )
        agent = create_agent(cfg, _NullProvider())
        assert agent.spec.budget == Budget(max_steps=7, max_tokens=500, max_cost=1.25)
        assert agent.prices == PRICES


class _NullProvider:
    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        _ = (request, cancel)
        raise AssertionError("不应调用模型")
        yield  # pragma: no cover  # pyright: ignore[reportUnreachable]


class TestLoopBudgetEndToEnd:
    async def test_max_steps_stops_after_last_step_and_preserves_text(
        self, tmp_path: Path
    ) -> None:
        """max_steps 保持每轮：最后一步的工具照常执行，回到轮首停止并保留文本。"""
        script = parse_replies(
            [
                {
                    "text": "我先执行一步工具",
                    "tool_calls": [
                        {"id": "c1", "name": "bash", "arguments": {"command": "echo ok"}}
                    ],
                    "usage": _usage(10, 5),
                },
                {"text": "不应执行到这一步"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, budget=Budget(max_steps=1))
                agent.add_user_message("一直跑")
                result = await run_agent(agent)
            assert len(fake.captures) == 1

        assert result.steps == 1
        assert result.finish_reason == "max_steps"
        assert result.text == "我先执行一步工具", "预算停止也要保留已产出的文本"
        assert result.cancelled is False
        events = agent.log.events_for("root")
        exhausted = [e for e in events if isinstance(e, BudgetExhaustedEvent)]
        assert len(exhausted) == 1
        assert (exhausted[0].limit, exhausted[0].used, exhausted[0].limit_value) == (
            "max_steps",
            1,
            1,
        )
        finished = [e for e in events if isinstance(e, TurnFinishedEvent)]
        assert finished[-1].finish_reason == "max_steps"
        assert validate_log(agent.log.all_events()) == []

    async def test_max_tokens_is_session_cumulative_across_turns(
        self, tmp_path: Path
    ) -> None:
        """max_tokens 改会话累计：上一轮用量计入，本轮跨过上限立即停止。"""
        script = parse_replies(
            [
                {"text": "第一轮回答", "usage": _usage(40, 20)},
                {
                    "text": "第二轮产出的文字",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "name": "bash",
                            "arguments": {"command": "touch should_not_exist.txt"},
                        }
                    ],
                    "usage": _usage(40, 10),
                },
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(
                    tmp_path, provider, budget=Budget(max_steps=10, max_tokens=100)
                )
                agent.add_user_message("第一问")
                first = await run_agent(agent)
                assert first.finish_reason == "stop"
                assert first.usage.total_tokens == 60

                agent.add_user_message("第二问")
                second = await run_agent(agent)
            assert len(fake.captures) == 2

        assert second.steps == 1
        assert second.finish_reason == "max_tokens"
        assert second.text == "第二轮产出的文字", "预算触顶保留已产出文本"
        assert second.usage.total_tokens == 50, "本轮 usage 不含上一轮"
        assert not (tmp_path / "should_not_exist.txt").exists(), "超限后待执行工具绝不执行"

        events = agent.log.events_for("root")
        exhausted = [e for e in events if isinstance(e, BudgetExhaustedEvent)]
        assert len(exhausted) == 1
        assert (exhausted[0].limit, exhausted[0].used, exhausted[0].limit_value) == (
            "max_tokens",
            110,
            100,
        )
        # 待执行工具按原序配对一条错误结果，零悬空 tool_call_id。
        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [e.result.tool_call_id for e in tool_results] == ["c2"]
        assert tool_results[0].result.is_error is True
        assert "预算耗尽" in tool_results[0].result.content
        assert validate_log(agent.log.all_events()) == []

    async def test_max_tokens_stops_immediately_when_single_step_exceeds(
        self, tmp_path: Path
    ) -> None:
        """不再等下一轮才发现的滞后：一步就超出也在本轮立即停止。"""
        script = parse_replies(
            [
                {"text": "这一步已经超了", "usage": _usage(80, 30)},
                {"text": "不应执行到这一步"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(
                    tmp_path, provider, budget=Budget(max_steps=10, max_tokens=100)
                )
                agent.add_user_message("问")
                result = await run_agent(agent)
            assert len(fake.captures) == 1

        assert result.steps == 1
        assert result.finish_reason == "max_tokens"
        assert result.text == "这一步已经超了"

    async def test_max_cost_is_session_cumulative_with_price_table(
        self, tmp_path: Path
    ) -> None:
        """max_cost 按缓存拆分计价并跨轮累计（两轮各 1.0 元，上限 1.5 元）。"""
        script = parse_replies(
            [
                {"text": "第一轮", "usage": HALF_COST_USAGE},
                {"text": "第二轮超预算前的话", "usage": HALF_COST_USAGE},
                {"text": "不应执行到这一步"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(
                    tmp_path,
                    provider,
                    budget=Budget(max_steps=10, max_cost=1.5),
                    prices=PRICES,
                )
                agent.add_user_message("第一问")
                first = await run_agent(agent)
                assert first.finish_reason == "stop"
                assert first.steps == 1

                agent.add_user_message("第二问")
                second = await run_agent(agent)
            assert len(fake.captures) == 2

        assert second.steps == 1
        assert second.finish_reason == "max_cost"
        assert second.text == "第二轮超预算前的话"
        events = agent.log.events_for("root")
        exhausted = [e for e in events if isinstance(e, BudgetExhaustedEvent)]
        assert len(exhausted) == 1
        # 成本按「分」记整数：2.0 元 = 200 分，1.5 元 = 150 分
        assert (exhausted[0].limit, exhausted[0].used, exhausted[0].limit_value) == (
            "max_cost",
            200,
            150,
        )
        assert validate_log(agent.log.all_events()) == []

    async def test_max_cost_without_price_table_is_inactive(self, tmp_path: Path) -> None:
        """无价目表（或缺价项）时 max_cost 不生效，不硬算钱。"""
        script = parse_replies([{"text": "没配价目表", "usage": COST_USAGE}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(
                    tmp_path,
                    provider,
                    budget=Budget(max_steps=10, max_cost=0.0001),
                    prices=None,
                )
                agent.add_user_message("问")
                result = await run_agent(agent)

        assert result.finish_reason == "stop"
        assert result.text == "没配价目表"
        assert not any(
            isinstance(e, BudgetExhaustedEvent) for e in agent.log.events_for("root")
        )

    async def test_consecutive_truncations_trip_breaker_after_three(
        self, tmp_path: Path
    ) -> None:
        """连续 3 次 length 后熔断：finish_reason=consecutive_truncations，零悬空配对。"""
        assert DEFAULT_TRUNCATION_THRESHOLD == 3
        script = parse_replies(
            [
                {
                    "text": "截断一",
                    "tool_calls": [
                        {"id": "t1", "name": "bash", "arguments": {"command": "echo 1"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断二",
                    "tool_calls": [
                        {"id": "t2", "name": "bash", "arguments": {"command": "echo 2"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断三",
                    "tool_calls": [
                        {"id": "t3", "name": "bash", "arguments": {"command": "echo 3"}}
                    ],
                    "finish_reason": "length",
                },
                {"text": "不应执行到这一步"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(
                    tmp_path, provider, budget=Budget(max_steps=10, max_tokens=None)
                )
                agent.add_user_message("一直截断")
                result = await run_agent(agent)
            assert len(fake.captures) == 3

        assert result.steps == 3
        assert result.finish_reason == "consecutive_truncations"
        assert result.text == "截断三"
        events = agent.log.events_for("root")
        exhausted = [e for e in events if isinstance(e, BudgetExhaustedEvent)]
        assert len(exhausted) == 1
        assert (exhausted[0].limit, exhausted[0].used, exhausted[0].limit_value) == (
            "consecutive_truncations",
            3,
            3,
        )
        # 前两次记截断错误、第三次预算停止记预算耗尽错误；全部配对且从未执行。
        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert [e.result.tool_call_id for e in tool_results] == ["t1", "t2", "t3"]
        assert all(e.result.is_error for e in tool_results)
        assert validate_log(agent.log.all_events()) == []

    async def test_middle_success_resets_truncation_streak(
        self, tmp_path: Path
    ) -> None:
        """中间成功一次即清零连续计数（从日志纯函数算，不存循环状态）。"""
        script = parse_replies(
            [
                {
                    "text": "截断一",
                    "tool_calls": [
                        {"id": "t1", "name": "bash", "arguments": {"command": "echo 1"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断二",
                    "tool_calls": [
                        {"id": "t2", "name": "bash", "arguments": {"command": "echo 2"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "tool_calls": [
                        {"id": "c3", "name": "bash", "arguments": {"command": "echo 3"}}
                    ],
                },
                {
                    "text": "截断四",
                    "tool_calls": [
                        {"id": "t4", "name": "bash", "arguments": {"command": "echo 4"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断五",
                    "tool_calls": [
                        {"id": "t5", "name": "bash", "arguments": {"command": "echo 5"}}
                    ],
                    "finish_reason": "length",
                },
                {"text": "恢复正常"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, budget=Budget(max_steps=20))
                agent.add_user_message("别熔断")
                result = await run_agent(agent)
            assert len(fake.captures) == 6

        assert result.steps == 6
        assert result.finish_reason == "stop"
        assert result.text == "恢复正常"
        assert not any(
            isinstance(e, BudgetExhaustedEvent) for e in agent.log.events_for("root")
        )
        assert count_consecutive_truncations(agent.log.events_for("root")) == 0
        assert validate_log(agent.log.all_events()) == []

    async def test_new_turn_starts_with_fresh_truncation_count(
        self, tmp_path: Path
    ) -> None:
        """上一轮熔断后，新的一轮重新计数，不会永久卡死。"""
        script = parse_replies(
            [
                {
                    "text": "截断一",
                    "tool_calls": [
                        {"id": "t1", "name": "bash", "arguments": {"command": "echo 1"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断二",
                    "tool_calls": [
                        {"id": "t2", "name": "bash", "arguments": {"command": "echo 2"}}
                    ],
                    "finish_reason": "length",
                },
                {
                    "text": "截断三",
                    "tool_calls": [
                        {"id": "t3", "name": "bash", "arguments": {"command": "echo 3"}}
                    ],
                    "finish_reason": "length",
                },
                {"text": "新一轮正常回答"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, budget=Budget(max_steps=10))
                agent.add_user_message("第一轮")
                first = await run_agent(agent)
                assert first.finish_reason == "consecutive_truncations"

                agent.add_user_message("第二轮")
                second = await run_agent(agent)

        assert second.finish_reason == "stop"
        assert second.text == "新一轮正常回答"
        assert second.steps == 1
        assert validate_log(agent.log.all_events()) == []


class TestCheckStopUnit:
    def test_check_stop_returns_limit_string(self) -> None:
        log = InMemoryLog()
        spec = AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=Path(".")),
            budget=Budget(max_steps=5, max_tokens=100),
        )

        agent = _MinimalAgent(log, spec)
        assert check_stop(agent, 0, Usage(), log, None) is None
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("答"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
            )
        )
        assert check_stop(agent, 1, Usage(), log, None) == "max_tokens"

    def test_check_stop_detail_adds_only_unrecorded_turn_delta(self) -> None:
        """调用方传入尚未落账的本轮用量时，只把差额加进会话账本（不把会话总量当本轮）。"""
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("上一轮答"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=40, completion_tokens=20, total_tokens=60),
            )
        )
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t2"))
        spec = AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=Path(".")),
            budget=Budget(max_steps=5, max_tokens=120),
        )

        agent = _MinimalAgent(log, spec)
        # 上一轮 60 + 本轮尚未落账的 60 = 120，达到上限应触发且 used 是会话总量 120
        stop = check_stop_detail(
            agent, 1, Usage(prompt_tokens=40, completion_tokens=20, total_tokens=60), log, None
        )
        assert stop is not None
        assert (stop.limit, stop.used, stop.limit_value) == ("max_tokens", 120, 120)

    def test_max_steps_does_not_trigger_when_final_step_answers(self) -> None:
        """max_steps 只在还需要下一步时触发：恰好用满最后一步并答完不算触顶。"""
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("答完"),
                finish_reason="stop",
            )
        )
        spec = AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=Path(".")),
            budget=Budget(max_steps=1),
        )

        agent = _MinimalAgent(log, spec)
        assert check_stop_detail(agent, 1, Usage(), log, None) is None

    def test_finish_budget_stop_without_turn_assistant_returns_empty_text(self) -> None:
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(TurnFinishedEvent(agent_id="root", turn_id="t1", finish_reason="stop"))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t2"))
        spec = AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=Path(".")),
            budget=Budget(max_steps=1),
        )

        agent = _MinimalAgent(log, spec)
        stop = BudgetStop(limit="max_steps", used=1, limit_value=1)
        assert finish_budget_stop(agent, stop) == ""
        assert any(isinstance(e, BudgetExhaustedEvent) for e in log.all_events())

    def test_ledger_projection_has_no_hidden_state(self) -> None:
        log = InMemoryLog()
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(UserMessageEvent(agent_id="root", message=Message.user("q")))
        log.append(
            AssistantMessageEvent(
                agent_id="root",
                message=Message.assistant("a"),
                finish_reason="stop",
                usage=Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
            )
        )
        first = project_budget(log, "root", prices=PRICES)
        second = project_budget(log, "root", prices=PRICES)
        assert first == second
        assert first.steps == 1
        assert first.cost is not None


class TestLoopHasNoBudgetLogic:
    def test_loop_externalizes_budget_check(self) -> None:
        source = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8")
        assert "_check_budget" not in source, "预算判定应已外提到 agent/budget.py"
        assert "check_stop_detail" in source
        assert len(source.splitlines()) <= 300
        assert len(source.splitlines()) < 291, "外提后 loop.py 应比 M5-5 前的 291 行更短"


class TestRestoreAndForkKeepBudgetConfig:
    def test_resume_and_fork_keep_budget_and_pricing(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        budget = Budget(max_steps=7, max_tokens=1234, max_cost=0.56)
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=ws),
                budget=budget,
            ),
            state_dir=state,
            pricing=PRICES,
        )
        info = startup.info
        assert startup.agent.spec.budget == budget
        assert startup.agent.prices == PRICES
        startup.close()

        restored = resume_session(
            info.session_id,
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            state_dir=state,
            max_steps=7,
            max_tokens=1234,
            max_cost=0.56,
            pricing=PRICES,
        )
        try:
            assert restored.agent.spec.budget == budget, "恢复不能丢预算配置"
            assert restored.agent.prices == PRICES, "恢复不能丢价目表"
        finally:
            restored.close()

        forked = fork_session(
            info,
            ForkPoint(),
            provider=_NullProvider(),
            tools=create_builtin_registry(),
            state_dir=state,
            max_steps=7,
            max_tokens=1234,
            max_cost=0.56,
            pricing=PRICES,
        )
        try:
            assert forked.agent.spec.budget == budget, "分叉不能丢预算配置"
            assert forked.agent.prices == PRICES, "分叉不能丢价目表"
        finally:
            forked.close()

    async def test_cli_resume_keeps_budget_and_pricing_from_config(
        self, tmp_path: Path
    ) -> None:
        """真实 CLI：首次会话后 --resume 仍保留价目表/预算，跨轮累计触顶并写事件。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "max_steps = 5",
                    "max_cost = 1.5",
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        first = parse_replies([{"text": "首轮", "usage": HALF_COST_USAGE}])
        with FakeModel(first) as fake:
            out = io.StringIO()
            code = await async_main(
                [
                    "-p",
                    "问1",
                    "--json",
                    "--config",
                    str(cfg_path),
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(state),
                ],
                stdout=out,
            )
        assert code == 0
        assert not any(e["type"] == "budget_exhausted" for e in _json_lines(out.getvalue()))

        second = parse_replies([{"text": "续轮超预算", "usage": HALF_COST_USAGE}])
        with FakeModel(second) as fake2:
            out2 = io.StringIO()
            code2 = await async_main(
                [
                    "-p",
                    "问2",
                    "--json",
                    "--resume",
                    "--config",
                    str(cfg_path),
                    "--base-url",
                    fake2.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(state),
                ],
                stdout=out2,
            )
        assert code2 == 0
        events = _json_lines(out2.getvalue())
        assert events[0]["type"] == "session_restored"
        exhausted = [e for e in events if e["type"] == "budget_exhausted"]
        assert len(exhausted) == 1
        assert exhausted[0]["limit"] == "max_cost"
        assert exhausted[0]["used"] == 200
        assert exhausted[0]["limit_value"] == 150
        turns = [e for e in events if e["type"] == "turn_finished"]
        assert turns[-1]["finish_reason"] == "max_cost"
        assert any(e["type"] == "text_delta" and e["text"] == "续轮超预算" for e in events)

    async def test_cli_fork_keeps_budget_and_pricing_from_config(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        state = tmp_path / "state"
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "max_steps = 5",
                    "max_cost = 1.5",
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        first = parse_replies([{"text": "首轮", "usage": _usage(10, 5)}])
        with FakeModel(first) as fake:
            code = await async_main(
                [
                    "-p",
                    "问1",
                    "--json",
                    "--config",
                    str(cfg_path),
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(state),
                ],
                stdout=io.StringIO(),
            )
        assert code == 0
        base_id = list_sessions(state_dir=state)[0].session_id

        forked = parse_replies([{"text": "分叉超预算", "usage": COST_USAGE}])
        with FakeModel(forked) as fake2:
            out2 = io.StringIO()
            code2 = await async_main(
                [
                    "-p",
                    "分支任务",
                    "--json",
                    "--fork-at",
                    "1",
                    "--session",
                    base_id,
                    "--config",
                    str(cfg_path),
                    "--base-url",
                    fake2.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(state),
                ],
                stdout=out2,
            )
        assert code2 == 0
        events = _json_lines(out2.getvalue())
        assert events[0]["type"] == "session_restored"
        assert events[0]["kind"] == "forked"
        exhausted = [e for e in events if e["type"] == "budget_exhausted"]
        assert len(exhausted) == 1
        assert exhausted[0]["limit"] == "max_cost"
        assert exhausted[0]["used"] == 200
        assert exhausted[0]["limit_value"] == 150


class TestCliBudgetFlags:
    async def test_cli_max_tokens_flag_triggers_budget_stop(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "CLI 限流", "usage": _usage(80, 30)}])
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [*_argv(tmp_path, fake, "--max-tokens", "100"), "--state-dir", str(tmp_path / "state")],
                stdout=out,
            )
        assert code == 0
        events = _json_lines(out.getvalue())
        exhausted = [e for e in events if e["type"] == "budget_exhausted"]
        assert len(exhausted) == 1
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "max_tokens",
            110,
            100,
        )
        turns = [e for e in events if e["type"] == "turn_finished"]
        assert turns[-1]["finish_reason"] == "max_tokens"

    async def test_cli_max_cost_flag_with_config_pricing(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "[pricing]",
                    "input = 2.0",
                    "cached = 0.5",
                    "cache_creation = 2.5",
                    "output = 8.0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        script = parse_replies([{"text": "成本超限", "usage": COST_USAGE}])
        out = io.StringIO()
        with FakeModel(script) as fake:
            code = await async_main(
                [
                    "-p",
                    "任务",
                    "--json",
                    "--config",
                    str(cfg_path),
                    "--max-cost",
                    "1.5",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(ws),
                    "--state-dir",
                    str(tmp_path / "state"),
                ],
                stdout=out,
            )
        assert code == 0
        events = _json_lines(out.getvalue())
        exhausted = [e for e in events if e["type"] == "budget_exhausted"]
        assert len(exhausted) == 1
        assert (exhausted[0]["limit"], exhausted[0]["used"], exhausted[0]["limit_value"]) == (
            "max_cost",
            200,
            150,
        )

    async def test_cli_invalid_budget_config_returns_exit_code_2(self, tmp_path: Path) -> None:
        err = io.StringIO()
        with FakeModel([]) as fake:
            code = await async_main(
                [
                    "-p",
                    "任务",
                    "--max-tokens",
                    "0",
                    "--base-url",
                    fake.base_url,
                    "--workspace",
                    str(tmp_path),
                    "--state-dir",
                    str(tmp_path / "state"),
                ],
                stdout=io.StringIO(),
                stderr=err,
            )
        assert code == 2
        assert "配置错误" in err.getvalue()
        assert "max_tokens" in err.getvalue()


class TestNoRegressionDefaultBehavior:
    async def test_max_steps_one_does_not_trigger_when_loop_finishes_in_one_step(
        self, tmp_path: Path
    ) -> None:
        script = parse_replies([{"text": "一步答完"}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, budget=Budget(max_steps=1))
                agent.add_user_message("问")
                result = await run_agent(agent)

        assert result.steps == 1
        assert result.finish_reason == "stop"
        assert result.text == "一步答完"
        assert not any(
            isinstance(e, BudgetExhaustedEvent) for e in agent.log.events_for("root")
        )

    async def test_default_budget_does_not_stop_normal_loop(self, tmp_path: Path) -> None:
        script = parse_replies([{"text": "普通回答", "usage": _usage(1000, 100)}])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider)
                agent.add_user_message("问")
                result = await run_agent(agent)

        assert result.finish_reason == "stop"
        assert result.text == "普通回答"
        assert not any(
            isinstance(e, BudgetExhaustedEvent) for e in agent.log.events_for("root")
        )

    async def test_max_steps_per_turn_resets_between_turns(self, tmp_path: Path) -> None:
        """max_steps 仍是每轮：上一轮用满步数不阻止下一轮。"""
        script = parse_replies(
            [
                {
                    "tool_calls": [
                        {"id": "c1", "name": "bash", "arguments": {"command": "echo 1"}}
                    ]
                },
                {"text": "第二轮正常回答"},
            ]
        )
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = _make_agent(tmp_path, provider, budget=Budget(max_steps=1))
                agent.add_user_message("第一问")
                first = await run_agent(agent)
                agent.add_user_message("第二问")
                second = await run_agent(agent)

        assert first.finish_reason == "max_steps"
        assert second.steps == 1
        assert second.finish_reason == "stop"
        assert second.text == "第二轮正常回答"
