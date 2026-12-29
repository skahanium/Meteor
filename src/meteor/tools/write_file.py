"""核心原语：``write_file``（ADR-0016）。

结构化写原语。它的价值不在"能写文件"（``bash`` 早就能），而在于
**给判定、M4 标记、M5 快照提供精确的结构化支点**：路径是参数，不是猜出来的。

四条工程纪律：

* **用判定给的规范化路径**：``ctx.resolved_paths[0]`` 是判定实际检查过的路径。
  工具自己再 ``resolve()`` 一次，就等于判定与执行各算各的（TOCTOU 的常见来源）；
* **原子替换**：先写同目录临时文件，再 ``os.replace``。失败时删除临时文件，
  目标文件**一个字节都不会变**——半截文件比没有文件更糟；
* **不静默截断**：内容超限直接报错。截断是 M4 的事，写原语悄悄截断会让
  模型以为写全了；
* **不覆盖未读过的文件**不是这里的职责（那是 M4 的标记），但**拒绝写二进制文件**
  是：往二进制里写文本会毁掉整个文件。
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from meteor.cancel import CancelToken
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.snapshot import SnapshotError, SnapshotRef, SnapshotStore

__all__ = [
    "MAX_WRITE_BYTES",
    "WRITE_FILE_SCHEMA",
    "PathSwappedError",
    "create_temp_in_dir",
    "make_write_file_tool",
    "open_dir_chain",
    "resolve_write_target",
]

#: 单次写入上限（字节；待实测调整）。超过直接报错，不静默截断。
MAX_WRITE_BYTES = 2_000_000
_BINARY_PROBE_BYTES = 8_192


WRITE_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
            "description": "要写入的文件路径（相对工作区或绝对路径）",
        },
        "content": {
            "type": "string",
            "description": "完整的文件内容（整文件覆盖写入）",
        },
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}


def resolve_write_target(raw_path: str, ctx: ToolContext, index: int = 0) -> Path:
    """返回写入目标：**优先用判定给的规范化路径**。

    判定未接线（``resolved_paths`` 为空）时退回"相对工作区解析"——
    但只要判定接了线，就必须用它检查过的那个路径。
    """
    if ctx.resolved_paths and index < len(ctx.resolved_paths):
        return Path(ctx.resolved_paths[index])
    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        return candidate
    return ctx.workspace / candidate


def _looks_binary(path: Path) -> bool:
    """目标已存在且是二进制文件时，拒绝用文本覆盖。"""
    if not path.exists() or not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(_BINARY_PROBE_BYTES)
    except OSError:
        return False


class PathSwappedError(OSError):
    """判定之后，目标路径的某一级目录变成了符号链接——**拒绝写入**。

    判定器检查的是 ``normalize()`` 解析后的真实路径，而写入要经过目录链：如果判定
    时是真实目录、写入时被换成指向别处的符号链接，``mkdir`` / ``mkstemp`` 会跟着
    链接写到边界之外（M7 审查发现；第 2 级沙箱拦不住——写原语跑在 harness 进程里，
    不在子进程里）。所以写原语逐级用 ``O_NOFOLLOW`` 打开目录，任何一级是链接就停。
    """


def _is_symlink_at(directory_fd: int, name: str) -> bool:
    """``directory_fd`` 里的 ``name`` 是不是符号链接（``O_NOFOLLOW`` 打开失败后用来区分）。"""
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def open_dir_chain(parent: Path, *, create: bool) -> int:
    """逐级 ``O_NOFOLLOW`` 打开 ``parent``，返回它的目录描述符（``dir_fd``）。

    之后在这个 ``dir_fd`` 上创建 / 替换文件（``os.open(..., dir_fd=)`` /
    ``os.replace(..., src_dir_fd=, dst_dir_fd=)``），就只碰**打开时确认过**的那个
    目录：路径链在打开之后再被换成符号链接也影响不到已经拿到的描述符。

    Args:
        parent: 已经解析过的绝对目录路径（判定给的 ``resolved_paths`` 的父目录）。
        create: 中间目录不存在时要不要创建（逐级 ``mkdir``，同样不跟随链接）。

    Raises:
        PathSwappedError: 任何一级是符号链接（``O_NOFOLLOW`` 打开失败且 ``lstat`` 确认是链接）。
        OSError: 其他文件系统错误（权限、不是目录等）原样抛出。
    """
    flags = os.O_RDONLY | os.O_DIRECTORY
    directory_fd = os.open(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o777, dir_fd=directory_fd)
                except FileExistsError:
                    pass
            try:
                next_fd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=directory_fd)
            except OSError as exc:
                if _is_symlink_at(directory_fd, part):
                    # macOS 对"指向目录的链接"报 ENOTDIR、Linux 报 ELOOP——按 lstat 判定，
                    # 不按 errno 猜。
                    raise PathSwappedError(
                        errno.ELOOP, f"目录 {part!r} 是符号链接（判定后路径链被替换）", part
                    ) from exc
                raise
            os.close(directory_fd)
            directory_fd = next_fd
    except BaseException:
        os.close(directory_fd)
        raise
    return directory_fd


def create_temp_in_dir(directory_fd: int, name: str) -> tuple[int, str]:
    """在 ``directory_fd`` 里独占创建一个临时文件，返回 ``(文件描述符, 文件名)``。

    与 ``tempfile.mkstemp`` 同款语义（``0o600``、名字随机、``O_EXCL``），只是相对
    目录描述符而不是路径。
    """
    for _ in range(100):
        candidate = f".{name}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
        except FileExistsError:  # pragma: no cover - 随机名撞车几乎不可能
            continue
        return fd, candidate
    raise OSError(errno.EEXIST, "无法分配临时文件名", name)  # pragma: no cover


def _write_atomically(
    target: Path, content: str, *, cancel: CancelToken | None = None, strict: bool = True
) -> tuple[int, int]:
    """原子写入：同目录临时文件 → ``os.replace``。失败时清理临时文件，目标不变。

    ``cancel`` 在真正替换前再检查一次：写线程无法被强行打断，但取消一旦到达，
    宁可丢弃临时文件也不把已取消的写入落地。

    ``strict=True``（判定已接线、``target`` 是判定检查过的真实路径）时逐级
    ``O_NOFOLLOW`` 打开父目录并在 ``dir_fd`` 上创建 / 替换——判定之后目录链被换成
    符号链接就拒绝（:class:`PathSwappedError`）。``strict=False``（判定未接线，
    路径可能合法地经过符号链接）退回按路径写入。

    Returns:
        ``(写入前字节数, 写入后字节数)``。目标不存在时写入前为 0。
    """
    before = target.stat().st_size if target.exists() else 0
    parent = target.parent
    if strict:
        directory_fd = open_dir_chain(parent, create=True)
    else:
        parent.mkdir(parents=True, exist_ok=True)
        directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd, tmp_name = create_temp_in_dir(directory_fd, target.name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            if cancel is not None:
                cancel.raise_if_cancelled()
            os.replace(tmp_name, target.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        except BaseException:
            # 失败不留半截文件：临时文件可能已部分写入，必须删掉。
            try:
                os.unlink(tmp_name, dir_fd=directory_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(directory_fd)
    return before, target.stat().st_size


def _snapshot_and_write(
    target: Path,
    content: str,
    *,
    snapshot_store: SnapshotStore | None,
    tool_call_id: str,
    cancel: CancelToken,
    strict: bool = True,
) -> tuple[SnapshotRef | None, int, int, bool]:
    """写前快照 → 原子替换。快照失败或取消失败时目标不变、快照回滚清理。

    Returns:
        ``(快照引用或 None, 写入前字节数, 写入后字节数, 写入前目标是否存在)``。
    """
    existed_before = target.exists()
    snapshot: SnapshotRef | None = None
    if snapshot_store is not None:
        snapshot = snapshot_store.capture(target, tool_call_id or "call")
        existed_before = snapshot.existed
    try:
        cancel.raise_if_cancelled()
        before, after = _write_atomically(target, content, cancel=cancel, strict=strict)
    except BaseException:
        # 写入/取消失败：把刚拍的前像从清单与目录里清掉，不留半截/孤儿快照。
        if snapshot is not None and snapshot_store is not None:
            try:
                snapshot_store.discard(snapshot.ref)
            except SnapshotError:
                pass
        raise
    return snapshot, before, after, existed_before


async def _execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ctx.cancel.raise_if_cancelled()
    raw_path = str(args["path"])
    content = str(args["content"])

    encoded = content.encode("utf-8")
    encoded_bytes = len(encoded)
    if encoded_bytes > MAX_WRITE_BYTES:
        return ToolResult(
            content=(
                f"错误：内容 {encoded_bytes} 字节超过单次写入上限 {MAX_WRITE_BYTES} 字节。"
                "请分段写入或精简内容——写入不会静默截断。"
            ),
            is_error=True,
        )

    target = resolve_write_target(raw_path, ctx)

    if _looks_binary(target):
        return ToolResult(
            content=f"错误：{raw_path} 是二进制文件，不能用文本覆盖写入。",
            is_error=True,
            metadata={"path": target, "binary": True},
        )

    if target.exists() and target.is_dir():
        return ToolResult(
            content=f"错误：{raw_path} 是目录，不能当作文件写入。",
            is_error=True,
            metadata={"path": target},
        )

    try:
        snapshot, before, after, existed_before = await asyncio.to_thread(
            _snapshot_and_write,
            target,
            content,
            snapshot_store=ctx.snapshot_store,
            tool_call_id=ctx.tool_call_id,
            cancel=ctx.cancel,
            # 判定接了线，目标就是判定检查过的真实路径：逐级不跟随链接地打开目录链。
            strict=bool(ctx.resolved_paths),
        )
    except PathSwappedError as exc:
        # 判定之后目录链被替换（TOCTOU）：拒绝写入，不让写原语跟着链接写出边界。
        return ToolResult(
            content=(
                f"错误：拒绝写入 {raw_path}：{exc}。路径在判定之后被改动，"
                "请重新发起写入；工作区里指向别处的符号链接不能当作写入路径。"
            ),
            is_error=True,
            metadata={"path": target, "path_swapped": True},
        )
    except SnapshotError as exc:
        # 快照失败拒绝写（ADR-0020）：宁可报错，也不写一份不可逆的改动。
        return ToolResult(
            content=f"错误：无法创建写前快照，未写入 {raw_path}：{exc}",
            is_error=True,
            metadata={"path": target, "snapshot_failed": True},
        )
    except OSError as exc:
        return ToolResult(
            content=f"错误：无法写入 {raw_path}：{exc}",
            is_error=True,
            metadata={"path": target},
        )

    created = not existed_before
    metadata: dict[str, Any] = {
        # ``Path`` 而非 ``str``：M2-1 的类型标签让它落盘读回仍是 Path，
        # M4 的标记与 M5 的快照都靠它做跨平台比较。
        "path": target,
        "bytes_before": before,
        "bytes_after": after,
        "created": created,
        # 写进去的内容指纹：撤销前比对"文件还是不是这次写入的结果"。
        "sha256_after": hashlib.sha256(encoded).hexdigest(),
    }
    if snapshot is not None:
        metadata["snapshot_ref"] = snapshot.ref
        metadata["existed"] = snapshot.existed
    return ToolResult(
        content=(
            f"已{'创建' if created else '覆盖'} {raw_path}"
            f"（{after} 字节{'' if created else f'，原 {before} 字节'}）。"
        ),
        is_error=False,
        metadata=metadata,
    )


def make_write_file_tool() -> Tool:
    """构造内置 ``write_file`` 原语工具。"""
    return Tool(
        name="write_file",
        description=(
            "把完整内容写入一个文件（整文件覆盖）。"
            "修改已有文件的一部分请优先使用 edit_file，运行命令请使用 bash。"
        ),
        parameters=WRITE_FILE_SCHEMA,
        execute=_execute,
        access=ToolAccess(action="write", path_args=("path",)),
    )
