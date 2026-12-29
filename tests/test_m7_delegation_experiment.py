"""M7-15 委派成本实验的契约（``testing/delegation_experiment.py``）。

验收点（step-15 施工单）：

* **四格接线**：A/B 真的委派、C/D 真的直做；A/D 的结论是三段、B/C 只有结果；
* **每格独立**：独立目录 + 独立模型桩——同一格重跑数字逐字段相同，
  且"先跑 B 再跑 A"与"只跑 A"得到同一组数（缓存状态不跨格泄漏）；
* **前置校验**：每个任务都真的触发了委派、T2 的改动清单非空、委派格的父请求里
  没有子读到的材料（上下文隔离成立）——不成立时实验自己会记 ⚠ 注释；
* **实验专用接线不外泄**：B 格临时替换的 ``format_return`` 跑完必须原样恢复；
* **可复跑**：``--cell`` / ``--task`` / ``--all`` / ``--json`` 都按约定工作。

这些用例**不**验证"委派有没有用"——那是真实后端的事（模型桩按剧本回话）。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import delegate as delegate_module
from meteor.testing import delegation_experiment as dx
from meteor.testing.delegation_experiment import (
    CELLS,
    TASKS,
    main,
    run_cell,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """实验根目录（**目录名等长**——工作区路径会进系统提示，长度不同数字会平移）。"""
    return tmp_path / "exp"


# -- 反向用例用的替代剧本（把实验的守卫逼出来） ------------------------------- #


def _no_delegate_script(task: str, *, delegate: bool, final_text: str) -> list[dict[str, Any]]:
    """父从头到尾不调 ``delegate``——委派格应当被标成"空转"。"""
    return [{"text": final_text}]


def _silent_child_script(child_id: str, task: str) -> list[dict[str, Any]]:
    """子什么工具都不调——T2 的改动清单应当被标成"空"。"""
    return [{"text": "什么也没写"}]


def _leaky_child_script(child_id: str, task: str) -> list[dict[str, Any]]:
    """子把读到的材料标记写进结论——隔离检查应当判"不成立"。

    标记字面量故意写死（``SECRET-<任务>-<序号>``）：格式变了这个用例会**变红**，
    而不是悄悄变成恒真。
    """
    return [{"text": "材料里的内部标记：SECRET-T1-01"}]


# --------------------------------------------------------------------------- #
# 四格接线
# --------------------------------------------------------------------------- #


class TestFourCellWiring:
    def test_matrix_covers_both_dimensions(self) -> None:
        assert set(CELLS) == {"A", "B", "C", "D"}
        assert {(cell.delegate, cell.three_part) for cell in CELLS.values()} == {
            (True, True),
            (True, False),
            (False, False),
            (False, True),
        }

    async def test_delegate_cell_really_delegates(self, root: Path) -> None:
        result = await run_cell("A", "T1", root=root)
        assert result.delegate is True
        assert result.spawned == 1
        assert result.child_ids == ("reader",)
        assert result.child_requests == 3  # 两批读 + 一句结论
        assert result.parent_requests == 2  # 一次 delegate + 一句结论
        assert result.notes == []

    async def test_direct_cell_does_not_delegate(self, root: Path) -> None:
        result = await run_cell("C", "T1", root=root)
        assert result.delegate is False
        assert result.spawned == 0
        assert result.child_ids == ()
        assert result.child_requests == 0
        assert result.child_prompt_tokens == 0
        assert result.notes == []

    async def test_three_part_and_result_only_differ_only_in_return(self, root: Path) -> None:
        three = await run_cell("A", "T1", root=root)
        only = await run_cell("B", "T1", root=root)
        assert three.return_three_part is True
        assert only.return_three_part is False
        # 回传格式是这两格**唯一**的自变量：派生、请求数、子侧账本必须一样。
        assert three.spawned == only.spawned
        assert three.child_requests == only.child_requests
        assert three.child_prompt_tokens == only.child_prompt_tokens
        assert three.return_bytes > only.return_bytes
        assert three.return_tokens > only.return_tokens

    async def test_direct_cell_format_lands_on_output_only(self, root: Path) -> None:
        plain = await run_cell("C", "T1", root=root)
        three = await run_cell("D", "T1", root=root)
        assert plain.return_three_part is False
        assert three.return_three_part is True
        # 直做格的三段是**最后一条回复**，不再回灌自己的上下文：输入侧不变、输出侧变长。
        assert three.parent_prompt_tokens == plain.parent_prompt_tokens
        assert three.parent_requests == plain.parent_requests
        assert three.parent_completion_tokens > plain.parent_completion_tokens

    async def test_every_task_delegates_with_expected_children(self, root: Path) -> None:
        expected = {
            "T1": ("reader",),
            "T2": ("fixer",),
            "T3": ("worker-a", "worker-b"),
        }
        for task in TASKS:
            result = await run_cell("A", task, root=root)
            assert result.spawned == len(expected[task]), task
            assert result.child_ids == expected[task], task
            assert result.child_requests > 0, task
            assert result.notes == [], task


# --------------------------------------------------------------------------- #
# 每格独立 + 重跑同数
# --------------------------------------------------------------------------- #


class TestCellIndependence:
    async def test_same_cell_rerun_is_identical(self, tmp_path: Path) -> None:
        # 两个**等长**的根目录：路径进系统提示，长度不同数字会平移。
        first = await run_cell("A", "T1", root=tmp_path / "r1")
        second = await run_cell("A", "T1", root=tmp_path / "r2")
        assert asdict(first) == asdict(second)

    async def test_cell_order_does_not_leak_cache_state(self, tmp_path: Path) -> None:
        alone = await run_cell("A", "T1", root=tmp_path / "r1")
        await run_cell("B", "T1", root=tmp_path / "r2")  # 先跑另一格
        after = await run_cell("A", "T1", root=tmp_path / "r2")
        assert asdict(alone) == asdict(after)

    async def test_parallel_delegation_rerun_is_identical(self, tmp_path: Path) -> None:
        first = await run_cell("A", "T3", root=tmp_path / "r1")
        second = await run_cell("A", "T3", root=tmp_path / "r2")
        assert asdict(first) == asdict(second)

    async def test_direct_three_part_rerun_is_identical(self, tmp_path: Path) -> None:
        # D 格要跑两遍（干跑取三段 + 正式跑），两遍都必须是独立目录 + 独立模型桩。
        first = await run_cell("D", "T1", root=tmp_path / "r1")
        second = await run_cell("D", "T1", root=tmp_path / "r2")
        assert asdict(first) == asdict(second)

    async def test_rerun_in_the_same_root_leaves_no_residue(self, root: Path) -> None:
        # 同一个根目录里重跑同一格：上一轮的私有目录与文件不能渗进这一轮。
        first = await run_cell("A", "T2", root=root)
        second = await run_cell("A", "T2", root=root)
        assert asdict(first) == asdict(second)
        assert second.changes == (".meteor/agents/fixer/calc.py",)

    async def test_each_cell_uses_its_own_workspace(self, root: Path) -> None:
        await run_cell("A", "T2", root=root)
        await run_cell("C", "T2", root=root)
        for cell in ("A", "C"):
            workspace = root / f"{cell}-T2"
            assert (workspace / "notes" / "01.md").is_file()
            assert (workspace / "calc.py").is_file()
        # 子智能体的私有目录只落在委派格自己那一格的工作区里，直做格没有。
        assert (root / "A-T2" / ".meteor" / "agents" / "fixer" / "calc.py").is_file()
        assert not (root / "C-T2" / ".meteor").exists()


# --------------------------------------------------------------------------- #
# 前置校验（不成立就是空转）
# --------------------------------------------------------------------------- #


class TestPreconditions:
    async def test_t2_change_list_is_not_empty(self, root: Path) -> None:
        delegated = await run_cell("A", "T2", root=root)
        assert delegated.changes == (".meteor/agents/fixer/calc.py",)
        assert delegated.notes == []

        direct = await run_cell("C", "T2", root=root)
        assert direct.changes == ("calc.py",)
        assert direct.notes == []

    async def test_context_isolation_holds_in_delegate_cells(self, root: Path) -> None:
        delegated = await run_cell("A", "T1", root=root)
        direct = await run_cell("C", "T1", root=root)
        assert delegated.isolation_ok is True
        assert delegated.notes == []
        # 直做格没有"隔离"这回事（父自己读了材料）——必须是 None，不能是恒真的 True。
        assert direct.isolation_ok is None
        # 结构性证据：父末次请求只有"用户消息 + 工具调用 + 回传"三条，
        # 而直做格的父请求里装着 8 份材料的全文。
        assert delegated.parent_messages_last == 3
        assert direct.parent_messages_last > delegated.parent_messages_last
        assert direct.parent_context_chars_last > delegated.parent_context_chars_last * 5

    async def test_bash_self_check_really_ran(self, root: Path) -> None:
        result = await run_cell("A", "T2", root=root)
        assert result.child_requests == 3  # 写文件 + 自测 + 结论
        # 依据里必须有一条真的执行过、退出码 0 的 bash——不然"自跑测试"只是剧本说说。
        assert any(item.startswith("bash `") and "退出码 0" in item for item in result.evidence)
        assert result.notes == []


# --------------------------------------------------------------------------- #
# 结论方向（框架回归让符号反转时，这些断言要变红）
# --------------------------------------------------------------------------- #


class TestConclusionDirections:
    async def test_delegation_shrinks_parent_context_but_costs_more_in_total(
        self, root: Path
    ) -> None:
        for task in TASKS:
            delegated = await run_cell("A", task, root=root)
            direct = await run_cell("C", task, root=root)
            assert delegated.parent_prompt_tokens < direct.parent_prompt_tokens, task
            assert delegated.tree_prompt_tokens > direct.tree_prompt_tokens, task
            # 未命中口径（更接近真实计价）同向，而且**相对**多付得更多——
            # 只看总量会低估委派的代价（ADR-0014 的教训）。
            assert delegated.tree_uncached_tokens > direct.tree_uncached_tokens, task
            uncached_ratio = (
                delegated.tree_uncached_tokens - direct.tree_uncached_tokens
            ) / direct.tree_uncached_tokens
            total_ratio = (
                delegated.tree_prompt_tokens - direct.tree_prompt_tokens
            ) / direct.tree_prompt_tokens
            assert uncached_ratio > total_ratio, task

    async def test_three_part_return_costs_less_than_twenty_percent(self, root: Path) -> None:
        three = await run_cell("A", "T1", root=root)
        only = await run_cell("B", "T1", root=root)
        overhead = (three.parent_prompt_tokens - only.parent_prompt_tokens) / (
            only.parent_prompt_tokens
        )
        assert 0 < overhead < 0.20


# --------------------------------------------------------------------------- #
# 前置校验的守卫不是死代码（反向用例）
# --------------------------------------------------------------------------- #


class TestGuardNotesAreLive:
    async def test_missing_delegation_is_flagged(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dx, "_parent_script", _no_delegate_script)
        result = await dx.run_cell("A", "T1", root=root)
        assert result.spawned == 0
        assert any("没有真的委派" in note for note in result.notes)
        assert any("没有发出任何模型请求" in note for note in result.notes)

    async def test_failed_child_return_is_flagged(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """子智能体以失败收尾时，这一格不能被当成"成功的委派"——空转守卫要点名。"""

        def _crashing_child(child_id: str, task: str) -> list[dict[str, Any]]:
            # 只有一个工具调用步骤：工具结果回来后剧本用尽，子智能体以 ScriptExhausted 收尾。
            return [
                {
                    "tool_calls": [
                        {"id": "c-read", "name": "read_file", "arguments": {"path": "notes/01.md"}}
                    ]
                }
            ]

        monkeypatch.setattr(dx, "_child_script", _crashing_child)
        result = await dx.run_cell("A", "T1", root=root)
        assert result.spawned == 1 and result.child_requests > 0, "用例前提：真的委派了"
        assert any("失败收尾" in note for note in result.notes), result.notes

    async def test_empty_change_list_is_flagged(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dx, "_child_script", _silent_child_script)
        result = await dx.run_cell("A", "T2", root=root)
        assert result.changes == ()
        assert any("改动清单为空" in note for note in result.notes)

    async def test_leaked_child_content_is_flagged(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 子把读到的材料标记写进结论 → 回传进父上下文 → 隔离不成立。
        monkeypatch.setattr(dx, "_child_script", _leaky_child_script)
        result = await dx.run_cell("A", "T1", root=root)
        assert result.isolation_ok is False
        assert any("上下文隔离没有成立" in note for note in result.notes)

    def test_cli_returns_non_zero_when_a_cell_is_void(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(dx, "_parent_script", _no_delegate_script)
        assert dx.main(["--cell", "A", "--task", "T1", "--root", str(root)]) == 1
        assert "没有真的委派" in capsys.readouterr().out

    async def test_unknown_cell_and_task_raise_readable_errors(self, root: Path) -> None:
        with pytest.raises(ValueError, match="没有 'Z' 这一格"):
            await run_cell("Z", "T1", root=root)
        with pytest.raises(ValueError, match="没有 'T9' 这个任务"):
            await run_cell("A", "T9", root=root)


# --------------------------------------------------------------------------- #
# 实验专用接线不外泄
# --------------------------------------------------------------------------- #


class TestResultOnlyKnob:
    async def test_production_format_return_is_restored(self, root: Path) -> None:
        original = delegate_module.format_return
        result = await run_cell("B", "T1", root=root)
        assert result.return_three_part is False
        assert delegate_module.format_return is original

    async def test_three_part_cell_keeps_production_format(self, root: Path) -> None:
        original = delegate_module.format_return
        await run_cell("A", "T1", root=root)
        assert delegate_module.format_return is original


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #


class TestCli:
    def test_single_cell_json(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["--cell", "A", "--task", "T1", "--json", "--root", str(root)]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert len(payload["results"]) == 1
        assert payload["results"][0]["cell"] == "A"
        assert payload["results"][0]["task"] == "T1"
        assert payload["results"][0]["spawned"] == 1
        assert payload["jitter_sources"]

    def test_text_output_prints_summary_and_jitter(
        self, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--cell", "C", "--task", "T2", "--root", str(root)]) == 0
        out = capsys.readouterr().out
        assert "[C] T2" in out
        assert "汇总" in out
        assert "抖动源" in out

    def test_all_runs_every_cell_and_task(
        self, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--all", "--json", "--root", str(root)]) == 0
        payload = json.loads(capsys.readouterr().out)
        pairs = {(item["cell"], item["task"]) for item in payload["results"]}
        assert pairs == {(cell, task) for cell in CELLS for task in TASKS}
        assert all(item["notes"] == [] for item in payload["results"])

    def test_unknown_cell_is_rejected(self, root: Path) -> None:
        with pytest.raises(SystemExit):
            main(["--cell", "Z", "--root", str(root)])
