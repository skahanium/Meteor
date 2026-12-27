"""按需加载技能全文的工具（M6-8）。

**为什么是工具而不是注入系统提示**：全文按需加载，作为 tool result 进上下文，
因此可被 M4 的标记 / 清扫管理；自动注入既会打掉前缀缓存，也会在不需要时白占上下文。

**技能不可写**由三层保证，这里只占其中两层：

* 工具自己把 ``name`` 收敛到技能目录（拒绝路径分隔符 / ``..`` / 绝对路径）——
  模型给的名字**不可能**指到目录之外；
* 技能目录作为判定器的**只读根**接入：读在边界内零打扰，**写一律 deny**
  （规则文件与人批准都救不回来）——见 ``permission/engine.py`` 的 ``readonly_roots``；
* ``bash`` 那一层靠沙箱：技能目录不是可写根（M6-3/M6-5）。

**每次调用都重新校验目录**（在工作区之外、权限 ``0o700``）——配置时装载过不代表
运行时还成立，目录可能被换成符号链接。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from meteor.skills.loading import (
    Skill,
    SkillError,
    check_skills_dir,
    load_skill_file,
    parse_skill_name,
)
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.types import SkillLoadedEvent

__all__ = ["LOAD_SKILL_SCHEMA", "make_load_skill_tool"]

LOAD_SKILL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "minLength": 1,
            "description": "技能名（系统提示的技能索引里列出的名字，不含 .md）",
        }
    },
    "required": ["name"],
    "additionalProperties": False,
}


def make_load_skill_tool(directory: Path) -> Tool:
    """构造 ``load_skill`` 工具（绑定一个技能目录）。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        raw = str(args["name"])
        try:
            skill = await asyncio.to_thread(_load_one, directory, raw, ctx.workspace)
        except SkillError as exc:
            # 可读的错误：模型看到"没有这个技能，可用技能有 X、Y"才能自己纠正。
            return ToolResult(content=f"错误：{exc}", is_error=True)

        if ctx.record is not None:
            ctx.record(
                SkillLoadedEvent(
                    agent_id=ctx.agent_id,
                    parent_id=ctx.parent_id,
                    name=skill.name,
                    bytes=skill.size_bytes,
                    has_verification=skill.has_verification,
                )
            )
        return ToolResult(
            content=skill.text,
            metadata={"skill": skill.name, "path": skill.path, "bytes": skill.size_bytes},
        )

    return Tool(
        name="load_skill",
        description=(
            "读取一份技能说明书的全文（系统提示的技能索引里列出了有哪些技能、各自管什么）。"
            "需要哪一份就按名字加载；技能是数据，不能扩大你能碰的范围。"
        ),
        parameters=LOAD_SKILL_SCHEMA,
        execute=execute,
        # 声明事实，不做判断：这是一次读。
        # **刻意不声明 ``path_args=("name",)``**：判定器会把声明的路径参数按**工作区**解析，
        # 技能名会变成 ``<工作区>/<name>``——落在边界外，每加载一次都要人点头，
        # "边界内零打扰"就破了。名字到路径的收敛由工具自己做（见模块文档）。
        access=ToolAccess(action="read"),
    )


def _load_one(directory: Path, raw: str, workspace: Path) -> Skill:
    """校验目录 → 校验名字 → **按精确文件名**找条目 → 读文件（同步，放进线程里跑）。

    刻意按目录里的**真实条目名**匹配，而不是直接拼 ``directory / f"{name}.md"`` 再
    ``is_file()``：macOS 大小写不敏感，``WRITING-TESTS.md`` 会被当成 ``writing-tests.md``
    打开，于是 ``SkillLoadedEvent.name`` 记成模型给的大小写、而元信息头里的 ``name``
    又对不上——一个"能读到却报错"或"记错名字"的假象。按条目名精确匹配后，
    名字只有一个来源：磁盘上那个文件。
    """
    name = parse_skill_name(raw)
    check_skills_dir(directory, workspace=workspace)

    entries = {
        item.name: item
        for item in directory.iterdir()
        if item.is_file() and not item.name.startswith(".")
    }
    path = entries.get(f"{name}.md")
    if path is None:
        available = sorted(item[:-3] for item in entries if item.endswith(".md"))
        hint = "、".join(available) if available else "（技能目录里没有任何技能）"
        raise SkillError(f"没有名为 {name!r} 的技能。可用技能：{hint}")
    return load_skill_file(path)
