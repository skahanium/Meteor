"""M4-3 的 2×2 实验：定"压缩由谁做"（ADR-0014 的第一个问题）。

**这不是产品代码**——它是一次性实验脚本，跑完把结论写进 ADR-0014 即可。

矩阵：

| | 规则标记（确定性） | 模型显式标记 |
|---|---|---|
| **LazySweep 清扫** | A | B |
| **模型自管** | C | D |

**诚实性约定**（结论里必须照抄）：

* 假模型的 token 是 ``estimate_tokens`` 估算（4 字符 1 token），
  **只用于排序，不报绝对成本**；
* 真实后端（DeepSeek）的数据是实测，结论要逐项标注"估算/实测"；
* 每格**独立进程**跑——前缀缓存状态跨配置泄漏会让结论失真。

用法::

    pdm run python -m meteor.testing.compaction_experiment --cell A
    pdm run python -m meteor.testing.compaction_experiment --all
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.app.permissions import wire_permissions
from meteor.context import InMemoryLog
from meteor.context.marks import mark_context
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary, Budget

__all__ = ["ExperimentResult", "CELLS", "run_cell", "main"]

#: 四个配置：(清扫决策, 标记来源)
CELLS: dict[str, tuple[str, str]] = {
    "A": ("lazy_sweep", "rule"),
    "B": ("lazy_sweep", "model"),
    "C": ("model_self", "rule"),
    "D": ("model_self", "model"),
}


@dataclass
class ExperimentResult:
    """一格的实验结果。"""

    cell: str
    sweep: str
    mark_source: str
    task: str
    #: 任务验收条件是否满足。
    completed: bool
    #: 模型请求轮数。
    steps: int = 0
    #: 估算的输入 token 总量（**假模型是估算**，真实后端是实测）。
    prompt_tokens: int = 0
    cached_tokens: int = 0
    cache_creation_tokens: int = 0
    #: 标记了多少条历史。
    marks: int = 0
    #: 活锁触发次数（M4-5 才有，这里先记 0）。
    livelock_hits: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def cache_hit_rate(self) -> float:
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens else 0.0

    def describe(self) -> str:
        return (
            f"[{self.cell}] {self.task} | 完成={'是' if self.completed else '否'} "
            f"轮数={self.steps} 输入={self.prompt_tokens} "
            f"（缓存命中 {self.cached_tokens}，{self.cache_hit_rate:.1%}）"
            f" 标记={self.marks}"
        )


def _task_script(task: str) -> list[dict[str, Any]]:
    """三个任务各一份剧本——都足够长，能触发标记。

    **注意**：剧本是"模型怎么回"，任务本身的意义在于制造真实的上下文增长。
    """
    if task == "T1":  # 多文件阅读后修改：制造重复读
        return [
            {"tool_calls": [{"id": "c1", "name": "read_file",
                             "arguments": {"path": "a.py"}}]},
            {"tool_calls": [{"id": "c2", "name": "read_file",
                             "arguments": {"path": "b.py"}}]},
            {"tool_calls": [{"id": "c3", "name": "read_file",
                             "arguments": {"path": "a.py"}}]},
            {"tool_calls": [{"id": "c4", "name": "write_file",
                             "arguments": {"path": "b.py", "content": "x = 1\n"}}]},
            {"text": "已修改 b.py。"},
        ]
    if task == "T2":  # 跑测试并修 bug：制造重复命令输出
        return [
            {"tool_calls": [{"id": "c1", "name": "bash",
                             "arguments": {"command": "pytest -q"}}]},
            {"tool_calls": [{"id": "c2", "name": "bash",
                             "arguments": {"command": "pytest -q"}}]},
            {"tool_calls": [{"id": "c3", "name": "bash",
                             "arguments": {"command": "pytest -q"}}]},
            {"text": "测试已通过。"},
        ]
    # T3：跨多轮重构：长对话
    return [
        {"tool_calls": [{"id": f"c{i}", "name": "read_file",
                         "arguments": {"path": f"m{i % 3}.py"}}]}
        for i in range(1, 7)
    ] + [{"text": "重构完成。"}]


def _prepare_workspace(task: str, root: Path) -> Path:
    """造一个工作区，让任务的工具调用真的有东西可读可写。"""
    workspace = root / task
    workspace.mkdir(parents=True, exist_ok=True)
    for name in ("a.py", "b.py", "m0.py", "m1.py", "m2.py"):
        (workspace / name).write_text(f"# {name}\nvalue = 1\n" * 40, encoding="utf-8")
    return workspace


async def run_cell(
    cell: str, task: str, *, root: Path, require_sweep: bool = True
) -> ExperimentResult:
    """跑一格配置的一个任务，返回度量结果。

    **每格独立进程调用**（``main`` 负责），避免前缀缓存状态跨配置泄漏。

    Args:
        require_sweep: 是否要求清扫真的发生。**实验有效性的前提**——
            清扫没实现时四格的 token 数完全相同，实验就是空转。
            规划曾因此把 M4-3 排在 M4-4 之前，形成了循环依赖。
    """
    sweep, mark_source = CELLS[cell]
    workspace = _prepare_workspace(task, root)
    script = parse_replies(_task_script(task))

    result = ExperimentResult(
        cell=cell, sweep=sweep, mark_source=mark_source, task=task, completed=False
    )

    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            agent = AgentHandle(
                id="root",
                spec=AgentSpec(
                    name="root", model="m",
                    boundary=Boundary(workspace=workspace),
                    budget=Budget(max_steps=20),
                ),
                model=provider,
                tools=create_builtin_registry(),
                log=InMemoryLog(),
            )
            wire_permissions(agent)
            agent.add_user_message(f"任务 {task}")
            run_result = await run_agent(agent)

            # 规则标记：跑确定性标记器（零模型调用）。
            # 模型显式标记：这一格需要模型主动调标记工具——M4 的机制里
            # 它还没有实现，实验里按"无标记"记录并如实注明。
            if mark_source == "rule":
                appended = mark_context(agent.log, "root")
                result.marks = len(appended)
            else:
                result.notes.append(
                    "模型显式标记需要标记工具（M4 未实现），本格按无标记运行"
                )

            for capture in fake.captures:
                usage = capture.usage
                result.prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
                details = usage.get("prompt_tokens_details")
                cached = details.get("cached_tokens") if isinstance(details, dict) else None
                result.cached_tokens += int(cached or 0)
                result.cache_creation_tokens += int(
                    usage.get("cache_creation_input_tokens", 0) or 0
                )

            result.steps = run_result.steps
            result.completed = bool(run_result.text)

            swept = [
                e for e in agent.log.all_events()
                if type(e).__name__ == "CompactionSummaryEvent"
            ]
            if require_sweep and not swept:
                result.notes.append(
                    "⚠ 清扫没有发生——本格结果不能用于对比。"
                    + "四格的 token 数会完全相同（标记不影响投影）。"
                    + "先实现 M4-4 的清扫，再跑实验。"
                )

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M4-3 的 2×2 压缩实验")
    parser.add_argument("--cell", choices=sorted(CELLS), help="只跑一格")
    parser.add_argument("--task", default="T1", choices=["T1", "T2", "T3"])
    parser.add_argument("--all", action="store_true", help="跑全部四格（顺序执行）")
    parser.add_argument("--root", type=Path, default=Path("/tmp/meteor-m4-experiment"))
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument(
        "--allow-no-sweep",
        action="store_true",
        help="清扫未实现时也照跑（结果不可用于对比，仅调试剧本用）",
    )
    args = parser.parse_args(argv)

    cells = sorted(CELLS) if args.all else [args.cell or "A"]
    results: list[ExperimentResult] = []
    for cell in cells:
        result = asyncio.run(
            run_cell(cell, args.task, root=args.root, require_sweep=not args.allow_no_sweep)
        )
        results.append(result)
        if not args.json:
            print(result.describe())
            for note in result.notes:
                print(f"    注：{note}")

    if args.json:
        print(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
