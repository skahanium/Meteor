"""父智能体的工程档合并 / 放弃工具（M7-8 / ADR-0024）。

合并由**父智能体审查后显式执行**：``merge_worktree(child_id)`` 走唯一的路
``git add -N`` → ``git diff --binary HEAD`` → 主工作区 ``git apply``（见
``agent/worktrees.py::merge_worktree``）。失败 = 冲突，**不静默覆盖主工作区，
worktree 保留**；成功后清理 worktree 与分支，并记一条 ``WorktreeEvent``。
``action="discard"`` 则放弃 worktree（不合并）并清理。

落点在 ``agent/``：它要读句柄 / 树 / 记录事件，且 ``tools/`` 不能依赖 ``agent/``
（守卫规则 1）；由 ``app/tool_wiring.py`` 装配进注册表，追加在 ``delegate`` 之后。
"""

from __future__ import annotations

from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.agent.tree import root_of
from meteor.agent.worktrees import (
    WorktreeError,
    discard_worktree,
    merge_worktree,
    worktree_for,
)
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.types import AgentSpawnedEvent, WorktreeAction, WorktreeEvent

__all__ = [
    "MERGE_WORKTREE_DESCRIPTION",
    "MERGE_WORKTREE_SCHEMA",
    "make_merge_worktree_tool",
]

MERGE_WORKTREE_DESCRIPTION = (
    "把工程档（git-worktree）子智能体的改动**显式合并**回主工作区，或放弃它。"
    "合并走 `git add -N` + `git diff --binary HEAD` + 主工作区 `git apply`："
    "冲突时返回失败、主工作区不被改动、worktree 保留。"
    "子智能体不会提交；合并成功或放弃后 worktree 与分支会被清理。"
    "只在子智能体返回里出现工程档 worktree 信息后调用；默认档（私有目录）的产物"
    "不需要这个工具，父智能体直接读取私有目录文件审查即可。"
)

MERGE_WORKTREE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "child_id": {
            "type": "string",
            "minLength": 1,
            "description": "工程档子智能体的 id（delegate 工具返回里的 child_id / worktree 路径最后一段）",
        },
        "action": {
            "type": "string",
            "enum": ["merge", "discard"],
            "description": "merge（默认）：应用到主工作区；discard：放弃并清理 worktree",
        },
    },
    "required": ["child_id"],
    "additionalProperties": False,
}


def _spawner_for(parent: AgentHandle, child_id: str) -> str | None:
    """找出派生了该子智能体的父智能体 id（从共享日志的 WorktreeEvent / AgentSpawnedEvent 读）。"""
    for event in parent.log.all_events():
        if isinstance(event, WorktreeEvent) and event.child_id == child_id:
            if event.action in ("created", "degraded"):
                return event.agent_id
    for event in parent.log.all_events():
        if isinstance(event, AgentSpawnedEvent) and event.child_id == child_id:
            return event.agent_id
    return None


def _record_merge_event(
    parent: AgentHandle,
    *,
    action: WorktreeAction,
    child_id: str,
    path: str = "",
    branch: str = "",
    files: tuple[str, ...] = (),
    reason: str = "",
) -> None:
    parent.record(
        WorktreeEvent(
            agent_id=parent.id,
            parent_id=parent.parent_id,
            action=action,
            child_id=child_id,
            path=path,
            branch=branch,
            files=files,
            reason=reason,
        )
    )


def _unregister(root: AgentHandle, path: Any) -> None:
    worktrees = getattr(root, "worktrees", None)
    if isinstance(worktrees, list):
        try:
            worktrees.remove(path)
        except ValueError:
            worktrees[:] = [item for item in worktrees if item != path]


async def _merge_worktree(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ctx.cancel.raise_if_cancelled()
    parent = ctx.agent
    if not isinstance(parent, AgentHandle):
        return ToolResult(
            content="错误：merge_worktree 工具未绑定到智能体句柄（装配/上下文缺失）。",
            is_error=True,
        )
    child_id = str(args["child_id"]).strip()
    if not child_id:
        return ToolResult(content="错误：child_id 不能为空。", is_error=True)
    action = str(args.get("action", "merge"))
    if action not in ("merge", "discard"):
        return ToolResult(
            content=f"错误：不认识的 action {action!r}（可用：merge / discard）。",
            is_error=True,
        )
    root = root_of(parent)
    workspace = root.spec.boundary.workspace
    if parent.spec.boundary.mode == "read-only":
        # 本工具声明为 ``read``（路径由 child_id 推导、不在参数里，管道的写判定无从检查），
        # 但合并会改主工作区——只读档位必须在这里显式拒绝，不能靠声明绕过。
        return ToolResult(
            content=(
                "错误：当前档位为 read-only，不能合并工程档 worktree"
                "（合并会改写主工作区）。"
            ),
            is_error=True,
            metadata={"merged": False, "child_id": child_id, "error": "read_only"},
        )
    spawner = _spawner_for(parent, child_id)
    if spawner is not None and spawner != parent.id:
        return ToolResult(
            content=(
                f"错误：工程档子智能体 {child_id!r} 是由 {spawner!r} 派生的——"
                "合并 / 放弃由它的父智能体显式执行；拒绝越权操作。"
            ),
            is_error=True,
            metadata={"merged": False, "child_id": child_id, "error": "not_parent"},
        )
    if spawner is None:
        return ToolResult(
            content=(
                f"错误：找不到工程档子智能体 {child_id!r} 的派生记录——"
                "它可能不是工程档，或日志里没有它。"
            ),
            is_error=True,
            metadata={"merged": False, "child_id": child_id, "error": "unknown_child"},
        )
    try:
        wt = worktree_for(workspace, child_id)
    except WorktreeError as exc:
        return ToolResult(
            content=f"错误：{exc}",
            is_error=True,
            metadata={"merged": False, "child_id": child_id, "error": str(exc)},
        )

    if action == "discard":
        try:
            report = discard_worktree(workspace, child_id)
        except WorktreeError as exc:
            return ToolResult(
                content=f"放弃工程档子智能体 {child_id!r} 的 worktree 失败：{exc}",
                is_error=True,
                metadata={"discarded": False, "child_id": child_id, "error": str(exc)},
            )
        _unregister(root, wt)
        _record_merge_event(
            parent,
            action="cleaned",
            child_id=child_id,
            path=str(wt),
            branch=f"meteor/{child_id}",
            reason="父智能体放弃工程档 worktree，已清理",
        )
        ok = not report.errors
        return ToolResult(
            content=(
                f"已放弃工程档子智能体 {child_id!r} 的 worktree：{wt} 已清理。"
                if ok
                else f"已放弃 worktree，但清理有警告：{'; '.join(report.errors)}"
            ),
            is_error=not ok,
            metadata={
                "discarded": ok,
                "child_id": child_id,
                "path": str(wt),
                "removed": report.removed,
                "errors": report.errors,
            },
        )

    result = merge_worktree(workspace, child_id)
    if result.ok:
        _unregister(root, wt)
        _record_merge_event(
            parent,
            action="merged",
            child_id=child_id,
            path=str(result.path),
            branch=result.branch,
            files=result.files,
            reason=result.reason or "父智能体显式合并工程档 worktree",
        )
        lines = [f"已合并工程档子智能体 {child_id!r} 的改动到主工作区："]
        if result.entries:
            lines.extend(f"- {entry}" for entry in result.entries)
        else:
            lines.append("- （没有文件改动）")
        if result.reason:
            lines.append(f"（{result.reason}）")
        return ToolResult(
            content="\n".join(lines),
            metadata={
                "merged": True,
                "child_id": child_id,
                "path": str(result.path),
                "branch": result.branch,
                "files": result.files,
                "entries": result.entries,
                "cleaned": result.cleaned,
                "reason": result.reason,
            },
        )
    _record_merge_event(
        parent,
        action="merge_failed",
        child_id=child_id,
        path=str(result.path),
        branch=result.branch,
        files=result.files,
        reason=result.reason,
    )
    content = (
        f"错误：合并工程档子智能体 {child_id!r} 失败：{result.reason}\n"
        "主工作区未被改动，worktree 已保留；请检查冲突后重试，或用 action=discard 放弃。"
    )
    return ToolResult(
        content=content,
        is_error=True,
        metadata={
            "merged": False,
            "conflict": result.conflict,
            "child_id": child_id,
            "path": str(result.path),
            "branch": result.branch,
            "files": result.files,
            "entries": result.entries,
            "reason": result.reason,
        },
    )


def make_merge_worktree_tool() -> Tool:
    """构造父智能体的 ``merge_worktree`` 工具（由 ``app/`` 装配进注册表）。"""
    return Tool(
        name="merge_worktree",
        description=MERGE_WORKTREE_DESCRIPTION,
        parameters=MERGE_WORKTREE_SCHEMA,
        execute=_merge_worktree,
        # 合并结果由工具自己记 ``WorktreeEvent``，不再让管道记一条误导性的
        # ``process_spawn`` 副作用；路径由 child_id 推导、不在参数里声明，
        # 所以声明为 ``read``（与 delegate 同款），父子关系由 ``_spawner_for`` 校验。
        access=ToolAccess(action="read"),
    )
