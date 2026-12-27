"""工具层：工具接口定义、手写 JSON Schema 校验、输出截断、执行管道与内置原语。

核心立场（解耦地图 #3 / #4）：**安全与规范在管道里，不在工具里**。
内置原语与未来自造工具（L2）、MCP 工具共用同一条执行管道。
"""

from collections.abc import Iterable

from meteor.tools.base import (
    Tool,
    ToolAccess,
    ToolContext,
    ToolExecute,
    ToolRegistry,
    ToolResult,
)
from meteor.tools.context_control import (
    MARK_CONTEXT_SCHEMA,
    SWEEP_CONTEXT_SCHEMA,
    make_mark_context_tool,
    make_sweep_context_tool,
)
from meteor.tools.bash import (
    BASH_SCHEMA,
    DEFAULT_BASH_TIMEOUT,
    MAX_BASH_TIMEOUT,
    MAX_GRANT_ITEMS,
    make_bash_tool,
)
from meteor.tools.edit_file import EDIT_FILE_SCHEMA, make_edit_file_tool
from meteor.tools.pipeline import (
    DEFAULT_DECISION_TIMEOUT,
    build_access_request,
    execute_tool_call,
)
from meteor.tools.read_file import (
    DEFAULT_READ_LIMIT,
    MAX_READ_LIMIT,
    READ_FILE_SCHEMA,
    make_read_file_tool,
)
from meteor.tools.shell import (
    PosixBashProvider,
    ShellProvider,
    WindowsPowerShellProvider,
    default_shell_provider,
)
from meteor.tools.snapshot import (
    MANIFEST_NAME,
    SnapshotError,
    SnapshotRef,
    SnapshotStore,
)
from meteor.tools.truncate import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from meteor.tools.write_file import (
    MAX_WRITE_BYTES,
    WRITE_FILE_SCHEMA,
    make_write_file_tool,
)
from meteor.tools.validate import validate_args


def create_builtin_registry(
    shell: ShellProvider | None = None,
    *,
    context_control: bool = True,
    extra_tools: Iterable[Tool] = (),
) -> ToolRegistry:
    """创建内置原语注册表（顺序稳定——说明书前缀抖动会打掉前缀缓存）。

    顺序固定：``read_file`` → ``write_file`` → ``edit_file`` → ``bash``
    （核心原语，与 ADR-0016 的原语表一致），默认再追加
    ``mark_context`` → ``sweep_context``（M4 上下文控制原语）。
    ``extra_tools`` 一律追加在**最后**（M7-5：``delegate`` 由 ``app/`` 装配时
    通过它传入；``tools/`` 不能依赖 ``agent/``，守卫规则 1）。说明书顺序抖动
    会打掉前缀缓存，所以扩展工具的位置必须稳定。

    Args:
        context_control: 是否注册上下文控制原语（``mark_context`` /
            ``sweep_context``，M4-4 的"模型自管"）。**默认开启**——
            [ADR-0014](../20-design/decisions/0014-context-edit-scheduling.md) 定稿
            "由谁做"= **交给模型**：不注册它们，模型手里就没有清理的能力，
            "交给模型"就成了空话（实测踩过：只改默认触发方式、不注册工具，
            等于永不压缩）。

            **代价要说清**：工具说明书每轮都要重付；四个核心原语当前约
            582 token，加上这两个后 842 token（+44.7%，估算）。这是为
            "模型能自己管"付的固定成本，不是免费的。
            传 ``context_control=False`` 可关掉——那等于明确选择"不让模型管"。
    """
    tools: tuple[Tool, ...] = (
        make_read_file_tool(),
        make_write_file_tool(),
        make_edit_file_tool(),
        make_bash_tool(shell=shell),
    )
    if context_control:
        tools = tools + (make_mark_context_tool(), make_sweep_context_tool())
    extra = tuple(extra_tools)
    if extra:
        tools = tools + extra
    return ToolRegistry(tools)


__all__ = [
    "Tool",
    "ToolAccess",
    "ToolContext",
    "ToolExecute",
    "ToolRegistry",
    "ToolResult",
    "DEFAULT_MAX_OUTPUT_CHARS",
    "truncate_output",
    "MANIFEST_NAME",
    "SnapshotError",
    "SnapshotRef",
    "SnapshotStore",
    "validate_args",
    "execute_tool_call",
    "build_access_request",
    "DEFAULT_DECISION_TIMEOUT",
    "ShellProvider",
    "PosixBashProvider",
    "WindowsPowerShellProvider",
    "default_shell_provider",
    "DEFAULT_READ_LIMIT",
    "MAX_READ_LIMIT",
    "READ_FILE_SCHEMA",
    "make_read_file_tool",
    "MAX_WRITE_BYTES",
    "WRITE_FILE_SCHEMA",
    "make_write_file_tool",
    "EDIT_FILE_SCHEMA",
    "make_edit_file_tool",
    "DEFAULT_BASH_TIMEOUT",
    "MAX_BASH_TIMEOUT",
    "MAX_GRANT_ITEMS",
    "BASH_SCHEMA",
    "make_bash_tool",
    "create_builtin_registry",
    "MARK_CONTEXT_SCHEMA",
    "SWEEP_CONTEXT_SCHEMA",
    "make_mark_context_tool",
    "make_sweep_context_tool",
]
