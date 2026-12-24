"""M4-3 实验脚本的变量隔离回归。

实验要对比两个自变量，就必须保证**每一格只注入该格允许的变量**：
规则标记格不该由剧本调用 ``mark_context``；LazySweep 格不该调用
``sweep_context``；任何一格都不该调用未注册的工具（那会变成错误结果混进成本账）。
"""

from __future__ import annotations

import pytest

from meteor.testing.compaction_experiment import (
    CELLS,
    _task_script,  # pyright: ignore[reportPrivateUsage]
)
from meteor.tools import create_builtin_registry


def _call_names(script: list[dict[str, object]]) -> list[str]:
    names: list[str] = []
    for step in script:
        calls = step.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if isinstance(call, dict) and isinstance(call.get("name"), str):
                    names.append(call["name"])
    return names


@pytest.mark.parametrize("task", ["T1", "T2", "T3"])
@pytest.mark.parametrize("cell", sorted(CELLS))
def test_every_cell_only_calls_tools_it_has(cell: str, task: str) -> None:
    sweep, mark_source = CELLS[cell]
    use_context_tools = mark_source == "model" or sweep == "model_self"
    available = set(
        create_builtin_registry(context_control=use_context_tools).names()
    )
    script = _task_script(task, mark_source=mark_source, sweep=sweep)

    names = _call_names(script)
    assert set(names) <= available, (
        f"{cell}/{task} 调用了未注册的工具：{sorted(set(names) - available)}"
    )


@pytest.mark.parametrize("task", ["T1", "T2", "T3"])
def test_self_manage_steps_match_the_cell_variables(task: str) -> None:
    for cell, (sweep, mark_source) in CELLS.items():
        script = _task_script(task, mark_source=mark_source, sweep=sweep)
        names = _call_names(script)
        assert ("mark_context" in names) == (mark_source == "model"), (
            f"{cell}/{task} 的 mark_context 调用与标记来源变量不一致"
        )
        assert ("sweep_context" in names) == (sweep == "model_self"), (
            f"{cell}/{task} 的 sweep_context 调用与清扫变量不一致"
        )


def test_t3_rereads_the_same_path_it_sweeps() -> None:
    """T3 的活锁场景：被扫的路径必须真的是后面重读的路径。"""
    script = _task_script("T3", mark_source="rule", sweep="lazy_sweep")
    reads = [
        call["arguments"]["path"]
        for step in script
        for call in step.get("tool_calls", [])
        if call.get("name") == "read_file"
        and call["arguments"].get("path") in ("m0.py", "m1.py", "m2.py")
    ]
    assert len(reads) >= 2
    assert len(set(reads)) == 1, f"T3 应围绕同一路径制造活锁，实际：{reads}"
