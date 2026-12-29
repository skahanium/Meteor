"""核心原语：``edit_file``（ADR-0016）。

结构化编辑原语：把文件里的 ``old_string`` 替换成 ``new_string``。

**只做唯一精确匹配**，不做模糊替换、不做正则。理由：
模糊匹配改错地方比改不了更糟——模型会以为改对了，继续往下走。
多处匹配时直接报错并给出**出现次数与行号**，让模型自己收窄范围。

四条纪律：

* **用判定给的规范化路径**（同 ``write_file``）；
* **匹配数必须是 1**（或显式 ``replace_all``）；
* **失败时文件一个字节都不变**：先在内存里算出新内容，再原子替换；
* **``old_string`` 不能为空**：空串在 Python 里会匹配任意位置，
  ``replace("", "x")`` 会在每个字符间插入——那不是编辑，是破坏。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

from meteor.cancel import CancelToken
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.snapshot import SnapshotError, SnapshotStore
from meteor.tools.write_file import (
    MAX_WRITE_BYTES,
    PathSwappedError,
    create_temp_in_dir,
    open_dir_chain,
    resolve_write_target,
)

__all__ = ["EDIT_FILE_SCHEMA", "make_edit_file_tool"]


EDIT_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
            "description": "要编辑的文件路径（相对工作区或绝对路径）",
        },
        "old_string": {
            "type": "string",
            "minLength": 1,
            "description": "要被替换的原文（必须精确匹配，区分大小写与空白）",
        },
        "new_string": {
            "type": "string",
            "description": "替换后的新文本（可以是空串，表示删除）",
        },
        "replace_all": {
            "type": "boolean",
            "description": "是否替换全部匹配（默认 false：有多处匹配时报错，要求唯一匹配）",
        },
    },
    "required": ["path", "old_string", "new_string"],
    "additionalProperties": False,
}


def _find_matches(text: str, old: str) -> list[int]:
    """找出所有匹配的起始下标（不重叠）。"""
    positions: list[int] = []
    start = 0
    while True:
        index = text.find(old, start)
        if index == -1:
            return positions
        positions.append(index)
        start = index + len(old)


def _line_of(text: str, index: int) -> int:
    """下标对应的行号（从 1 起）。"""
    return text.count("\n", 0, index) + 1


def _apply_edit(
    target: Path,
    old: str,
    new: str,
    replace_all: bool,
    *,
    snapshot_store: SnapshotStore | None = None,
    tool_call_id: str = "",
    cancel: CancelToken | None = None,
    strict: bool = True,
) -> tuple[str, dict[str, Any]]:
    """读 → 匹配 → 算新内容 → 写前快照 → 原子替换。任何失败都不写文件。

    ``strict`` 的含义同 ``write_file._write_atomically``：判定已接线（``target`` 是
    判定检查过的真实路径）时不跟随任何符号链接；判定未接线时按路径写入。

    Returns:
        ``(可读结果文案, metadata)``。
    """
    try:
        original = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"错误：文件不存在：{target}", {"path": target}
    except UnicodeDecodeError:
        return (
            f"错误：{target} 不是 UTF-8 文本文件，无法按文本编辑。",
            {"path": target, "binary": True},
        )
    except OSError as exc:
        return f"错误：无法读取 {target}：{exc}", {"path": target}

    matches = _find_matches(original, old)

    if not matches:
        # 给出最接近的提示：old_string 不存在时，模型最常犯的错是空白不一致。
        hint = ""
        if old.strip() and old.strip() in original:
            hint = "（注意：文件里有内容相同但首尾空白不同的片段，请原样复制）"
        return (
            f"错误：在 {target} 里找不到要替换的原文。{hint}",
            {"path": target, "matches": 0},
        )

    if len(matches) > 1 and not replace_all:
        lines = sorted({_line_of(original, m) for m in matches})
        preview = "、".join(str(line) for line in lines[:10])
        more = "" if len(lines) <= 10 else f" 等 {len(lines)} 处"
        return (
            f"错误：要替换的原文在 {target} 里出现了 {len(matches)} 次"
            + f"（第 {preview} 行{more}）。请扩大 old_string 的范围让它唯一匹配，"
            + "或显式传 replace_all=true。",
            {"path": target, "matches": len(matches), "match_lines": tuple(lines)},
        )

    new_content = original.replace(old, new) if replace_all else (
        original[: matches[0]] + new + original[matches[0] + len(old):]
    )
    new_bytes = new_content.encode("utf-8")
    encoded = len(new_bytes)
    if encoded > MAX_WRITE_BYTES:
        return (
            f"错误：编辑后的内容 {encoded} 字节超过上限 {MAX_WRITE_BYTES} 字节，未写入。",
            {"path": target, "matches": len(matches)},
        )

    # 写前快照（M5-9）：必须在原子替换之前；快照失败拒绝写（ADR-0020）。
    snapshot = None
    if snapshot_store is not None:
        try:
            snapshot = snapshot_store.capture(target, tool_call_id or "call")
        except SnapshotError as exc:
            return (
                f"错误：无法创建写前快照，未编辑 {target}：{exc}",
                {"path": target, "snapshot_failed": True},
            )

    # 原子替换：失败时目标文件不变（写临时文件 → os.replace）。
    # 判定已接线时逐级 ``O_NOFOLLOW`` 打开父目录、在 ``dir_fd`` 上创建 / 替换——
    # 判定之后目录链被换成符号链接就拒绝（与 ``write_file`` 同一口径）。
    before = snapshot.bytes_before if snapshot is not None else target.stat().st_size
    tmp_name: str | None = None
    directory_fd = -1
    try:
        # 打开目录链也放在 try 里：被替换时同样要回滚刚拍的写前快照。
        if strict:
            directory_fd = open_dir_chain(target.parent, create=False)
        if cancel is not None:
            cancel.raise_if_cancelled()
        if strict:
            fd, tmp_name = create_temp_in_dir(directory_fd, target.name)
        else:
            fd, raw_tmp = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
            )
            tmp_name = raw_tmp
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(new_content)
            fh.flush()
            os.fsync(fh.fileno())
        if cancel is not None:
            cancel.raise_if_cancelled()
        if strict:
            os.replace(tmp_name, target.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        else:
            os.replace(tmp_name, target)
        tmp_name = None
    except BaseException:
        if tmp_name is not None:
            try:
                if strict:
                    os.unlink(tmp_name, dir_fd=directory_fd)
                else:
                    Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass
        if snapshot is not None and snapshot_store is not None:
            try:
                snapshot_store.discard(snapshot.ref)
            except SnapshotError:
                pass
        raise
    finally:
        if directory_fd != -1:
            os.close(directory_fd)

    replaced = len(matches) if replace_all else 1
    metadata: dict[str, Any] = {
        "path": target,
        "matches": replaced,
        "match_lines": tuple(sorted({_line_of(original, m) for m in matches})),
        "bytes_before": before,
        "bytes_after": target.stat().st_size,
        # edit_file 只能编辑已存在的文件：补齐与 write_file 一致的 created 形状。
        "created": False,
        # 写进去的内容指纹：撤销前比对"文件还是不是这次编辑的结果"。
        "sha256_after": hashlib.sha256(new_bytes).hexdigest(),
    }
    if snapshot is not None:
        metadata["snapshot_ref"] = snapshot.ref
        metadata["existed"] = snapshot.existed
    return f"已替换 {replaced} 处（{target}）。", metadata


async def _execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ctx.cancel.raise_if_cancelled()
    raw_path = str(args["path"])
    old = str(args["old_string"])
    new = str(args["new_string"])
    replace_all = bool(args.get("replace_all", False))

    if not old:
        return ToolResult(
            content="错误：old_string 不能为空——空串会匹配任意位置，那不是编辑而是破坏。",
            is_error=True,
        )

    target = resolve_write_target(raw_path, ctx)
    try:
        message, metadata = await asyncio.to_thread(
            _apply_edit,
            target,
            old,
            new,
            replace_all,
            snapshot_store=ctx.snapshot_store,
            tool_call_id=ctx.tool_call_id,
            cancel=ctx.cancel,
            strict=bool(ctx.resolved_paths),
        )
    except PathSwappedError as exc:
        return ToolResult(
            content=(
                f"错误：拒绝编辑 {raw_path}：{exc}。路径在判定之后被改动，请重新发起编辑。"
            ),
            is_error=True,
            metadata={"path": target, "path_swapped": True},
        )
    except OSError as exc:
        return ToolResult(
            content=f"错误：无法编辑 {raw_path}：{exc}",
            is_error=True,
            metadata={"path": target},
        )

    is_error = message.startswith("错误")
    return ToolResult(content=message, is_error=is_error, metadata=metadata)


def make_edit_file_tool() -> Tool:
    """构造内置 ``edit_file`` 原语工具。"""
    return Tool(
        name="edit_file",
        description=(
            "把文件里的一段原文精确替换为新文本（默认要求唯一匹配）。"
            "整文件覆盖请用 write_file；多处匹配时会报错并列出行号，请扩大范围或传 replace_all。"
        ),
        parameters=EDIT_FILE_SCHEMA,
        execute=_execute,
        access=ToolAccess(action="write", path_args=("path",)),
    )
