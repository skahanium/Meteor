"""M6-9 skills 三条件实验：加载形态 × 验证范围（2×2）。

**这不是产品代码**——它是一次性实验脚本，跑完把结论写进 ADR-0021 即可。

矩阵：

| | 技能含"怎么验证做对了"一节 | 不含 |
|---|---|---|
| **tool result 加载**（`load_skill` 返回全文，可被 M4 标记 / 清扫） | A | B |
| **system section 注入**（全文拼进系统提示，稳定前缀、不可回收） | C | D |

**能测什么、不能测什么（结论里必须照抄）**：

* **能测**（假模型 + 抓包就够）：索引是否进了 ``ModelRequest.system``、
  ``load_skill`` 是否在工具表里、索引段与全文的 token 成本（带缓存拆分）、
  验证范围是否真的进了上下文、技能全文被清扫后重载是否命中 M4 活锁检测、
  生产装载器是否拒绝"缺验证一节"的技能；
* **不能测**（需要真实模型）：路由准确率、遵循率、完成率——
  假模型按剧本回话，**用假模型测遵循率是循环论证**。

**诚实性约定**：

* token 是 ``estimate_tokens`` 估算（4 字符 1 token），**只用于比较，不报绝对成本**；
  ``prompt_tokens`` / ``cached_tokens`` 是假模型按前缀模拟算出来的 usage；
* 每格**独立运行**（每次 ``run_cell`` 新建一个 ``FakeModel`` 与独立缓存账本、
  独立工作区）——缓存状态跨格泄漏会让成本结论失真（M4 的教训）；
* **A/B 两格用实验自带的等价接线**（索引段 + 同名同形状的 ``load_skill``），
  这样两格的唯一差别只有"有没有验证一节"——生产装载器会拒绝 B 格那种技能，
  这一点单独作为"格式约束是否生效"的度量报告；
* C/D 两格的"system section 注入"是**实验专用**的接线（生产只做 tool result）。

用法::

    pdm run python -m meteor.testing.skills_experiment --cell A --task T1
    pdm run python -m meteor.testing.skills_experiment --all    # 全部 3 任务 × 4 格
    pdm run python -m meteor.testing.skills_experiment --all --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.app.permissions import wire_permissions
from meteor.context import InMemoryLog
from meteor.model import ChatCompletionsProvider
from meteor.skills import Skill, render_skill_index
from meteor.skills.loading import SkillError, load_skill_file
from meteor.testing.capture import estimate_tokens
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.skill import LOAD_SKILL_SCHEMA
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    CompactionPausedEvent,
    CompactionSummaryEvent,
    SkillLoadedEvent,
    SystemSection,
    ToolResultEvent,
)

__all__ = [
    "CELLS",
    "ExperimentResult",
    "check_format_constraint",
    "run_cell",
    "main",
]

_SKILL_NAME = "fix-tests"
_SKILL_SUMMARY = "修测试时先看断言风格，再按清单验证"
_SKILL_BODY = (
    "修失败的测试：\n"
    "1. 先读现有测试的命名与断言风格，不要另起一套；\n"
    "2. 只改被测代码——除非测试本身写错了，那就在回复里说明再改测试；\n"
    "3. 修改用 edit_file 做精确匹配编辑，不要整文件重写；\n"
    "4. 改完把改动写回文件，并说明改了什么、为什么。\n"
)
_SKILL_VERIFICATION = (
    "\n## 怎么验证做对了\n\n"
    "1. 运行 `pdm run pytest -q`，新增与既有用例全部通过；\n"
    "2. 检查 diff：没有删掉任何断言，也没有跳过任何用例；\n"
    "3. 改动只涉及被测代码或确实写错的测试本身。\n"
)
#: 验证一节在上下文里出现的「指纹」——判断它有没有进请求就看这个。
VERIFICATION_MARKER = "怎么验证做对了"


@dataclass(frozen=True)
class Cell:
    """一个配置：加载形态（交点 / 自变量一）× 有没有验证范围一节（自变量二）。"""

    load: str  # "tool_result" | "system_section"
    verification: bool


#: 2×2 四格。
CELLS: dict[str, Cell] = {
    "A": Cell("tool_result", True),
    "B": Cell("tool_result", False),
    "C": Cell("system_section", True),
    "D": Cell("system_section", False),
}


def _skill_text(verification: bool) -> str:
    """技能全文：元信息头（只有 summary，名字用文件名）+ 正文 + 可选的验证一节。"""
    head = f"---\nsummary: {_SKILL_SUMMARY}\n---\n\n"
    return head + _SKILL_BODY + (_SKILL_VERIFICATION if verification else "")


def _skill(verification: bool, root: Path, cell_name: str) -> Skill:
    """实验用的技能对象（不经过生产装载器——B/D 两格本来就不合规）。

    目录按格隔离：``root/<cell>-skills/``——不让后一格把前一格的文件覆盖掉
    （磁盘上的内容与这一格的 ``Skill`` 必须一致，否则抓包里的 ``path`` 会指错文件）。
    """
    directory = root / f"{cell_name}-skills"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_SKILL_NAME}.md"
    text = _skill_text(verification)
    path.write_text(text, encoding="utf-8")
    return Skill(name=_SKILL_NAME, summary=_SKILL_SUMMARY, path=path, text=text)


def _make_raw_load_skill_tool(skill: Skill, *, verification: bool) -> Tool:
    """实验自带的 ``load_skill``：与生产的同名同形状，**不做格式校验**。

    生产装载器会拒绝"缺验证一节"的技能（B 格）——为了把"验证范围"这个自变量
    单独隔离出来，实验里用这个等价实现：它只把全文原样作为 tool result 返回。
    """

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        if str(args.get("name")) != skill.name:
            return ToolResult(
                content=f"错误：没有名为 {args.get('name')!r} 的技能。可用技能：{skill.name}",
                is_error=True,
            )
        if ctx.record is not None:
            ctx.record(
                SkillLoadedEvent(
                    agent_id=ctx.agent_id,
                    parent_id=ctx.parent_id,
                    name=skill.name,
                    bytes=skill.size_bytes,
                    has_verification=verification,
                )
            )
        return ToolResult(
            content=skill.text,
            metadata={"skill": skill.name, "path": skill.path, "bytes": skill.size_bytes},
        )

    return Tool(
        name="load_skill",
        description="读取一份技能说明书的全文（实验用等价实现，不做格式校验）。",
        parameters=LOAD_SKILL_SCHEMA,
        execute=execute,
        access=ToolAccess(action="read"),
    )


@dataclass
class ExperimentResult:
    """一格（配置 × 任务）的实验结果。"""

    cell: str
    load: str
    verification: bool
    task: str
    # -- 路由可达性 --
    index_in_system: bool = False
    fulltext_in_system: bool = False
    load_skill_available: bool = False
    skill_loads: int = 0
    # -- 成本（估算 + 假模型 usage）--
    index_tokens: int = 0
    full_tokens: int = 0
    system_tokens_total: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    steps: int = 0
    requests: int = 0
    # -- 验证范围 --
    verification_in_context: bool = False
    # -- 压缩 / 活锁 --
    skill_swept: bool = False
    swept_events: int = 0
    livelock_hits: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def cache_hit_rate(self) -> float:
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens else 0.0

    @property
    def system_per_request(self) -> int:
        """每次请求的 system 前缀 token（估算）——**加载形态的成本差异就落在这里**。"""
        return round(self.system_tokens_total / self.requests) if self.requests else 0

    @property
    def prompt_per_request(self) -> int:
        """每次请求的输入 token（假模型 usage）——跨格比较要看它，不看总量
        （两种加载形态的任务步数本来就不同：system section 省掉了 load_skill 那一步）。"""
        return round(self.prompt_tokens / self.requests) if self.requests else 0

    def describe(self) -> str:
        return (
            f"[{self.cell}] {self.task} | 加载={self.load} 验证={self.verification} "
            f"轮数={self.steps} 请求={self.requests} "
            f"索引={self.index_tokens}tok 全文={self.full_tokens}tok "
            f"system/请求={self.system_per_request}tok 输入/请求={self.prompt_per_request}tok "
            f"（缓存命中 {self.cache_hit_rate:.0%}）"
            f" 验证进上下文={'是' if self.verification_in_context else '否'}"
            f" 清扫={self.swept_events} 活锁={self.livelock_hits}"
        )


# --------------------------------------------------------------------------- #
# 剧本（模型怎么回）
# --------------------------------------------------------------------------- #


def _task_script(task: str, cell: Cell) -> list[dict[str, Any]]:
    """三个任务各一份剧本。

    **自变量必须隔离**：tool result 两格（A/B）先调 ``load_skill`` 再干活；
    system section 两格（C/D）技能全文已在系统提示里，剧本里**没有** ``load_skill``
    这一步（也没有这个工具）。T3 的标记 / 清扫只针对 ``load_skill`` 的结果——
    C/D 两格没有那条工具结果，自然不参与清扫。
    """
    use_tool = cell.load == "tool_result"
    replies: list[dict[str, Any]] = []

    if task == "T1":  # 按技能改一个文件
        if use_tool:
            replies.append(
                {"tool_calls": [{"id": "s1", "name": "load_skill",
                                 "arguments": {"name": _SKILL_NAME}}]}
            )
        replies.append(
            {"tool_calls": [{"id": "w1", "name": "write_file",
                             "arguments": {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}}]}
        )
        replies.append({"text": "已按技能修改 calc.py。"})
        return replies

    if task == "T2":  # 跑测试并按技能修
        if use_tool:
            replies.append(
                {"tool_calls": [{"id": "s1", "name": "load_skill",
                                 "arguments": {"name": _SKILL_NAME}}]}
            )
        replies.append(
            {"tool_calls": [{"id": "b1", "name": "bash",
                             "arguments": {"command": "echo tests-passed"}}]}
        )
        replies.append(
            {"tool_calls": [{"id": "e1", "name": "edit_file",
                             "arguments": {"path": "calc.py", "old": "return a + b",
                                           "new": "return a + b  # fixed"}}]}
        )
        replies.append({"text": "测试已通过，改动只动了被测代码。"})
        return replies

    # T3：多轮长对话后仍需技能（制造上下文增长 + 清扫 + 重载）
    if use_tool:
        replies.append(
            {"tool_calls": [{"id": "s1", "name": "load_skill",
                             "arguments": {"name": _SKILL_NAME}}]}
        )
    replies.extend(
        {"tool_calls": [{"id": f"r{i}", "name": "read_file",
                         "arguments": {"path": "small.py"}}]}
        for i in range(12)
    )
    if use_tool:
        # 技能用完了：标记并清扫它（两个工具必须在场才调）
        replies.append(
            {"tool_calls": [
                {"id": "m1", "name": "mark_context",
                 "arguments": {"tool_call_id": "s1", "reason": "修完了，太长的说明书用不上了"}},
                {"id": "sw1", "name": "sweep_context",
                 "arguments": {"tool_call_ids": ["s1"], "reason": "修完了，清掉说明书"}},
            ]}
        )
        # 之后模型又需要它了——重载一次，看会不会命中活锁检测
        replies.append(
            {"tool_calls": [{"id": "s2", "name": "load_skill",
                             "arguments": {"name": _SKILL_NAME}}]}
        )
    replies.append({"text": "长对话里的任务也完成了。"})
    return replies


def _prepare_workspace(task: str, cell_name: str, root: Path) -> Path:
    """每格独立工作区，避免一格的写入影响下一格。"""
    workspace = root / f"{cell_name}-{task}"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (workspace / "small.py").write_text("x = 1\n", encoding="utf-8")
    return workspace


def _system_text(capture: Any) -> str:
    for message in capture.request["messages"]:
        if message.get("role") == "system":
            return str(message.get("content", ""))
    return ""


def _all_messages_text(capture: Any) -> str:
    return json.dumps(capture.request["messages"], ensure_ascii=False)


def _build_spec(cell: Cell, workspace: Path, skill: Skill) -> AgentSpec:
    """按格子装配规格：索引段 / 全文段。"""
    spec = AgentSpec(
        name="root",
        model="m",
        boundary=Boundary(workspace=workspace),
        budget=Budget(max_steps=40),
    )
    if cell.load == "tool_result":
        # 与生产 `wire_skills` 同款：索引段追加在 system_sections 末尾。
        section = SystemSection(name="skills", content=render_skill_index((skill,)))
        return replace(spec, system_sections=(section,))
    # 实验专用的"system section 注入"：全文进稳定前缀，没有索引、也没有 load_skill。
    return replace(
        spec,
        system_sections=(SystemSection(name="skill_fulltext", content=skill.text),),
    )


async def run_cell(cell: str, task: str, *, root: Path) -> ExperimentResult:
    """跑一格配置的一个任务，返回度量结果（每格独立 FakeModel = 显式重置缓存模拟）。"""
    config = CELLS[cell]
    workspace = _prepare_workspace(task, cell, root)
    skill = _skill(config.verification, root, cell)
    script = parse_replies(_task_script(task, config))

    result = ExperimentResult(cell=cell, load=config.load, verification=config.verification,
                              task=task)
    result.index_tokens = (
        estimate_tokens(render_skill_index((skill,))) if config.load == "tool_result" else 0
    )
    result.full_tokens = estimate_tokens(skill.text)

    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            tools = create_builtin_registry()
            if config.load == "tool_result":
                tools.register(_make_raw_load_skill_tool(skill, verification=config.verification))
            agent = AgentHandle(
                id="root",
                spec=_build_spec(config, workspace, skill),
                model=provider,
                tools=tools,
                log=InMemoryLog(),
            )
            wire_permissions(agent)
            agent.add_user_message(f"任务 {task}")

            result.load_skill_available = "load_skill" in agent.tools
            run_result = await run_agent(agent)

            events = agent.log.events_for("root")
            result.steps = run_result.steps
            result.skill_loads = len([e for e in events if isinstance(e, SkillLoadedEvent)])
            swept_seqs: set[int] = set()
            for event in events:
                if isinstance(event, CompactionSummaryEvent):
                    result.swept_events += 1
                    swept_seqs.update(event.swept_seqs)
            result.livelock_hits = len(
                [e for e in events if isinstance(e, CompactionPausedEvent)]
            )
            result.skill_swept = any(
                isinstance(e, ToolResultEvent)
                and e.name == "load_skill"
                and e.seq in swept_seqs
                for e in events
            )

            captures = fake.captures
            if captures:
                first_system = _system_text(captures[0])
                last_request = _all_messages_text(captures[-1])
                result.index_in_system = "可用技能" in first_system
                result.fulltext_in_system = _SKILL_BODY.strip().splitlines()[0] in first_system
                result.verification_in_context = VERIFICATION_MARKER in last_request
                result.system_tokens_total = sum(
                    estimate_tokens(_system_text(c)) for c in captures
                )
            result.requests = len(captures)
            for capture in captures:
                usage = capture.usage
                result.prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
                details = usage.get("prompt_tokens_details")
                cached = details.get("cached_tokens") if isinstance(details, dict) else None
                result.cached_tokens += int(cached or 0)

    # 前置检查：任务太短没真的加载过技能，这一格就是空转。
    if config.load == "tool_result" and result.skill_loads == 0:
        result.notes.append("⚠ 这一格没有触发任何 load_skill——实验空转，结果不能用于对比")
    if config.load == "tool_result" and result.index_in_system is False:
        result.notes.append("⚠ 索引段不在请求里——路由不可达，结果不能用于对比")
    if task == "T3" and config.load == "tool_result" and result.swept_events == 0:
        result.notes.append("⚠ T3 没有发生清扫——压缩交互无可观察")
    if task == "T3" and config.load == "tool_result" and result.skill_swept is False:
        result.notes.append("T3 清扫发生了，但被清的不是 load_skill 的结果——检查剧本")
    if task == "T3" and config.load == "tool_result" and result.livelock_hits == 0:
        result.notes.append(
            "重载了一次被清扫的技能，但没有命中活锁检测——"
            + "现检测器只认 read_file 的结果（metadata.path 精确匹配），不认 load_skill"
        )
    return result


def check_format_constraint(root: Path) -> dict[str, Any]:
    """格式约束是否生效：生产装载器接受带验证一节的技能、拒绝缺那一节的。"""
    directory = root / "format-check"
    directory.mkdir(parents=True, exist_ok=True)
    verified = directory / f"{_SKILL_NAME}.md"
    verified.write_text(_skill_text(True), encoding="utf-8")
    load_skill_file(verified)  # 不合规会抛 SkillError——抛了就是"拒绝"，不 bool() 它
    accepted = True

    unverified = directory / f"{_SKILL_NAME}-kv.md"
    unverified.write_text(_skill_text(False), encoding="utf-8")
    rejected = False
    reason = ""
    try:
        load_skill_file(unverified)
    except SkillError as exc:
        rejected = True
        reason = str(exc)
    return {
        "verified_accepted": accepted,
        "unverified_rejected": rejected,
        "reason": reason,
    }


def _print_summary(results: list[ExperimentResult]) -> None:
    """把四格放在一起看：每个任务一行，四格并排。"""
    tasks = sorted({r.task for r in results})
    print("\n== 汇总（估算 token 为 estimate_tokens，4 字符 1 token；usage 来自假模型）==")
    for task in tasks:
        rows = {r.cell: r for r in results if r.task == task}
        parts = []
        for cell in sorted(rows):
            r = rows[cell]
            parts.append(
                f"{cell}: system/请求={r.system_per_request} 输入/请求={r.prompt_per_request} "
                + f"缓存={r.cache_hit_rate:.0%} 验证={'是' if r.verification_in_context else '否'}"
                + f" 清扫={r.swept_events} 活锁={r.livelock_hits}"
            )
        print(f"  {task} | " + " | ".join(parts))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M6-9 skills 三条件实验（2×2）")
    parser.add_argument("--cell", choices=sorted(CELLS), help="只跑一格")
    parser.add_argument("--task", default="T1", choices=["T1", "T2", "T3"])
    parser.add_argument("--all", action="store_true", help="跑全部 3 任务 × 4 格")
    parser.add_argument("--root", type=Path, default=Path("/tmp/meteor-m6-skills"))
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    cells = sorted(CELLS) if args.all else [args.cell or "A"]
    tasks = ["T1", "T2", "T3"] if args.all else [args.task]
    results: list[ExperimentResult] = []
    for task in tasks:
        for cell in cells:
            result = asyncio.run(run_cell(cell, task, root=args.root))
            results.append(result)
            if not args.json:
                print(result.describe())
                for note in result.notes:
                    print(f"    注：{note}")

    constraint = check_format_constraint(args.root)
    if args.json:
        print(json.dumps(
            {"results": [asdict(r) for r in results], "format_constraint": constraint},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(
            f"\n格式约束：带验证一节 {'被接受' if constraint['verified_accepted'] else '被拒'}"
            + f"；缺验证一节 {'被拒绝' if constraint['unverified_rejected'] else '被接受'}"
            + (f"（{constraint['reason']}）" if constraint["reason"] else "")
        )
        _print_summary(results)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
