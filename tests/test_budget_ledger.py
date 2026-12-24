"""M5-5 预算账本与价目表：纯函数、从日志重算、按缓存拆分计价。"""

from __future__ import annotations

import ast
import math
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent.budget import (
    DEFAULT_TRUNCATION_THRESHOLD,
    BudgetLedger,
    PriceTable,
    cost_of,
    count_consecutive_truncations,
    project_budget,
    stop_reason,
)
from meteor.context.log import InMemoryLog
from meteor.types import (
    AssistantMessageEvent,
    Budget,
    LogEvent,
    Message,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
    UserMessageEvent,
)


def _assistant(
    *,
    agent_id: str = "root",
    text: str = "",
    usage: Usage | None = None,
    finish_reason: str = "stop",
    tool_calls: tuple[ToolCallBlock, ...] = (),
) -> AssistantMessageEvent:
    return AssistantMessageEvent(
        agent_id=agent_id,
        message=Message.assistant(text, tool_calls=tool_calls),
        finish_reason=finish_reason,
        usage=usage or Usage(),
    )


def _turn_events(usage_list: list[Usage], *, agent_id: str = "root") -> list[LogEvent]:
    events: list[LogEvent] = [
        UserMessageEvent(agent_id=agent_id, message=Message.user("问题")),
        TurnStartedEvent(agent_id=agent_id, turn_id="t1"),
    ]
    for usage in usage_list:
        events.append(_assistant(agent_id=agent_id, usage=usage))
    events.append(TurnFinishedEvent(agent_id=agent_id, turn_id="t1", finish_reason="stop"))
    return events


class TestPriceTable:
    def test_defaults_are_all_none(self) -> None:
        prices = PriceTable()
        assert prices.input_per_million is None
        assert prices.cached_per_million is None
        assert prices.cache_creation_per_million is None
        assert prices.output_per_million is None
        assert prices.is_complete is False

    def test_complete_when_all_four_prices_present(self) -> None:
        prices = PriceTable(2.0, 0.5, 2.5, 8.0)
        assert prices.is_complete is True

    def test_invalid_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="input_per_million"):
            PriceTable(input_per_million=-1)
        with pytest.raises(ValueError, match="cached_per_million"):
            PriceTable(cached_per_million=float("nan"))
        with pytest.raises(ValueError, match="cache_creation_per_million"):
            PriceTable(cache_creation_per_million=float("inf"))
        with pytest.raises(ValueError, match="output_per_million"):
            PriceTable(output_per_million=cast(Any, "8"))
        with pytest.raises(ValueError, match="input_per_million"):
            PriceTable(input_per_million=cast(Any, True))

    def test_zero_prices_are_allowed(self) -> None:
        prices = PriceTable(0.0, 0.0, 0.0, 0.0)
        assert prices.is_complete is True
        assert cost_of(Usage(prompt_tokens=10), prices) == 0.0


class TestCostOf:
    def test_no_price_table_returns_none(self) -> None:
        assert cost_of(Usage(prompt_tokens=100), None) is None
        assert cost_of(Usage(prompt_tokens=100), PriceTable()) is None

    @pytest.mark.parametrize(
        "missing",
        ["input_per_million", "cached_per_million", "cache_creation_per_million", "output_per_million"],
    )
    def test_missing_any_price_returns_none(self, missing: str) -> None:
        if missing == "input_per_million":
            prices = PriceTable(None, 0.5, 2.5, 8.0)
        elif missing == "cached_per_million":
            prices = PriceTable(2.0, None, 2.5, 8.0)
        elif missing == "cache_creation_per_million":
            prices = PriceTable(2.0, 0.5, None, 8.0)
        else:
            prices = PriceTable(2.0, 0.5, 2.5, None)
        assert cost_of(Usage(prompt_tokens=1000, completion_tokens=100), prices) is None

    def test_cost_is_priced_by_cache_split_not_total_tokens(self) -> None:
        """反例：简单的 total_tokens × 单价会得到完全不同的数字。"""
        usage = Usage(
            prompt_tokens=1_000_000,
            completion_tokens=10_000,
            total_tokens=1_010_000,
            cached_tokens=900_000,
            cache_creation_tokens=50_000,
        )
        prices = PriceTable(
            input_per_million=10.0,
            cached_per_million=1.0,
            cache_creation_per_million=12.0,
            output_per_million=40.0,
        )
        # plain = 1_000_000 - 900_000 - 50_000 = 50_000
        # (50_000*10 + 900_000*1 + 50_000*12 + 10_000*40) / 1_000_000 = 2.4 元
        assert cost_of(usage, prices) == pytest.approx(2.4)
        assert prices.input_per_million is not None
        naive_total = usage.total_tokens * prices.input_per_million / 1_000_000
        assert naive_total == pytest.approx(10.1)
        assert cost_of(usage, prices) != pytest.approx(naive_total)

        # 不把 cache_creation 从 uncached 里扣出来会重复计费：
        double_counted = (
            usage.uncached_tokens * 10.0
            + usage.cached_tokens * 1.0
            + usage.cache_creation_tokens * 12.0
            + usage.completion_tokens * 40.0
        ) / 1_000_000
        assert double_counted == pytest.approx(2.9)
        assert cost_of(usage, prices) != pytest.approx(double_counted)

    def test_uncached_bucket_subtracts_cache_creation(self) -> None:
        usage = Usage(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            cached_tokens=600,
            cache_creation_tokens=200,
        )
        prices = PriceTable(2.0, 0.5, 2.5, 8.0)
        # plain=200, cached=600, creation=200, output=100
        expected = (200 * 2.0 + 600 * 0.5 + 200 * 2.5 + 100 * 8.0) / 1_000_000
        assert cost_of(usage, prices) == pytest.approx(expected)

    def test_cache_creation_never_exceeds_uncached(self) -> None:
        usage = Usage(
            prompt_tokens=100,
            completion_tokens=0,
            total_tokens=100,
            cached_tokens=80,
            cache_creation_tokens=50,
        )
        prices = PriceTable(1.0, 0.0, 2.0, 0.0)
        # uncached=20, creation=50 -> plain clamped to 0；仍按 cached 80 + creation 50 计
        expected = (80 * 0.0 + 50 * 2.0) / 1_000_000
        assert cost_of(usage, prices) == pytest.approx(expected)

    def test_zero_usage_costs_zero(self) -> None:
        prices = PriceTable(2.0, 0.5, 2.5, 8.0)
        assert cost_of(Usage(), prices) == 0.0


class TestProjectBudget:
    def test_steps_tokens_and_cost_from_log(self) -> None:
        u1 = Usage(
            prompt_tokens=1000, completion_tokens=100, total_tokens=1100,
            cached_tokens=600, cache_creation_tokens=200,
        )
        u2 = Usage(
            prompt_tokens=2000, completion_tokens=200, total_tokens=2200,
            cached_tokens=1500, cache_creation_tokens=100,
        )
        log = InMemoryLog()
        for event in _turn_events([u1, u2]):
            log.append(event)

        prices = PriceTable(2.0, 0.5, 2.5, 8.0)
        ledger = project_budget(log, "root", prices=prices)
        assert ledger.steps == 2
        assert ledger.usage == u1 + u2
        assert ledger.cost == pytest.approx(cost_of(u1 + u2, prices))

    def test_only_counts_requested_agent(self) -> None:
        log = InMemoryLog()
        log.append(
            _assistant(
                agent_id="root",
                usage=Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
            )
        )
        log.append(
            _assistant(
                agent_id="child",
                usage=Usage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
            )
        )
        root_ledger = project_budget(log, "root")
        assert root_ledger.steps == 1
        assert root_ledger.usage.total_tokens == 110
        assert project_budget(log, "missing") == BudgetLedger()

    def test_no_prices_means_tokens_only(self) -> None:
        log = InMemoryLog()
        log.append(
            _assistant(
                usage=Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110)
            )
        )
        ledger = project_budget(log, "root")
        assert ledger.steps == 1
        assert ledger.usage.total_tokens == 110
        assert ledger.cost is None

    def test_replay_on_a_new_log_object_is_identical(self) -> None:
        """换一份日志对象重算账本，逐项相同（重放确定性、状态不在内存）。"""
        usages = [
            Usage(prompt_tokens=300, completion_tokens=30, total_tokens=330, cached_tokens=100),
            Usage(
                prompt_tokens=500, completion_tokens=40, total_tokens=540,
                cached_tokens=400, cache_creation_tokens=50,
            ),
        ]
        prices = PriceTable(2.0, 0.5, 2.5, 8.0)
        first_log = InMemoryLog()
        for event in _turn_events(usages):
            first_log.append(event)
        second_log = InMemoryLog()
        for event in _turn_events(usages):
            second_log.append(event)

        first = project_budget(first_log, "root", prices=prices)
        second = project_budget(second_log, "root", prices=prices)
        assert first.steps == second.steps
        assert first.usage == second.usage
        assert first.cost == second.cost

    def test_repeated_calls_are_deterministic(self) -> None:
        log = InMemoryLog()
        for event in _turn_events(
            [Usage(prompt_tokens=123, completion_tokens=45, total_tokens=168)]
        ):
            log.append(event)
        prices = PriceTable(1.0, 0.5, 2.0, 4.0)
        calls = [project_budget(log, "root", prices=prices) for _ in range(3)]
        assert calls[0] == calls[1] == calls[2]

    def test_module_has_no_time_or_random_dependency(self) -> None:
        """确定性守卫：预算账本模块不导入 time / random / uuid。"""
        source = Path("src/meteor/agent/budget.py").read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not ({"time", "random", "uuid", "datetime"} & imported)

    def test_module_only_depends_on_types(self) -> None:
        """M5-5：``agent/budget.py`` 只依赖 ``types.py``（不导入 context/tools/model/app）。"""
        source = Path("src/meteor/agent/budget.py").read_text(encoding="utf-8")
        meteor_imports: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                meteor_imports.update(a.name for a in node.names if a.name.startswith("meteor"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("meteor"):
                    meteor_imports.add(node.module)
        assert meteor_imports == {"meteor.types"}


class TestStopReason:
    def test_max_steps_not_reached_and_reached(self) -> None:
        budget = Budget(max_steps=3)
        assert stop_reason(BudgetLedger(steps=2), budget) is None
        assert stop_reason(BudgetLedger(steps=3), budget) == "max_steps"

    def test_max_steps_uses_turn_steps_when_given(self) -> None:
        """每轮上限：会话累计步数再多，只要本轮未到上限就不触发。"""
        budget = Budget(max_steps=2)
        ledger = BudgetLedger(steps=50)
        assert stop_reason(ledger, budget, turn_steps=1) is None
        assert stop_reason(ledger, budget, turn_steps=2) == "max_steps"

    def test_max_tokens_not_reached_and_reached(self) -> None:
        budget = Budget(max_tokens=100)
        below = BudgetLedger(usage=Usage(total_tokens=99))
        at_limit = BudgetLedger(usage=Usage(total_tokens=100))
        above = BudgetLedger(usage=Usage(total_tokens=150))
        assert stop_reason(below, budget) is None
        assert stop_reason(at_limit, budget) == "max_tokens"
        assert stop_reason(above, budget) == "max_tokens"

    def test_max_cost_not_reached_and_reached(self) -> None:
        budget = Budget(max_cost=0.5)
        below = BudgetLedger(cost=0.49)
        at_limit = BudgetLedger(cost=0.5)
        above = BudgetLedger(cost=0.75)
        assert stop_reason(below, budget) is None
        assert stop_reason(at_limit, budget) == "max_cost"
        assert stop_reason(above, budget) == "max_cost"

    def test_max_cost_without_price_is_never_triggered(self) -> None:
        budget = Budget(max_cost=0.0001)
        ledger = BudgetLedger(usage=Usage(total_tokens=1_000_000), cost=None)
        assert stop_reason(ledger, budget) is None

    def test_consecutive_truncations_threshold(self) -> None:
        budget = Budget()
        assert DEFAULT_TRUNCATION_THRESHOLD == 3
        assert stop_reason(BudgetLedger(), budget, consecutive_truncations=2) is None
        assert (
            stop_reason(BudgetLedger(), budget, consecutive_truncations=3)
            == "consecutive_truncations"
        )
        assert stop_reason(
            BudgetLedger(), budget, consecutive_truncations=4
        ) == "consecutive_truncations"

    def test_consecutive_truncations_custom_threshold(self) -> None:
        budget = Budget()
        assert (
            stop_reason(
                BudgetLedger(), budget, consecutive_truncations=1, truncation_threshold=2
            )
            is None
        )
        assert (
            stop_reason(
                BudgetLedger(), budget, consecutive_truncations=2, truncation_threshold=2
            )
            == "consecutive_truncations"
        )

    def test_invalid_truncation_threshold_rejected(self) -> None:
        with pytest.raises(ValueError, match="truncation_threshold"):
            stop_reason(BudgetLedger(), Budget(), truncation_threshold=0)

    def test_all_dimensions_unset_and_unreached_returns_none(self) -> None:
        assert stop_reason(BudgetLedger(), Budget()) is None


class TestConsecutiveTruncations:
    def test_counts_trailing_length_assistant_replies(self) -> None:
        events = [
            _assistant(finish_reason="length"),
            _assistant(finish_reason="length"),
            _assistant(finish_reason="length"),
        ]
        assert count_consecutive_truncations(events) == 3

    def test_non_length_assistant_reply_resets_count(self) -> None:
        events = [
            _assistant(finish_reason="length"),
            _assistant(finish_reason="length"),
            _assistant(finish_reason="tool_calls"),
            _assistant(finish_reason="length"),
        ]
        assert count_consecutive_truncations(events) == 1

    def test_non_assistant_events_do_not_break_streak(self) -> None:
        call = ToolCallBlock(id="c1", name="read_file", arguments_raw="{}")
        events = [
            _assistant(finish_reason="length", tool_calls=(call,)),
            ToolResultEvent(
                agent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="c1", content="x", is_error=True),
            ),
            _assistant(finish_reason="length", tool_calls=(call,)),
        ]
        assert count_consecutive_truncations(events) == 2

    def test_new_turn_resets_streak(self) -> None:
        events = [
            TurnStartedEvent(agent_id="root", turn_id="t1"),
            _assistant(finish_reason="length"),
            _assistant(finish_reason="length"),
            TurnStartedEvent(agent_id="root", turn_id="t2"),
            _assistant(finish_reason="length"),
        ]
        assert count_consecutive_truncations(events) == 1

    def test_empty_events_is_zero(self) -> None:
        assert count_consecutive_truncations([]) == 0


class TestBudgetDataclass:
    def test_defaults_include_max_cost_none(self) -> None:
        budget = Budget()
        assert budget.max_steps == 30
        assert budget.max_tokens is None
        assert budget.max_cost is None

    def test_max_cost_can_be_set(self) -> None:
        budget = Budget(max_steps=5, max_tokens=1000, max_cost=1.5)
        assert budget.max_cost == 1.5
        assert budget.max_cost is not None and math.isclose(budget.max_cost, 1.5)
