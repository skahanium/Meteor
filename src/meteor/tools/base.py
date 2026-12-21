"""工具接口定义、执行上下文、返回结果与注册表。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.cancel import CancelToken
from meteor.types import ToolSpec

__all__ = ["ToolContext", "ToolResult", "ToolExecute", "Tool", "ToolRegistry"]


@dataclass(frozen=True)
class ToolContext:
    """管道传给工具执行函数的运行期上下文。"""

    agent_id: str
    workspace: Path
    cancel: CancelToken


@dataclass(frozen=True)
class ToolResult:
    """工具执行函数返回的原始结果（尚未经管道截断与包装）。"""

    content: str
    is_error: bool = False
    metadata: dict[str, Any] | None = None


ToolExecute = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass(frozen=True)
class Tool:
    """工具 = 说明书（name / description / parameters）+ 一个异步执行函数。

    工具自己不做参数校验、权限判定或输出截断，这些统一由 ``pipeline.py`` 负责。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    execute: ToolExecute

    def to_spec(self) -> ToolSpec:
        """导出给模型看的纯数据说明书。"""
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )


class ToolRegistry:
    """显式工具注册表：保持注册顺序稳定，保证工具说明书前缀不抖动。"""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if not tool.name or not tool.name.strip():
            raise ValueError("工具名不能为空")
        if tool.name in self._tools:
            raise ValueError(f"工具 {tool.name!r} 已注册，不允许重复注册")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._tools.keys())

    def narrow(self, allowed: Iterable[str] | None) -> ToolRegistry:
        """按允许名单收窄工具表（返回新注册表，保留原注册顺序）。"""
        if allowed is None:
            return ToolRegistry(tuple(self._tools.values()))
        allowed_set = set(allowed)
        return ToolRegistry(
            tuple(tool for name, tool in self._tools.items() if name in allowed_set)
        )

    def specs(self, allowed: Iterable[str] | None = None) -> tuple[ToolSpec, ...]:
        """按注册顺序导出工具说明书；传入 ``allowed`` 时收窄为子集。"""
        scoped = self if allowed is None else self.narrow(allowed)
        return tuple(tool.to_spec() for tool in scoped._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools
