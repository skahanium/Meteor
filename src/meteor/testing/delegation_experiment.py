"""M7-15 委派成本实验：委派 vs 直做（2×2 + 直做基线）。

**这不是产品代码**——它是一次性实验脚本，跑完把结论写进 ADR-0023 即可。

矩阵（自变量一：委派还是直做；自变量二：结论写成三段还是只写结果）：

| | 三段（结果 + 关键依据 + 改动清单） | 只写结果 |
|---|---|---|
| **委派**（父调 ``delegate``，子跑完回传） | A | B |
| **直做**（父自己跑同样的工具序列） | D | C |

三个任务（**两格的工具序列与工作量必须相同**）：

* ``T1`` 读很多文件后写一份总结——8 份材料分两批读；
* ``T2`` 改一个文件并自跑测试——写 ``calc.py`` 再跑一条自测命令（改动清单必须非空）；
* ``T3`` 两件互相独立的事并行做——两个子智能体（委派格）或两批读（直做格）。

**能测什么、不能测什么（结论里必须照抄）**：

* **能测**（模型桩 + 请求记录就够）：交接税的 token 成本（父输入 token / 请求数）、
  上下文隔离是否真省 token（父末次请求的消息数与字符数、子读到的材料有没有进父请求）、
  回传格式的开销（回传字节数与估算 token）、模型往返次数；
* **不能测**（需要真实模型）：**完成率、遵循率、路由准确率**——模型桩按剧本回话，
  用它测"委派有没有用"是循环论证。这三个数必须写"待真实后端验证"。

**诚实性约定**：

* **token 一律是估算，不是实测**：``usage``（``prompt_tokens`` / ``cached_tokens`` /
  ``cache_creation_tokens`` / ``completion_tokens``）是**模型桩按前缀模拟**出来的账本，
  而它本身就是用 ``estimate_tokens``（**4 字符 1 token**）算出来的（见
  ``testing/scripted.py::estimate_step_usage``）——**只用于比较，不报绝对成本**；
  真正**实测**的只有量出来的量：字节数、消息条数、请求次数、派生次数、隔离是否成立；
* **缓存拆分必须一起看**：只看总量会让成本结论的符号或量级失真（ADR-0014 的教训），
  所以结果里同时给"总量"与"未命中（``cache_creation``）"两个口径；
* 每格**独立目录 + 独立模型桩**（``run_cell`` 每次新建 ``ScriptedProvider`` 与工作区，
  跑之前清掉该格目录里的残留）——缓存状态跨格泄漏会让成本结论失真（M6-9 的教训）；
* 四格用**同一张工具表**（``default_tool_registry()``，含 ``delegate``）——直做格只是剧本里
  不调 ``delegate``，工具说明书前缀必须一样，否则输入 token 的差里混进了工具表的差；
* B 格的"只回结果"是**实验专用接线**（临时替换 ``meteor.agent.delegate.format_return``），
  生产没有这个开关；D 格的"父自己写三段"用**同一套** ``collect_evidence`` /
  ``collect_changes`` / ``format_return`` 从父自己的事件算出来，不是手写的；
* **直做格没有"隔离"这回事**（父自己读了材料），所以 ``isolation_ok`` 在直做格是
  ``None``（不适用），只有委派格才有真值——不要把它当成"12 格全部成立"。

**抖动源**（跨机器 / 跨格比较时必须记住，见 :data:`JITTER_SOURCES`）。

用法::

    pdm run python -m meteor.testing.delegation_experiment --all
    pdm run python -m meteor.testing.delegation_experiment --cell A --task T1
    pdm run python -m meteor.testing.delegation_experiment --all --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import shutil
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.agent import delegate as delegate_module
from meteor.app.tool_wiring import default_tool_registry
from meteor.context import InMemoryLog
from meteor.permission import PermissionEngine
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.testing.capture import estimate_tokens
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.types import (
    AgentSpawnedEvent,
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Budget,
    ModelRequest,
    ToolResultEvent,
)

__all__ = [
    "CELLS",
    "Cell",
    "ExperimentResult",
    "JITTER_SOURCES",
    "TASKS",
    "main",
    "run_cell",
]

#: 抖动源——结论里必须一起写。
JITTER_SOURCES: tuple[str, ...] = (
    "工作区路径会进系统提示的 environment 段：四格的目录名等长（A-T1 / B-T1 / C-T1 / D-T1）"
    + "所以彼此可比；换一个根目录或换一台机器，路径长度一变，所有 token 数会整体平移"
    + "——文档里的数字用默认根 /tmp/meteor-m7-delegation 复现。",
    "写隔离让路径长度不同：子写 .meteor/agents/<id>/calc.py、父写 calc.py（+21 字符），"
    + "T2 的自测命令里子还要多一段 sys.path 前缀（+64 字符）——两条命令在子的 3 次请求里"
    + "各被重发一次，量级约几十个估算 token（T2 多付的 1% 上下），不改变结论方向。",
    "自测命令用 sys.executable（解释器绝对路径随机器变化）——跨机器不可比，同一台机器重跑逐字相同。",
    "T3 委派格的两个子并发跑，共享日志里事件交错；本实验只汇总按 agent 分组的量"
    + "（usage、请求数、末次请求的消息数），不依赖交错顺序。",
    "实验用「全部批准」的审批器：判定结论不进上下文，但它让 bash 不卡住——"
    + "真实会话里这一步可能变成一次人工等待（时间成本，本实验不测）。",
    "D 格要多跑一遍干跑（独立目录 <格>-<任务>-dry）才能用父自己的事件算出三段；"
    + "干跑的数字不进结论，但它的目录名长 4 字符，路径长度与正式跑不同。",
)


@dataclass(frozen=True)
class Cell:
    """一格配置：委派还是直做 × 结论写成三段还是只写结果。"""

    delegate: bool
    three_part: bool


#: 2×2 四格。
CELLS: dict[str, Cell] = {
    "A": Cell(delegate=True, three_part=True),
    "B": Cell(delegate=True, three_part=False),
    "C": Cell(delegate=False, three_part=False),
    "D": Cell(delegate=False, three_part=True),
}

#: 三个任务。
TASKS: tuple[str, ...] = ("T1", "T2", "T3")

_NOTE_COUNT = 8
_NOTE_LINES = 24
_MARKER_PREFIX = "SECRET"
_BROKEN_CALC = "def add(a, b):\n    return a - b\n"
_FIXED_CALC = "def add(a, b):\n    return a + b\n"

# -- 任务说明与结论（**四格逐字相同**，差别只在怎么得到它） ------------------- #

_T1_TASK = "读 notes/01.md 到 notes/08.md 共 8 份材料，然后写一份总结。"
_T2_TASK = "把 calc.py 改成正确的实现，并自己跑一遍测试确认它通过。"
_T3_TASK_A = "读 notes/01.md 到 notes/04.md，写出这 4 份材料的主题。"
_T3_TASK_B = "读 notes/05.md 到 notes/08.md，写出这 4 份材料的主题。"

_T1_RESULT = "8 份材料的共同主题：交接税来自把中间过程带回父上下文；只在需要隔离或并行时才委派。"
_T2_RESULT = "calc.py 已修好并自测通过（add(1, 2) == 3）。"
_T3_RESULT_A = "前 4 份材料的主题：交接税。"
_T3_RESULT_B = "后 4 份材料的主题：回传格式。"
_T3_RESULT = "两件独立的事都完成了：前半部分讲交接税，后半部分讲回传格式。"


def _conclusion(task: str) -> str:
    """父的最终结论（四格逐字相同）。"""
    if task == "T1":
        return _T1_RESULT
    if task == "T2":
        return _T2_RESULT
    return _T3_RESULT


def _user_prompt(task: str) -> str:
    """根智能体收到的用户消息（四格逐字相同——差别只在模型怎么完成它）。"""
    if task == "T1":
        return "读 notes/01.md 到 notes/08.md 共 8 份材料，然后写一份总结。"
    if task == "T2":
        return "把 calc.py 改成正确的实现，并自己跑一遍测试确认它通过。"
    return "notes/ 下有 8 份材料，前 4 份与后 4 份是两件互相独立的事，分别写出它们的主题。"


def _child_ids(task: str) -> tuple[str, ...]:
    """委派格会派生的子 id（``_allocate_child_id`` 按 spec 名字确定性分配）。"""
    if task == "T1":
        return ("reader",)
    if task == "T2":
        return ("fixer",)
    return ("worker-a", "worker-b")


def _marker(task: str, index: int) -> str:
    """材料里的内部标记——**只有读过材料的智能体才会看到它**（隔离的结构性证据）。"""
    return f"{_MARKER_PREFIX}-{task}-{index:02d}"


def _note_text(task: str, index: int) -> str:
    lines = [f"# 材料 {index:02d}", ""]
    lines.extend(
        f"- 观察 {n:02d}：{task} 的第 {index} 份材料里第 {n} 条记录。"
        for n in range(1, _NOTE_LINES - 1)
    )
    lines.append(f"- 内部标记：{_marker(task, index)}")
    return "\n".join(lines) + "\n"


def _prepare_workspace(task: str, name: str, root: Path) -> Path:
    """每格独立工作区（**内容逐字相同**，只有目录名不同）。

    跑之前清掉这一格目录里的残留（``.meteor/`` 私有目录与上一轮的 ``notes/``）——
    同一个根目录反复跑、或换了子 id 之后，残留会混进改动清单与读到的材料。
    只清"看起来是本实验建的"目录（带 ``notes/`` 或 ``.meteor/``），不碰别的。
    """
    workspace = root / name
    if (workspace / "notes").is_dir() or (workspace / ".meteor").exists():
        shutil.rmtree(workspace)
    notes = workspace / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    for index in range(1, _NOTE_COUNT + 1):
        (notes / f"{index:02d}.md").write_text(_note_text(task, index), encoding="utf-8")
    (workspace / "calc.py").write_text(_BROKEN_CALC, encoding="utf-8")
    return workspace


def _self_check_command(module_dir: str | None) -> str:
    """T2 的自测命令：真的 import 刚写的 ``calc.py`` 并断言。

    子智能体写的是私有目录里的文件，所以命令里多一段 ``sys.path`` 前缀——
    这是写隔离的必然结果，记进 :data:`JITTER_SOURCES`。
    """
    prelude = ""
    if module_dir is not None:
        prelude = f"import sys; sys.path.insert(0, {module_dir!r}); "
    code = prelude + "import calc; assert calc.add(1, 2) == 3; print('tests-passed')"
    # ``-B``：不写 ``__pycache__``。M7-16 起生产侧 ``scan_private_dir`` 已经排除缓存目录
    # （见 ADR-0024），这里保留 ``-B`` 只是让改动清单在任何版本上都只剩任务自己的产物。
    return f"{shlex.quote(sys.executable)} -B -c {shlex.quote(code)}"


# --------------------------------------------------------------------------- #
# 剧本（模型怎么回）
# --------------------------------------------------------------------------- #


def _reads(prefix: str, indexes: Sequence[int]) -> dict[str, Any]:
    """一批 ``read_file`` 调用（同一批 = 一次模型往返里的并行工具调用）。"""
    return {
        "tool_calls": [
            {
                "id": f"{prefix}-{index:02d}",
                "name": "read_file",
                "arguments": {"path": f"notes/{index:02d}.md"},
            }
            for index in indexes
        ]
    }


def _delegate_call(call_id: str, name: str, task: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": "delegate",
        "arguments": {"spec": {"name": name}, "task": task},
    }


def _child_script(child_id: str, task: str) -> list[dict[str, Any]]:
    """子智能体的剧本——**直做格的父跑的是同一串工具调用**。"""
    if task == "T1":
        return [_reads("r1", (1, 2, 3, 4)), _reads("r2", (5, 6, 7, 8)), {"text": _T1_RESULT}]
    if task == "T2":
        return [
            {
                "tool_calls": [
                    {
                        "id": "w1",
                        "name": "write_file",
                        "arguments": {
                            "path": f".meteor/agents/{child_id}/calc.py",
                            "content": _FIXED_CALC,
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "b1",
                        "name": "bash",
                        "arguments": {"command": _self_check_command(f".meteor/agents/{child_id}")},
                    }
                ]
            },
            {"text": _T2_RESULT},
        ]
    if child_id == "worker-a":
        return [_reads("a", (1, 2, 3, 4)), {"text": _T3_RESULT_A}]
    return [_reads("b", (5, 6, 7, 8)), {"text": _T3_RESULT_B}]


def _parent_script(task: str, *, delegate: bool, final_text: str) -> list[dict[str, Any]]:
    """父的剧本：委派格只调 ``delegate``；直做格把子要做的工具序列原样自己做一遍。"""
    if delegate:
        if task == "T1":
            calls = [_delegate_call("d1", "reader", _T1_TASK)]
        elif task == "T2":
            calls = [_delegate_call("d1", "fixer", _T2_TASK)]
        else:
            calls = [
                _delegate_call("d1", "worker-a", _T3_TASK_A),
                _delegate_call("d2", "worker-b", _T3_TASK_B),
            ]
        return [{"tool_calls": calls}, {"text": final_text}]
    if task == "T1":
        return [_reads("r1", (1, 2, 3, 4)), _reads("r2", (5, 6, 7, 8)), {"text": final_text}]
    if task == "T2":
        return [
            {
                "tool_calls": [
                    {
                        "id": "w1",
                        "name": "write_file",
                        "arguments": {"path": "calc.py", "content": _FIXED_CALC},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "b1",
                        "name": "bash",
                        "arguments": {"command": _self_check_command(None)},
                    }
                ]
            },
            {"text": final_text},
        ]
    return [_reads("a", (1, 2, 3, 4)), _reads("b", (5, 6, 7, 8)), {"text": final_text}]


@contextmanager
def _result_only_return(enabled: bool) -> Generator[None]:
    """B 格的实验专用接线：把 ``format_return`` 临时换成"只回结果"。

    生产没有这个开关——``format_return`` 是模块级函数，替换它不需要改产品代码，
    跑完原样恢复（``finally``）。
    """
    if not enabled:
        yield
        return
    original = delegate_module.format_return

    def _result_only(
        result_text: str,
        evidence: tuple[str, ...],
        changes: tuple[str, ...],
    ) -> str:
        return result_text.strip() or "（子智能体没有返回文本）"

    delegate_module.format_return = _result_only
    try:
        yield
    finally:
        delegate_module.format_return = original


class _ApproveAll:
    """实验用审批器：一律批准（判定结论不进上下文，只为让 bash 不卡住）。"""

    name = "approve-all"

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(approved=True, targets=request.targets, approver=self.name)


# --------------------------------------------------------------------------- #
# 度量
# --------------------------------------------------------------------------- #


@dataclass
class ExperimentResult:
    """一格（配置 × 任务）的实验结果。

    **token 字段一律是估算**（模型桩按前缀模拟 + ``estimate_tokens``，4 字符 1 token），
    只用于比较；**实测**的只有字节数、消息条数、请求次数、派生次数与隔离是否成立。
    """

    cell: str
    task: str
    delegate: bool
    three_part: bool
    # -- 前置校验（不成立则这一格是空转）--
    spawned: int = 0
    child_ids: tuple[str, ...] = ()
    changes: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    #: 委派格才有真值；**直做格是 ``None``（不适用）**——父自己读了材料，没有"隔离"这回事。
    isolation_ok: bool | None = None
    # -- 父侧（usage 来自模型桩按前缀模拟 = 估算）--
    parent_requests: int = 0
    parent_prompt_tokens: int = 0
    parent_cached_tokens: int = 0
    parent_cache_creation_tokens: int = 0
    parent_completion_tokens: int = 0
    parent_messages_last: int = 0
    parent_context_chars_last: int = 0
    # -- 子侧（单独记，不混进父的账）--
    child_requests: int = 0
    child_prompt_tokens: int = 0
    child_cached_tokens: int = 0
    child_cache_creation_tokens: int = 0
    child_completion_tokens: int = 0
    # -- 回传 / 结论 --
    #: ``"delegate_return"``（委派格：父拿到的工具结果）或 ``"final_reply"``
    #: （直做格：父的最后一句回复）——两者**同名不同义**，消费 JSON 时要看这个字段。
    return_kind: str = "delegate_return"
    returns: int = 0
    return_bytes: int = 0
    return_tokens: int = 0
    return_three_part: bool = False
    steps: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def tree_prompt_tokens(self) -> int:
        """整棵树的输入 token（父 + 子）——委派的**总**成本（估算）。"""
        return self.parent_prompt_tokens + self.child_prompt_tokens

    @property
    def parent_uncached_tokens(self) -> int:
        """父的**未命中**输入 token（真实计价口径下更接近成本）。"""
        return max(0, self.parent_prompt_tokens - self.parent_cached_tokens)

    @property
    def child_uncached_tokens(self) -> int:
        return max(0, self.child_prompt_tokens - self.child_cached_tokens)

    @property
    def tree_uncached_tokens(self) -> int:
        """整棵树的未命中输入 token——只看总量会低估委派的代价（ADR-0014 的教训）。"""
        return self.parent_uncached_tokens + self.child_uncached_tokens

    @property
    def parent_cache_hit_rate(self) -> float:
        return self.parent_cached_tokens / self.parent_prompt_tokens if self.parent_prompt_tokens else 0.0

    @property
    def parent_prompt_per_request(self) -> int:
        return round(self.parent_prompt_tokens / self.parent_requests) if self.parent_requests else 0

    def describe(self) -> str:
        mode = "委派" if self.delegate else "直做"
        shape = "三段" if self.three_part else "只结果"
        if self.isolation_ok is None:
            isolation = " 隔离=不适用"
        else:
            isolation = f" 隔离={'成立' if self.isolation_ok else '不成立'}"
        return (
            f"[{self.cell}] {self.task} | {mode}+{shape}"
            f" 父请求={self.parent_requests} 父输入={self.parent_prompt_tokens}tok"
            f"（未命中 {self.parent_uncached_tokens}，缓存 {self.parent_cache_hit_rate:.0%}）"
            f"父输出={self.parent_completion_tokens}tok"
            f" 父末次消息={self.parent_messages_last} 条/{self.parent_context_chars_last} 字"
            f" 子请求={self.child_requests} 子输入={self.child_prompt_tokens}tok"
            f"（未命中 {self.child_uncached_tokens}）子输出={self.child_completion_tokens}tok"
            f" 树输入={self.tree_prompt_tokens}tok（未命中 {self.tree_uncached_tokens}）"
            f" {self.return_kind}={self.return_bytes}B/{self.return_tokens}tok"
            f" 依据={len(self.evidence)} 改动={len(self.changes)}{isolation}"
        )


@dataclass
class _Raw:
    """一格跑完的原始产物（D 格要用父自己的事件算三段）。"""

    result: ExperimentResult
    parent_events: tuple[Any, ...]
    workspace: Path


def _request_text(request: ModelRequest) -> str:
    """一次请求里全部消息的可见文本（含工具结果）——隔离断言与字符数用。"""
    parts: list[str] = []
    for message in request.messages:
        parts.append(message.text)
        parts.extend(block.content for block in message.tool_results)
    return "\n".join(parts)


async def _run_once(
    cell_name: str,
    task: str,
    config: Cell,
    *,
    workspace: Path,
    final_text: str,
) -> _Raw:
    """跑一遍（独立工作区 + 独立模型桩），把度量读出来。"""
    scripts: dict[str, list[Any]] = {
        "root": parse_replies(
            _parent_script(task, delegate=config.delegate, final_text=final_text)
        )
    }
    if config.delegate:
        for child_id in _child_ids(task):
            scripts[child_id] = parse_replies(_child_script(child_id, task))
    provider = ScriptedProvider(scripts)

    agent = AgentHandle(
        id="root",
        spec=AgentSpec(
            name="root",
            model="m",
            boundary=Boundary(workspace=workspace),
            budget=Budget(max_steps=40),
            max_depth=3,
        ),
        model=provider,
        tools=default_tool_registry(),
        log=InMemoryLog(),
    )
    agent.engine = PermissionEngine(boundary=agent.spec.boundary)
    agent.approver = _ApproveAll()
    agent.add_user_message(_user_prompt(task))

    with _result_only_return(config.delegate and not config.three_part):
        run_result = await run_agent(agent)

    all_events = agent.log.all_events()
    parent_events = agent.log.events_for("root")
    result = ExperimentResult(
        cell=cell_name,
        task=task,
        delegate=config.delegate,
        three_part=config.three_part,
    )
    result.steps = run_result.steps

    for event in all_events:
        if isinstance(event, AgentSpawnedEvent):
            result.spawned += 1
            result.child_ids += (event.child_id,)
        elif isinstance(event, AssistantMessageEvent):
            usage = event.usage
            if event.agent_id == "root":
                result.parent_prompt_tokens += usage.prompt_tokens
                result.parent_cached_tokens += usage.cached_tokens
                result.parent_cache_creation_tokens += usage.cache_creation_tokens
                result.parent_completion_tokens += usage.completion_tokens
            else:
                result.child_prompt_tokens += usage.prompt_tokens
                result.child_cached_tokens += usage.cached_tokens
                result.child_cache_creation_tokens += usage.cache_creation_tokens
                result.child_completion_tokens += usage.completion_tokens
    # 并发委派时派生顺序取决于调度——排序后同一格重跑才能逐字段相同。
    result.child_ids = tuple(sorted(result.child_ids))

    requests = provider.requests
    root_requests = requests.get("root", [])
    result.parent_requests = len(root_requests)
    result.child_requests = sum(len(items) for aid, items in requests.items() if aid != "root")
    if root_requests:
        last = root_requests[-1].request
        result.parent_messages_last = len(last.messages)
        result.parent_context_chars_last = len(_request_text(last))

    failed_returns: list[ToolResultEvent] = []
    child_ids: set[str] = set()
    if config.delegate:
        returns = [
            event
            for event in parent_events
            if isinstance(event, ToolResultEvent) and event.name == "delegate"
        ]
        contents = [event.result.content for event in returns]
        result.return_kind = "delegate_return"
        result.returns = len(contents)
        result.return_bytes = sum(len(content.encode("utf-8")) for content in contents)
        failed_returns = [event for event in returns if event.result.is_error]
        child_ids = {
            event.child_id for event in parent_events if isinstance(event, AgentSpawnedEvent)
        }
        result.return_tokens = estimate_tokens("\n".join(contents)) if contents else 0
        result.return_three_part = bool(contents) and all(
            "evidence:" in content and "changes:" in content for content in contents
        )
        result.changes = tuple(
            str(item)
            for event in returns
            for item in ((event.result.metadata or {}).get("changes") or ())
        )
        result.evidence = tuple(
            str(item)
            for event in returns
            for item in ((event.result.metadata or {}).get("evidence") or ())
        )
        parent_text = "\n".join(_request_text(item.request) for item in root_requests)
        result.isolation_ok = not any(
            _marker(task, index) in parent_text for index in range(1, _NOTE_COUNT + 1)
        )
    else:
        result.return_kind = "final_reply"
        result.returns = 1
        result.return_bytes = len(final_text.encode("utf-8"))
        result.return_tokens = estimate_tokens(final_text)
        result.return_three_part = "evidence:" in final_text and "changes:" in final_text
        result.changes = delegate_module.collect_changes(parent_events, workspace=workspace)
        result.evidence = delegate_module.collect_evidence(parent_events, workspace=workspace)
        # 直做格没有"隔离"这回事：父自己读了材料。留 ``None``（不适用），
        # 免得 JSON 消费方把一个恒真的 true 当成"直做也隔离了"。
        result.isolation_ok = None

    # -- 前置检查：没真的委派 / 改动清单为空 / 隔离不成立，这一格就是空转 -- #
    if config.delegate and result.spawned == 0:
        result.notes.append("⚠ 这一格没有真的委派——实验空转，结果不能用于对比")
    if config.delegate and result.child_requests == 0:
        result.notes.append("⚠ 子智能体没有发出任何模型请求——剧本或派生有问题")
    if config.delegate and result.returns == 0:
        result.notes.append("⚠ 父没有拿到任何 delegate 工具结果")
    if config.delegate and failed_returns:
        result.notes.append(
            f"⚠ 有 {len(failed_returns)} 次委派以失败收尾（子智能体出错或被取消）——"
            + "这一格的数字不代表成功的委派"
        )
    if config.delegate and result.spawned != len(child_ids):
        result.notes.append("⚠ 派生次数与被派生的子智能体数不一致——剧本或派生有问题")
    if config.delegate and result.isolation_ok is False:
        result.notes.append("⚠ 父的请求里出现了子读到的材料内容——上下文隔离没有成立")
    if task == "T2" and not result.changes:
        result.notes.append("⚠ T2 的改动清单为空——写隔离或写入没有生效")
    return _Raw(result=result, parent_events=parent_events, workspace=workspace)


async def run_cell(cell: str, task: str, *, root: Path) -> ExperimentResult:
    """跑一格配置的一个任务（每格独立目录 + 独立模型桩，缓存状态不跨格泄漏）。"""
    config = CELLS.get(cell)
    if config is None:
        raise ValueError(f"没有 {cell!r} 这一格（可用：{sorted(CELLS)}）")
    if task not in TASKS:
        raise ValueError(f"没有 {task!r} 这个任务（可用：{list(TASKS)}）")
    if config.delegate or not config.three_part:
        workspace = _prepare_workspace(task, f"{cell}-{task}", root)
        raw = await _run_once(
            cell, task, config, workspace=workspace, final_text=_conclusion(task)
        )
        return raw.result

    # D 格：父自己写三段。先在**独立的干跑目录 + 独立模型桩**里按 C 格跑一遍直做，
    # 用父自己的事件算出依据与改动清单（与委派路径同一套函数），再渲染成三段。
    dry_workspace = _prepare_workspace(task, f"{cell}-{task}-dry", root)
    dry = await _run_once(
        cell,
        task,
        Cell(delegate=False, three_part=False),
        workspace=dry_workspace,
        final_text=_conclusion(task),
    )
    evidence = delegate_module.collect_evidence(dry.parent_events, workspace=dry_workspace)
    changes = delegate_module.collect_changes(dry.parent_events, workspace=dry_workspace)
    report = delegate_module.format_return(_conclusion(task), evidence, changes)

    workspace = _prepare_workspace(task, f"{cell}-{task}", root)
    raw = await _run_once(cell, task, config, workspace=workspace, final_text=report)
    return raw.result


def _print_summary(results: list[ExperimentResult]) -> None:
    """把四格放在一起看：每个任务一行，四格并排。"""
    tasks = sorted({item.task for item in results})
    print(
        "\n== 汇总（token **全部是估算**：模型桩按前缀模拟 + estimate_tokens，4 字符 1 token，"
        + "只用于比较；字节数 / 消息条数 / 请求次数是实测）=="
    )
    for task in tasks:
        rows = {item.cell: item for item in results if item.task == task}
        parts = []
        for cell in sorted(rows):
            item = rows[cell]
            parts.append(
                f"{cell}: 父输入={item.parent_prompt_tokens}tok"
                + f"（未命中 {item.parent_uncached_tokens}）/{item.parent_requests}次"
                + f" 子输入={item.child_prompt_tokens}tok"
                + f" 树合计={item.tree_prompt_tokens}tok（未命中 {item.tree_uncached_tokens}）"
                + f" 父末次消息={item.parent_messages_last}"
                + f" {item.return_kind}={item.return_bytes}B"
            )
        print(f"  {task} | " + " | ".join(parts))
    print("\n== 抖动源 ==")
    for source in JITTER_SOURCES:
        print(f"  - {source}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M7-15 委派成本实验（委派 vs 直做）")
    parser.add_argument("--cell", choices=sorted(CELLS), help="只跑一格")
    parser.add_argument("--task", choices=list(TASKS), help="只跑一个任务")
    parser.add_argument("--all", action="store_true", help="跑全部 3 任务 × 4 格")
    parser.add_argument("--root", type=Path, default=Path("/tmp/meteor-m7-delegation"))
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    cells = [args.cell] if args.cell is not None else sorted(CELLS)
    tasks = [args.task] if args.task is not None else list(TASKS)
    if args.all:
        cells = sorted(CELLS)
        tasks = list(TASKS)

    results: list[ExperimentResult] = []
    for task in tasks:
        for cell in cells:
            result = asyncio.run(run_cell(cell, task, root=args.root))
            results.append(result)
            if not args.json:
                print(result.describe())
                for note in result.notes:
                    print(f"    注：{note}")

    if args.json:
        print(
            json.dumps(
                {
                    "results": [asdict(item) for item in results],
                    "jitter_sources": list(JITTER_SOURCES),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        _print_summary(results)
    # 有任何一格空转（没真委派 / 改动清单为空 / 隔离不成立）就返回非 0——
    # 复跑与 CI 不能静默通过一份"不能用于对比"的数字。
    return 1 if any(item.notes for item in results) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
