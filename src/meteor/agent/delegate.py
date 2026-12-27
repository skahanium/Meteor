"""委派工具 ``delegate`` 与三段回传格式（M7-5 / ADR-0004 / ADR-0023）。

委派是**一种工具调用**（ADR-0004 决定 3）：模型调 ``delegate(spec, task)``，
harness 派生一个继承后的子智能体跑完任务，父只拿到三段回传：

* ``result``  —— 子智能体的最终结论；
* ``evidence``—— 关键依据（可核对的引用：读了哪些文件、跑了哪条命令）；
* ``changes`` —— 改动清单（子智能体成功写/改的文件）。

**子智能体的完整上下文不进父上下文**（ADR-0004 的首要理由）：子智能体有自己的
``agent_id``，上下文投影只取它自己的事件；父拿到的是这一个工具结果，不是子的中间消息。

**落点**：本模块在 ``agent/``（``tools/`` 不能依赖 ``agent/``，守卫规则 1），
由 ``app/`` 装配进 ``create_builtin_registry(extra_tools=…)``；追加在内置原语之后，
不抖动工具说明书前缀。

**边界永不放宽**：子规格走 ``spawn_inherited_child``（边界 = 父 ∩ 子，预算不更宽、
判定器从父引擎派生）。不给 ``spec.boundary`` 时子智能体取**默认最窄**：
只读 + 仅父工作区、无主机白名单；父要放宽也只能在自己的边界之内。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.agent.inheritance import InheritanceError, spawn_inherited_child
from meteor.agent.loop import run_agent
from meteor.agent.tree import DepthLimitError, TreeError, root_of, subtree_ids
from meteor.permission.boundary import BoundaryWidenError
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.types import (
    AgentSpawnedEvent,
    AgentSpec,
    Boundary,
    Budget,
    SideEffectEvent,
    ToolResultEvent,
)

__all__ = ["DELEGATE_SCHEMA", "DELEGATE_DESCRIPTION", "make_delegate_tool"]

#: 回传里最多列出的关键依据条数（**拍的**；太多就失去隔离上下文的意义）。
MAX_EVIDENCE_ITEMS = 12

#: 工具说明书——**必须写明"什么时候不该用"**（ADR-0004 的委派成本约束）。
DELEGATE_DESCRIPTION = (
    "派一个子智能体完成一项独立任务，只回传【结果 + 关键依据 + 改动清单】。"
    "子智能体有自己的上下文：它读的中间过程不会进入你的上下文。"
    "**什么时候不该用**：短任务、一次读一个文件、或你本来就能直接做完的事请直接做——"
    "委派有交接成本，还可能不如你自己做得好。"
    "只有当你需要读很多材料、或要并行做几件互相独立的事、"
    "或需要一块干净的上下文时才委派。"
    "子智能体的边界不能比你的更宽（默认为只读 + 仅工作区，可在 spec 里显式给出更窄或同级的边界）。"
)

DELEGATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "spec": {
            "type": "object",
            "description": "子智能体的规格（名字必填；边界/预算/工具/深度只能比父更窄或相同）",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "子智能体名字（也用作它的 agent_id，重名会自动加后缀）",
                },
                "boundary": {
                    "type": "object",
                    "description": "显式边界；省略时默认只读 + 仅父工作区。各项不能比父更宽",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "minLength": 1,
                            "description": "工作区（相对路径以父工作区为基准；必须在父工作区之内）",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["read-only", "workspace-write", "danger-full-access"],
                            "description": "边界档位（只能比父更窄或相同）",
                        },
                        "allowed_hosts": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "description": "允许的主机白名单（必须是父白名单的子集）",
                        },
                    },
                    "additionalProperties": False,
                },
                "allowed_tools": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "子智能体可用的工具名（与父可用工具求交）",
                },
                "budget": {
                    "type": "object",
                    "description": "子智能体每节点预算（不得比父更宽）",
                    "properties": {
                        "max_steps": {"type": "integer", "minimum": 1},
                        "max_tokens": {"type": "integer", "minimum": 1},
                        "max_cost": {"type": "number", "minimum": 0},
                    },
                    "additionalProperties": False,
                },
                "max_depth": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "子智能体还能再往下派生几层（缺省 = 父 - 1）",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "task": {
            "type": "string",
            "minLength": 1,
            "description": "交给子智能体的任务说明（它会作为子智能体的用户消息）",
        },
    },
    "required": ["spec", "task"],
    "additionalProperties": False,
}


def _build_child_spec(parent: AgentHandle, raw: dict[str, Any]) -> AgentSpec:
    """把工具参数里的 ``spec`` 变成子规格（更宽的边界留给 ``inherit_spec`` 拒绝）。"""
    name = str(raw["name"]).strip()
    if not name:
        raise InheritanceError("子智能体名字不能为空")

    parent_boundary = parent.spec.boundary
    raw_boundary = raw.get("boundary")
    if raw_boundary is None:
        # 默认最窄：只读 + 仅父工作区，不给主机白名单。
        boundary = Boundary(
            workspace=parent_boundary.workspace,
            mode="read-only",
            write_isolation=parent_boundary.write_isolation,
            allowed_hosts=(),
        )
    else:
        raw_workspace = raw_boundary.get("workspace")
        if raw_workspace is None:
            workspace = parent_boundary.workspace
        else:
            candidate = Path(str(raw_workspace))
            workspace = (
                candidate
                if candidate.is_absolute()
                else parent_boundary.workspace / candidate
            )
        boundary = Boundary(
            workspace=workspace,
            mode=raw_boundary.get("mode", parent_boundary.mode),
            write_isolation=parent_boundary.write_isolation,
            allowed_hosts=tuple(raw_boundary.get("allowed_hosts", ())),
        )

    raw_budget = raw.get("budget")
    if raw_budget is None:
        budget = parent.spec.budget
    else:
        budget = Budget(
            max_steps=int(raw_budget.get("max_steps", parent.spec.budget.max_steps)),
            max_tokens=raw_budget.get("max_tokens"),
            max_cost=raw_budget.get("max_cost"),
        )

    raw_tools = raw.get("allowed_tools")
    allowed_tools = tuple(str(item) for item in raw_tools) if raw_tools is not None else None
    max_depth = int(raw.get("max_depth", max(0, parent.spec.max_depth - 1)))
    return AgentSpec(
        name=name,
        model=parent.spec.model,
        boundary=boundary,
        system_sections=parent.spec.system_sections,
        allowed_tools=allowed_tools,
        budget=budget,
        max_depth=max_depth,
    )


def _allocate_child_id(parent: AgentHandle, name: str) -> str:
    """按当前树与共享日志里的 id 确定性地分配子 id（同名追加 ``-2``、``-3``…）。

    也查日志里的历史 id：已经结束并回收的子智能体不再挂在树上，但它的
    ``agent_spawned`` / 事件仍在日志里——复用它会让两份血缘混进同一个 ``agent_id``。
    """
    used = set(subtree_ids(root_of(parent)))
    for event in parent.log.all_events():
        used.add(event.agent_id)
        if isinstance(event, AgentSpawnedEvent):
            used.add(event.child_id)
    if name not in used:
        return name
    index = 2
    while f"{name}-{index}" in used:
        index += 1
    return f"{name}-{index}"


def _subtree_events(parent: AgentHandle, child_id: str) -> tuple[Any, ...]:
    """收集子智能体及其全部后代的日志事件（嵌套委派也计入改动与依据）。

    只从共享日志的 ``agent_spawned`` 展开，不读句柄树——子节点回收后事件仍在日志里，
    嵌套委派的改动仍应如实上报给父。
    """
    ids = {child_id}
    all_events = parent.log.all_events()
    changed = True
    while changed:
        changed = False
        for event in all_events:
            if (
                isinstance(event, AgentSpawnedEvent)
                and event.agent_id in ids
                and event.child_id not in ids
            ):
                ids.add(event.child_id)
                changed = True
    return tuple(event for event in all_events if event.agent_id in ids)


def _display_target(target: str, workspace: Path) -> str:
    """工作区内显示相对路径，工作区外显示绝对路径（与判定提示同口径）。"""
    try:
        path = Path(target).resolve()
        root = workspace.resolve()
    except OSError:  # pragma: no cover - 路径不可解析时如实返回原串
        return target
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _format_path(path: Path, workspace: Path) -> str:
    try:
        return str(path.resolve().relative_to(workspace.resolve()))
    except (OSError, ValueError):
        return str(path)


def collect_evidence(
    events: tuple[Any, ...],
    *,
    workspace: Path,
    limit: int = MAX_EVIDENCE_ITEMS,
) -> tuple[str, ...]:
    """从子智能体的事件里提取**可核对的关键依据**（读了哪些文件、跑了哪条命令）。

    * ``read_file``：只取成功读取（路径 + 行范围）；
    * ``bash``：取**实际执行过**的命令（命令 + 退出码 / 超时）——非零退出码与超时
      也是可核对的事实（「跑了哪条命令」不因失败就不算依据）；
    按事件顺序去重；最多 ``limit`` 条（超出时标注剩余条数）。
    """
    items: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        if item not in seen:
            seen.add(item)
            items.append(item)

    for event in events:
        if not isinstance(event, ToolResultEvent):
            continue
        metadata = event.result.metadata or {}
        if event.name == "read_file":
            if event.result.is_error:
                continue
            raw_path = metadata.get("path")
            if not isinstance(raw_path, Path):
                continue
            shown = _format_path(raw_path, workspace)
            start = metadata.get("start_line")
            end = metadata.get("end_line")
            total = metadata.get("total_lines")
            if isinstance(start, int) and isinstance(end, int) and isinstance(total, int):
                add(f"read_file {shown}（行 {start}-{end} / 共 {total} 行）")
            else:
                add(f"read_file {shown}")
        elif event.name == "bash":
            command = metadata.get("command")
            if not isinstance(command, str) or not command:
                continue
            exit_code = metadata.get("exit_code")
            if metadata.get("timed_out"):
                add(f"bash `{command}`（超时）")
            else:
                add(f"bash `{command}`（退出码 {exit_code}）")

    if len(items) > limit:
        remaining = len(items) - limit
        items = items[:limit] + [f"（另有 {remaining} 条依据未列出）"]
    return tuple(items)


def collect_changes(events: tuple[Any, ...], *, workspace: Path) -> tuple[str, ...]:
    """从子智能体的事件里提取**改动清单**（成功写/改的文件，按首次出现顺序去重）。"""
    changes: list[str] = []
    seen: set[str] = set()
    for event in events:
        if not isinstance(event, SideEffectEvent):
            continue
        if event.kind not in ("file_write", "file_edit"):
            continue
        shown = _display_target(event.target, workspace)
        if shown not in seen:
            seen.add(shown)
            changes.append(shown)
    return tuple(changes)


def format_return(
    result_text: str,
    evidence: tuple[str, ...],
    changes: tuple[str, ...],
) -> str:
    """把三段回传渲染成稳定文本：``result`` / ``evidence`` / ``changes`` 缺一不可。"""
    result_body = result_text.strip() or "（子智能体没有返回文本）"
    evidence_body = "\n".join(f"- {item}" for item in evidence) if evidence else "- （无）"
    changes_body = "\n".join(f"- {item}" for item in changes) if changes else "- （无改动）"
    return (
        f"result:\n{result_body}\n\n"
        f"evidence:\n{evidence_body}\n\n"
        f"changes:\n{changes_body}"
    )


async def _delegate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ctx.cancel.raise_if_cancelled()
    parent = ctx.agent
    if not isinstance(parent, AgentHandle):
        return ToolResult(
            content="错误：delegate 工具未绑定到智能体句柄（装配/上下文缺失），未执行委派。",
            is_error=True,
        )
    task = str(args["task"])
    if not task.strip():
        return ToolResult(content="错误：task 不能为空。", is_error=True)

    raw_spec = args["spec"]
    assert isinstance(raw_spec, dict)
    try:
        child_spec = _build_child_spec(parent, raw_spec)
        child_id = _allocate_child_id(parent, child_spec.name)
        child = spawn_inherited_child(parent, child_id, child_spec=child_spec)
    except (BoundaryWidenError, InheritanceError, DepthLimitError, TreeError, ValueError) as exc:
        return ToolResult(
            content=f"错误：委派被拒绝：{exc}",
            is_error=True,
            metadata={"delegated": False, "error": str(exc)},
        )

    workspace = parent.spec.boundary.workspace
    turn_id = f"delegate-{ctx.tool_call_id or 'call'}-{child.id}"
    # 这次工具调用的取消令牌（同一批工具共享的 ``batch_cancel``）也要能停掉子智能体：
    # 父取消经 ``parent.cancel.child()`` 级联已传下去，但"只取消这一批 / 外部取消任务"
    # 走的是 ``ctx.cancel``——不接上的话子智能体会在父已放弃后继续跑。
    detach_cancel = ctx.cancel.on_cancel(
        lambda reason, _child=child: _cancel_child(_child, reason)
    )
    try:
        child.add_user_message(task)
        child_result = await run_agent(child, turn_id=turn_id)
    except asyncio.CancelledError:
        _cancel_child(child, "cancelled")
        _finish_child_quietly(parent, child, "cancelled")
        raise
    except Exception as exc:  # noqa: BLE001 - 子任务失败转成可读工具结果，不让父循环崩掉
        _finish_child_quietly(parent, child, "error")
        content = format_return(
            f"委派失败（{type(exc).__name__}）：{exc}", (), ()
        )
        if not ctx.cancel.is_cancelled and not parent.cancel.is_cancelled:
            parent.deliver_child_return(child.id, content)
        return ToolResult(
            content=content,
            is_error=True,
            metadata={
                "delegated": True,
                "child_id": child.id,
                "result": f"委派失败（{type(exc).__name__}）：{exc}",
                "evidence": (),
                "changes": (),
                "finish_reason": "error",
            },
        )
    finally:
        detach_cancel()

    child_events = _subtree_events(parent, child.id)
    evidence = collect_evidence(child_events, workspace=workspace)
    changes = collect_changes(child_events, workspace=workspace)
    content = format_return(child_result.text, evidence, changes)
    if not child_result.cancelled and not parent.cancel.is_cancelled:
        # 已取消（子或父）的返回不排进 inbox：父可能也在收尾，残留消息会漏进下一轮。
        parent.deliver_child_return(child.id, content)
    _finish_child_quietly(
        parent,
        child,
        "cancelled" if child_result.cancelled else "completed",
    )
    metadata: dict[str, Any] = {
        "delegated": True,
        "child_id": child.id,
        "result": child_result.text,
        "evidence": evidence,
        "changes": changes,
        "finish_reason": child_result.finish_reason,
    }
    if child_result.cancelled:
        metadata["cancelled"] = True
        return ToolResult(
            content=content,
            is_error=True,
            metadata=metadata,
        )
    return ToolResult(content=content, metadata=metadata)


def _cancel_child(child: AgentHandle, reason: str) -> None:
    """幂等地取消子智能体令牌（外部取消 / 批次取消 / 任务取消共用）。"""
    try:
        if not child.cancel.is_cancelled:
            child.cancel.cancel(reason or "cancelled")
    except Exception:  # noqa: BLE001 - 取消失败不能阻止收尾
        pass


def _finish_child_quietly(parent: AgentHandle, child: AgentHandle, reason: str) -> None:
    """回收子智能体（幂等；父取消时可能已被 ``discard_children`` 回收过）。"""
    from meteor.agent.tree import finish_child

    try:
        finish_child(parent, child, reason=reason)
    except Exception:  # noqa: BLE001 - 回收失败不能覆盖子任务的结果/异常
        pass


def make_delegate_tool() -> Tool:
    """构造 ``delegate`` 工具（由 ``app/`` 装配进注册表，不自带路径参数）。"""
    return Tool(
        name="delegate",
        description=DELEGATE_DESCRIPTION,
        parameters=DELEGATE_SCHEMA,
        execute=_delegate,
        # 委派本身不直接碰文件/进程；子智能体的每次工具调用走它自己的判定器。
        access=ToolAccess(action="read"),
    )
