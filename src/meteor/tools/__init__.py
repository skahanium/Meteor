"""工具层：工具接口定义、手写 JSON Schema 校验、输出截断与统一执行管道。

核心立场（解耦地图 #3 / #4）：**安全与规范在管道里，不在工具里**。
内置原语与未来自造工具（L2）、MCP 工具共用同一条执行管道。
"""

from meteor.tools.base import Tool, ToolContext, ToolExecute, ToolRegistry, ToolResult
from meteor.tools.pipeline import execute_tool_call
from meteor.tools.truncate import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from meteor.tools.validate import validate_args

__all__ = [
    "Tool",
    "ToolContext",
    "ToolExecute",
    "ToolRegistry",
    "ToolResult",
    "DEFAULT_MAX_OUTPUT_CHARS",
    "truncate_output",
    "validate_args",
    "execute_tool_call",
]
