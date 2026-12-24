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
* 每格**独立运行**（独立 FakeModel 与缓存账本）——缓存状态跨配置泄漏会让结论失真。

用法::

    pdm run python -m meteor.testing.compaction_experiment --cell A --task T1
    pdm run python -m meteor.testing.compaction_experiment --all   # 全部 3 任务 × 4 格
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
from meteor.context.assembler import CompactingAssembler, DefaultContextAssembler
from meteor.context.sweep import SweepTrigger, pending_model_requests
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
)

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
    #: 活锁命中次数（按已落账的 ``CompactionPausedEvent`` 计数）。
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


def swept_now(events: tuple[Any, ...]) -> bool:
    """这份日志里是否已经发生过清扫。"""
    return any(isinstance(e, CompactionSummaryEvent) for e in events)


def _task_script(
    task: str, *, mark_source: str, sweep: str
) -> list[dict[str, Any]]:
    """三个任务各一份剧本——都足够长，能触发标记与**清扫**。

    **自变量必须隔离**（M4 复盘修复）：剧本里只放该格配置真正允许的
    自管步骤——``mark_source == "model"`` 才调 ``mark_context``，
    ``sweep == "model_self"`` 才调 ``sweep_context``；后者两者都开时
    合并在**同一条助手回复**里（一次模型调用，不让"自管"多付一轮往返成本）。

    曾经的剧本无条件塞进这两个调用：A 格（规则标记 + LazySweep）因此调用了
    未注册的工具（两条错误结果混进成本账），C 格（规则标记）却由模型显式
    标记，把"标记来源"第二个变量污染了——C/D 的清扫由同一个显式标记驱动，
    对比失去意义。

    **自管发生在什么时候**：一发现重复读/重跑（第二次读的结果回来之后）
    就标记并请求清扫——这是"模型自己判断何时清"的合理策略（内容剛确认作废）。
    如果把清扫请求拖到十几步小增量之后，模型自管就被人为拖慢，不再是
    "模型决定时机"的对照。

    **注意**：剧本是"模型怎么回"，任务本身的意义在于制造真实的上下文增长。
    之后的 16 步小增量让 LazySweep 的租金有机会在任务结束前跨过买断价
    （M4 复盘修正租金起点后，原 12 步在正确公式下追不上，A/B 会整格不扫）。
    """
    mark_steps = mark_source == "model"
    sweep_steps = sweep == "model_self"

    def manage_step(target: str, mark_reason: str, sweep_reason: str) -> dict[str, Any]:
        calls: list[dict[str, Any]] = []
        if mark_steps:
            calls.append(
                {"id": "m1", "name": "mark_context",
                 "arguments": {"tool_call_id": target, "reason": mark_reason}}
            )
        if sweep_steps:
            calls.append(
                {"id": "s1", "name": "sweep_context",
                 "arguments": {"tool_call_ids": [target], "reason": sweep_reason}}
            )
        return {"tool_calls": calls}

    def small_reads() -> list[dict[str, Any]]:
        return [
            {"tool_calls": [{"id": f"n{i}", "name": "read_file",
                             "arguments": {"path": "small.py"}}]}
            for i in range(16)
        ]

    if task == "T1":  # 多文件阅读后修改：制造重复读（superseded）
        replies: list[dict[str, Any]] = [
            {"tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "a.py"}}]},
            {"tool_calls": [{"id": "c2", "name": "read_file", "arguments": {"path": "a.py"}}]},
        ]
        if mark_steps or sweep_steps:
            replies.append(
                manage_step(
                    "c1",
                    "a.py 已重新读过，第一版内容用不上了",
                    "a.py 的旧内容确认不再需要",
                )
            )
        replies += small_reads()
        replies += [
            {"tool_calls": [{"id": "c3", "name": "read_file", "arguments": {"path": "b.py"}}]},
            {"tool_calls": [{"id": "w1", "name": "write_file",
                             "arguments": {"path": "b.py", "content": "x = 1\n"}}]},
            {"text": "已修改 b.py。"},
        ]
        return replies
    if task == "T2":  # 跑测试并修 bug：制造重复命令输出
        replies = [
            {"tool_calls": [{"id": "c1", "name": "bash",
                             "arguments": {"command": "seq 1 400"}}]},
            {"tool_calls": [{"id": "c2", "name": "bash",
                             "arguments": {"command": "seq 1 400"}}]},
        ]
        if mark_steps or sweep_steps:
            replies.append(
                manage_step(
                    "c1",
                    "同一条命令已重跑，旧输出不再需要",
                    "旧输出确认不再需要",
                )
            )
        replies += [
            {"tool_calls": [{"id": f"n{i}", "name": "bash",
                             "arguments": {"command": f"echo step-{i}"}}]}
            for i in range(16)
        ]
        replies.append({"text": "测试已通过。"})
        return replies
    # T3：跨多轮重构：长对话 + 活锁风险（清扫后再重读）
    # 前两次都读 m0.py，这样"规则标记"格也能凭 superseded 规则标出 c0；
    # 后三次重读 m0.py 触发活锁检测。
    replies = [
        {"tool_calls": [{"id": "c0", "name": "read_file",
                         "arguments": {"path": "m0.py"}}]},
        {"tool_calls": [{"id": "c1", "name": "read_file",
                         "arguments": {"path": "m0.py"}}]},
    ]
    if mark_steps or sweep_steps:
        replies.append(
            manage_step(
                "c0",
                "m0.py 已重新读过，第一版用不上了",
                "m0.py 的旧内容确认不再需要",
            )
        )
    replies += small_reads()
    replies += [
        {"tool_calls": [{"id": f"r{i}", "name": "read_file",
                         "arguments": {"path": "m0.py"}}]}
        for i in range(3)
    ]
    replies.append({"text": "重构完成。"})
    return replies


def _prepare_workspace(task: str, root: Path) -> Path:
    """造一个工作区，让任务的工具调用真的有东西可读可写。"""
    workspace = root / task
    workspace.mkdir(parents=True, exist_ok=True)
    # 大文件：早期读入、之后被取代的死内容（估算每块近千 token）。
    for name in ("a.py", "b.py", "m0.py", "m1.py", "m2.py"):
        (workspace / name).write_text(f"# {name}\nvalue = 1\n" * 3000, encoding="utf-8")
    # 小文件：之后的十几步小增量——买断价靠它们控制在一个可回本的范围。
    (workspace / "small.py").write_text("x = 1\n", encoding="utf-8")
    return workspace


async def run_cell(
    cell: str, task: str, *, root: Path, require_sweep: bool = True
) -> ExperimentResult:
    """跑一格配置的一个任务，返回度量结果。

    **每格独立运行**：每次调用新建独立的 ``FakeModel``（独立缓存账本），
    缓存状态不会跨格泄漏；``main`` 顺序执行它们。

    Args:
        require_sweep: 是否要求清扫真的发生。**实验有效性的前提**——
            清扫没实现时四格的 token 数完全相同，实验就是空转。
            规划曾因此把 M4-3 排在 M4-4 之前，形成了循环依赖。
    """
    sweep, mark_source = CELLS[cell]
    workspace = _prepare_workspace(task, root)
    script = parse_replies(_task_script(task, mark_source=mark_source, sweep=sweep))

    result = ExperimentResult(
        cell=cell, sweep=sweep, mark_source=mark_source, task=task, completed=False
    )

    # 上下文工具（mark_context / sweep_context）什么时候必须给模型：
    # * 标记来源是"模型显式"——没有工具它就标不了；
    # * 清扫决策是"模型自管"——没有工具它就永远不扫，那一格等于空转。
    # 剧本里的模型不主动调它时，脚本会如实记一条"本格不能用于对比"。
    use_context_tools = mark_source == "model" or sweep == "model_self"
    trigger: SweepTrigger = "lazy_sweep" if sweep == "lazy_sweep" else "model_self"

    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            agent = AgentHandle(
                id="root",
                spec=AgentSpec(
                    name="root", model="m",
                    boundary=Boundary(workspace=workspace),
                    budget=Budget(max_steps=40),
                ),
                model=provider,
                tools=create_builtin_registry(context_control=use_context_tools),
                log=InMemoryLog(),
                assembler=CompactingAssembler(
                    inner=DefaultContextAssembler(),
                    trigger=trigger,
                    rule_marks=(mark_source == "rule"),
                ),
            )
            wire_permissions(agent)
            agent.add_user_message(f"任务 {task}")
            run_result = await run_agent(agent)

            events = agent.log.events_for("root")
            result.marks = len(
                [e for e in events if type(e).__name__ == "ContextMarkedEvent"]
            )
            if mark_source == "model" and result.marks == 0:
                result.notes.append(
                    "模型这一格没有主动标记——本格结果不能用于对比"
                    + "（标记来源是 2×2 的第二个变量，缺了就是空转）"
                )
            if sweep == "model_self" and not swept_now(events):
                result.notes.append(
                    "模型自管这一格没有主动请求清扫——本格结果不能用于对比"
                    + "（清扫决策是 2×2 的第一个变量，缺了就是空转）"
                )
            # 命中后检测器已经写过暂停事件，``detect_livelock`` 会去重返回空——
            # 计数必须看**已落账的暂停事件**（M4 复盘修复：原来恒报 0）。
            result.livelock_hits = len(
                [e for e in events if isinstance(e, CompactionPausedEvent)]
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

            swept = [e for e in events if isinstance(e, CompactionSummaryEvent)]
            if require_sweep and not swept:
                # 区分两种"没扫"，它们的含义完全不同：
                # ① 模型自管格：模型压根没请求清扫 → 自变量缺失，本格作废；
                # ② LazySweep 格：账没算过来（租金 < 买断价）→ 这是机制的**正确行为**，
                #    不是失效。但它确实意味着"这一格没体现清扫"，要在结论里如实说明。
                requested = bool(pending_model_requests(events))
                if sweep == "model_self":
                    result.notes.append(
                        "⚠ 模型自管格没有请求清扫——本格不能用于对比"
                        + "（清扫决策是自变量，缺了就是空转）。"
                    )
                elif requested:
                    result.notes.append(
                        "模型标记/请求了，但框架按账判定租金未达买断价，本任务内未清扫"
                        + "——这是 LazySweep 的正确行为，不是失效；"
                        + "但这一格没有体现清扫带来的成本差异。"
                    )
                else:
                    result.notes.append(
                        "⚠ 没有标记达到买断价，本任务内未发生清扫"
                        + "——这一格不能用于对比（清扫没发生，token 差异不来自压缩）。"
                    )

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M4-3 的 2×2 压缩实验")
    parser.add_argument("--cell", choices=sorted(CELLS), help="只跑一格")
    parser.add_argument("--task", default="T1", choices=["T1", "T2", "T3"])
    parser.add_argument("--all", action="store_true", help="跑全部任务 × 全部四格")
    parser.add_argument("--root", type=Path, default=Path("/tmp/meteor-m4-experiment"))
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument(
        "--allow-no-sweep",
        action="store_true",
        help="清扫未实现时也照跑（结果不可用于对比，仅调试剧本用）",
    )
    args = parser.parse_args(argv)

    cells = sorted(CELLS) if args.all else [args.cell or "A"]
    tasks = ["T1", "T2", "T3"] if args.all else [args.task]
    results: list[ExperimentResult] = []
    for task in tasks:
        for cell in cells:
            result = asyncio.run(
                run_cell(cell, task, root=args.root, require_sweep=not args.allow_no_sweep)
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
