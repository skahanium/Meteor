"""核心原语：``read_file``（ADR-0016）。

结构化只读文件工具，为三件事提供精确支点：

* **M3 判定与审批**：参数里直接携带结构化 ``path``，管道可在执行前精确判定；
* **M4 标记与活锁检测**：``ToolResult.metadata`` 记录规范化后的 ``path`` 与行号区间，
  供重复读取标记与"清理后 2 轮重读"活锁检测使用。
  **``path`` 必须是 ``pathlib.Path`` 而非字符串**：M2-1 的类型标签让 ``Path`` 能无损
  落盘与读回，字符串则会在跨平台比较时出问题（Windows 大小写不敏感、POSIX 敏感）。
* **上下文保护**：默认分页读取（每页 200 行）、拒绝把二进制文件倾倒进上下文。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult

__all__ = ["DEFAULT_READ_LIMIT", "MAX_READ_LIMIT", "READ_FILE_SCHEMA", "make_read_file_tool"]

DEFAULT_READ_LIMIT = 200
MAX_READ_LIMIT = 2_000
_BINARY_PROBE_BYTES = 8_192

READ_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
            "description": "要读取的文件路径（相对工作区或绝对路径）",
        },
        "offset": {
            "type": "integer",
            "minimum": 1,
            "description": "起始行号（从 1 开始，默认 1）",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_READ_LIMIT,
            "description": f"最多读取多少行（默认 {DEFAULT_READ_LIMIT}，上限 {MAX_READ_LIMIT}）",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}


def _resolve_path(raw_path: str, workspace: Path) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate.resolve()
    return (workspace / candidate).resolve()


def _read_file_sync(resolved: Path, display_path: str, offset: int, limit: int) -> ToolResult:
    if not resolved.exists():
        return ToolResult(
            content=f"错误：文件不存在：{display_path}",
            is_error=True,
            metadata={"path": resolved},
        )
    if resolved.is_dir():
        return ToolResult(
            content=f"错误：{display_path} 是目录，不是文件。请先查看目录内容再指定具体文件。",
            is_error=True,
            metadata={"path": resolved},
        )

    if not resolved.is_file():
        return ToolResult(
            content=f"错误：{display_path} 不是普通文件（可能是管道或设备文件），无法读取。",
            is_error=True,
            metadata={"path": resolved},
        )

    selected: list[str] = []
    total_lines = 0
    end_limit = offset - 1 + limit
    try:
        with resolved.open("rb") as fh:
            head = fh.read(_BINARY_PROBE_BYTES)
            if b"\x00" in head:
                size = resolved.stat().st_size
                return ToolResult(
                    content=f"错误：{display_path} 看起来是二进制文件（共 {size} 字节），无法按文本读取。",
                    is_error=True,
                    metadata={"path": resolved, "binary": True, "size_bytes": size},
                )
        with resolved.open("r", encoding="utf-8", errors="replace", newline=None) as tfh:
            for lineno, raw_line in enumerate(tfh, start=1):
                total_lines = lineno
                if offset <= lineno <= end_limit:
                    selected.append(raw_line.rstrip("\n"))
    except OSError as exc:
        return ToolResult(
            content=f"错误：无法读取文件 {display_path}：{exc}",
            is_error=True,
            metadata={"path": resolved},
        )
    if total_lines == 0:
        return ToolResult(
            content=f"{display_path} | 空文件（共 0 行）",
            is_error=False,
            metadata={
                "path": resolved,
                "offset": offset,
                "limit": limit,
                "start_line": 0,
                "end_line": 0,
                "total_lines": 0,
            },
        )

    if offset > total_lines:
        return ToolResult(
            content=f"错误：起始行 offset={offset} 超出文件总行数（{display_path} 共 {total_lines} 行）。",
            is_error=True,
            metadata={
                "path": resolved,
                "offset": offset,
                "limit": limit,
                "total_lines": total_lines,
            },
        )

    end_index = min(total_lines, end_limit)
    width = max(4, len(str(end_index)))
    body = "\n".join(
        f"{lineno:>{width}} | {line}" for lineno, line in enumerate(selected, start=offset)
    )
    header = f"{display_path} | 行 {offset}-{end_index} / 共 {total_lines} 行"

    parts = [header, body]
    remaining = total_lines - end_index
    if remaining > 0:
        parts.append(f"（后方还有 {remaining} 行，可传 offset={end_index + 1} 继续读取）")

    return ToolResult(
        content="\n".join(parts),
        is_error=False,
        metadata={
            "path": resolved,
            "offset": offset,
            "limit": limit,
            "start_line": offset,
            "end_line": end_index,
            "total_lines": total_lines,
        },
    )


def make_read_file_tool() -> Tool:
    """构造内置 ``read_file`` 原语工具。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        raw_path = str(args["path"])
        offset = int(args.get("offset", 1))
        limit = int(args.get("limit", DEFAULT_READ_LIMIT))
        resolved = _resolve_path(raw_path, ctx.workspace)
        return await asyncio.to_thread(_read_file_sync, resolved, raw_path, offset, limit)

    return Tool(
        name="read_file",
        description=(
            "按行分页读取文本文件，返回带行号的内容。"
            "常规读取代码或文档请优先使用本工具，而不是通过 bash 运行 cat/head/sed。"
        ),
        parameters=READ_FILE_SCHEMA,
        execute=execute,
        # 声明事实，不做判断：路径在 ``path`` 参数里，是读操作。
        # 没有这一行，管道会把工具当成"无法静态解析"（opaque），
        # 边界内的读取也会被询问——"边界内零打扰"就破了。
        access=ToolAccess(action="read", path_args=("path",)),
    )
