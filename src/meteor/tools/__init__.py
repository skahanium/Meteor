"""工具层：工具接口定义、手写 JSON Schema 校验、输出截断、执行管道与内置原语。

核心立场（解耦地图 #3 / #4）：**安全与规范在管道里，不在工具里**。
内置原语与未来自造工具（L2）、MCP 工具共用同一条执行管道。
"""

from meteor.tools.base import (
    Tool,
    ToolAccess,
    ToolContext,
    ToolExecute,
    ToolRegistry,
    ToolResult,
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
from meteor.tools.truncate import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from meteor.tools.write_file import (
    MAX_WRITE_BYTES,
    WRITE_FILE_SCHEMA,
    make_write_file_tool,
)
from meteor.tools.validate import validate_args


def create_builtin_registry(shell: ShellProvider | None = None) -> ToolRegistry:
    """创建内置原语注册表（顺序稳定——说明书前缀抖动会打掉前缀缓存）。

    顺序：``read_file`` → ``write_file`` → ``edit_file`` → ``bash``。
    读写原语在前、逃生舱在后，与 ADR-0016 的原语表一致。
    """
    return ToolRegistry(
        (
            make_read_file_tool(),
            make_write_file_tool(),
            make_edit_file_tool(),
            make_bash_tool(shell=shell),
        )
    )


__all__ = [
    "Tool",
    "ToolAccess",
    "ToolContext",
    "ToolExecute",
    "ToolRegistry",
    "ToolResult",
    "DEFAULT_MAX_OUTPUT_CHARS",
    "truncate_output",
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
]
