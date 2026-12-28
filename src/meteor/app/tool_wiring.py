"""工具注册表的应用装配（M7-5 / ADR-0023 D2）。

内置原语在 ``tools/__init__.py`` 的 ``create_builtin_registry``；``delegate`` 构造在
``agent/delegate.py``（``tools/`` 不能依赖 ``agent/``，守卫规则 1），由这里装配进
注册表——**追加在内置原语之后**，说明书顺序稳定（前缀缓存）。

``create_agent`` 与 CLI 的会话主线（新建 / 恢复 / 分叉）都走这里，保证"产品路径上
模型手里真有 delegate 工具"。测试与程序化调用可直接用 ``default_tool_registry()``；
``tools/`` 的默认注册表本身仍不含 ``delegate``。
"""

from __future__ import annotations

from collections.abc import Iterable

from meteor.agent.delegate import make_delegate_tool
from meteor.agent.self_built import make_register_tool
from meteor.agent.worktree_tool import make_merge_worktree_tool
from meteor.tools import Tool, create_builtin_registry
from meteor.tools.base import ToolRegistry
from meteor.tools.shell import ShellProvider

__all__ = ["default_tool_registry"]


def default_tool_registry(
    shell: ShellProvider | None = None,
    *,
    context_control: bool = True,
    extra_tools: Iterable[Tool] = (),
) -> ToolRegistry:
    """应用默认工具表：内置原语 + ``delegate`` + ``register_tool`` + 调用方追加的扩展工具。

    顺序固定：内置原语（``read_file`` / ``write_file`` / ``edit_file`` / ``bash`` /
    ``mark_context`` / ``sweep_context``）→ ``delegate`` → ``merge_worktree`` →
    ``register_tool``（M7-13 自造工具 L2 的元工具）→ ``extra_tools``。
    """
    return create_builtin_registry(
        shell=shell,
        context_control=context_control,
        extra_tools=(
            make_delegate_tool(),
            make_merge_worktree_tool(),
            make_register_tool(),
            *tuple(extra_tools),
        ),
    )
