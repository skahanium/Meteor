"""M6-9 skills 三条件实验脚本的契约测试。

实验脚本本身不是产品代码，但它**可复跑**、结论要落进 ADR ——所以守的是：
四格真的按设计跑（A/B 有索引 + `load_skill`，C/D 是全文进 system section）、
自变量隔离（验证一节在 / 不在直接决定它进不进上下文）、
T3 的清扫与"活锁检测不认 load_skill"这个观察是稳定的、格式约束检查真的生效。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _pytest.capture import CaptureFixture

from meteor.testing.skills_experiment import (
    CELLS,
    check_format_constraint,
    main,
    run_cell,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "exp"


class TestExperimentMatrix:
    async def test_tool_result_cells_get_the_index_and_the_tool(self, root: Path) -> None:
        for cell in ("A", "B"):
            result = await run_cell(cell, "T1", root=root)
            assert result.load == "tool_result"
            assert result.index_in_system is True
            assert result.fulltext_in_system is False
            assert result.load_skill_available is True
            assert result.skill_loads == 1
            assert result.index_tokens > 0 and result.full_tokens > result.index_tokens

    async def test_system_section_cells_get_the_full_text_and_no_tool(self, root: Path) -> None:
        for cell in ("C", "D"):
            result = await run_cell(cell, "T1", root=root)
            assert result.load == "system_section"
            assert result.fulltext_in_system is True
            assert result.index_in_system is False
            assert result.load_skill_available is False
            assert result.skill_loads == 0
            assert result.index_tokens == 0

    async def test_verification_section_presence_controls_what_reaches_context(
        self, root: Path
    ) -> None:
        """自变量二（有没有验证一节）直接决定那句"怎么验证做对了"进不进请求。"""
        assert (await run_cell("A", "T1", root=root)).verification_in_context is True
        assert (await run_cell("B", "T1", root=root)).verification_in_context is False
        assert (await run_cell("C", "T1", root=root)).verification_in_context is True
        assert (await run_cell("D", "T1", root=root)).verification_in_context is False

    async def test_system_section_costs_more_prefix_per_request(self, root: Path) -> None:
        """与结论直接对应的一条断言：注入形态的每请求 system 前缀更大（全文 vs 索引）。

        差值**约等于** 全文 − 索引：``estimate_tokens`` 是按 4 字符 1 token 的取整估算，
        且 base + 段 是拼成一条 system 消息再估的，所以差一两 token 是正常的——
        写成严格相等会因为路径长度不同而偶然过/偶然挂。
        """
        tool = await run_cell("A", "T1", root=root)
        injected = await run_cell("C", "T1", root=root)
        diff = injected.system_per_request - tool.system_per_request
        expected = injected.full_tokens - tool.index_tokens
        assert diff > 0, "注入形态每请求多付的是 全文 − 索引，必须为正"
        assert abs(diff - expected) <= 2, (
            f"每请求多付的应约等于 全文 − 索引（{expected} tok），实际 {diff} tok"
        )


class TestIsolation:
    async def test_each_cell_has_its_own_skill_directory(self, root: Path) -> None:
        """磁盘上的技能文件必须与这一格一致——两格共用一个路径会互相覆盖。"""
        await run_cell("A", "T1", root=root)
        await run_cell("B", "T1", root=root)
        a_text = (root / "A-skills" / "fix-tests.md").read_text(encoding="utf-8")
        b_text = (root / "B-skills" / "fix-tests.md").read_text(encoding="utf-8")
        assert "怎么验证做对了" in a_text
        assert "怎么验证做对了" not in b_text

    async def test_rerunning_a_cell_gives_the_same_numbers(self, root: Path) -> None:
        first = await run_cell("A", "T1", root=root)
        second = await run_cell("A", "T1", root=root)
        assert first.__dict__ == second.__dict__, "同一格重跑必须给出相同的数字（可复跑）"


class TestT3CompressionInteraction:
    async def test_skill_result_is_swept_and_reloaded_without_a_livelock_hit(
        self, root: Path
    ) -> None:
        """T3 的观察：技能结果能被清扫并重载，但现活锁检测**不认** load_skill。"""
        result = await run_cell("A", "T3", root=root)
        assert result.skill_loads == 2, "一次加载、清扫后重载一次"
        assert result.swept_events >= 1
        assert result.skill_swept is True
        assert result.livelock_hits == 0, (
            "活锁检测只认 read_file 的结果（metadata.path 精确匹配）——load_skill 不在它的视野里"
        )
        assert any("活锁" in note for note in result.notes)


class TestFormatConstraint:
    def test_production_loader_rejects_the_unverified_skill(self, root: Path) -> None:
        outcome = check_format_constraint(root)
        assert outcome["verified_accepted"] is True
        assert outcome["unverified_rejected"] is True
        assert "怎么验证做对了" in outcome["reason"]


class TestRerunnable:
    def test_main_json_is_parseable_and_deterministic(
        self, tmp_path: Path, capsys: CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cli"
        assert main(["--cell", "A", "--task", "T1", "--root", str(root), "--json"]) == 0
        first = json.loads(capsys.readouterr().out)
        assert main(["--cell", "A", "--task", "T1", "--root", str(root), "--json"]) == 0
        second = json.loads(capsys.readouterr().out)

        assert first == second, "同一格重跑必须给出相同的数字（可复跑）"
        assert set(first) == {"results", "format_constraint"}
        assert len(first["results"]) == 1
        assert first["results"][0]["cell"] == "A"

    def test_every_cell_is_defined(self) -> None:
        assert set(CELLS) == {"A", "B", "C", "D"}
        assert {c.load for c in CELLS.values()} == {"tool_result", "system_section"}
        assert {c.verification for c in CELLS.values()} == {True, False}
