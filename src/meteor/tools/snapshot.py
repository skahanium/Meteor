"""写前文件快照存储（M5-9 / ADR-0020）。

只做**单文件写前快照**：结构化写原语（``write_file`` / ``edit_file``）在原子替换前
把目标文件的当前字节复制进快照目录，目标不存在则记 ``existed=False``（无需前像）。

五条纪律：

* **原子落盘**：快照先写同目录临时文件再 ``os.replace``，失败不留半截文件；
* **映射可查**：文件名以 ``tool_call_id + 路径哈希`` 为基础，``manifest.jsonl``
  记录 ref → 原路径的映射，``restore(ref)`` 据此把前像原子写回原路径；
* **引用唯一**：同一个 ``tool_call_id`` 再次写同一个文件（模型复用 id、同一批里
  重复 id）时分配新的 ref——绝不让后一次捕获覆盖前一张前像，否则 undo 会还原出
  错误的字节；
* **前像有上限**：目标文件超过 ``MAX_SNAPSHOT_BYTES`` 时拒绝捕获（写原语因此拒绝写），
  不会为了 10 个字节的覆盖去复制一个几 GB 的文件；
* **同路径有链**：每条清单记录记下同一路径上一次捕获的 ``prev_ref``。工具结果的
  记账顺序是调用顺序，而并行写同一文件时实际写入顺序可能不同——undo 还原同一路径
  的多个前像时按这条捕获链逆序，才能回到最早那张前像；
* **目录私有**：快照目录按约定是宪法层（``<state_dir>/snapshots/<session_id>/``，
  ``0o700``），模型不可读写；本模块只由 harness 调用，**不在内部二次解析目标路径**
  （调用方必须传入判定过的规范化路径，防 TOCTOU）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "MANIFEST_NAME",
    "MAX_SNAPSHOT_BYTES",
    "SnapshotError",
    "SnapshotRef",
    "SnapshotStore",
]

#: 快照清单文件名（位于快照根目录下）。
MANIFEST_NAME = "manifest.jsonl"

#: 单个前像的大小上限（字节，**拍的，待实测调整**）。超过即拒绝捕获——写原语随之
#: 拒绝写入。``MAX_WRITE_BYTES``（2MB）限制的是**写入内容**，被覆盖的旧文件可能大得多；
#: 没有这个上限，一次很小的覆盖就可能复制几 GB。
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024


class SnapshotError(Exception):
    """快照读写失败：目录不可用、快照缺失、清单损坏等。"""


@dataclass(frozen=True)
class SnapshotRef:
    """一次写前快照的引用与元信息。"""

    ref: str
    existed: bool
    bytes_before: int


@dataclass(frozen=True)
class _ManifestEntry:
    ref: str
    tool_call_id: str
    path: Path
    existed: bool
    bytes_before: int
    #: 同一路径上一次捕获的 ref（没有则为 ``None``）；undo 按它逆序还原同一文件。
    prev_ref: str | None = None


class SnapshotStore:
    """单个会话的写前快照存储（根目录由 session wiring 注入）。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    @property
    def manifest_path(self) -> Path:
        """快照清单路径。"""
        return self.root / MANIFEST_NAME

    # -- 捕获与还原 -------------------------------------------------------- #

    def capture(self, target: Path, tool_call_id: str) -> SnapshotRef:
        """在写入前捕获 ``target`` 的前像并登记到清单。

        * 目标存在 → 逐字节复制到快照目录；
        * 目标不存在 → 记 ``existed=False``（无需存内容，撤销即删除）；
        * 符号链接 / 目录 / 其他非普通文件 → 拒绝（不跟随链接，避免快照目标漂移）。
        """
        target_path = Path(target)
        if target_path.is_symlink():
            raise SnapshotError(f"不支持对符号链接创建写前快照：{target_path}")
        data: bytes | None = None
        existed = False
        bytes_before = 0
        if target_path.exists():
            if not target_path.is_file():
                raise SnapshotError(f"写前快照目标不是普通文件：{target_path}")
            try:
                # 多读 1 个字节来判断是否超限：超限的大文件不会被整个读进内存。
                with target_path.open("rb") as fh:
                    data = fh.read(MAX_SNAPSHOT_BYTES + 1)
            except OSError as exc:
                raise SnapshotError(f"无法读取写前快照目标 {target_path}：{exc}") from exc
            if len(data) > MAX_SNAPSHOT_BYTES:
                raise SnapshotError(
                    f"目标文件超过写前快照上限 {MAX_SNAPSHOT_BYTES} 字节，拒绝写入"
                    + "（这次写入将无法撤销）。大文件请改用 bash 写入，或先精简文件。"
                )
            existed = True
            bytes_before = len(data)

        with self._lock:
            self._ensure_root()
            entries = self._load_manifest()
            ref = self._unique_ref(_make_ref(tool_call_id, target_path), entries)
            prev_ref = _latest_ref_for_path(entries, target_path)
            snapshot_path: Path | None = None
            if data is not None:
                snapshot_path = self.root / ref
                self._write_snapshot_file(snapshot_path, data)
            try:
                self._append_manifest(
                    _ManifestEntry(
                        ref=ref,
                        tool_call_id=tool_call_id,
                        path=target_path,
                        existed=existed,
                        bytes_before=bytes_before,
                        prev_ref=prev_ref,
                    )
                )
            except BaseException:
                # 清单没记上就不算快照：清掉刚写的内容文件，避免孤儿/半截快照。
                if snapshot_path is not None:
                    snapshot_path.unlink(missing_ok=True)
                raise
        return SnapshotRef(ref=ref, existed=existed, bytes_before=bytes_before)

    def _unique_ref(self, base: str, entries: dict[str, _ManifestEntry]) -> str:
        """给同一 ``(tool_call_id, 路径)`` 的再次捕获分配不冲突的 ref。"""
        if base not in entries and not (self.root / base).exists():
            return base
        stem = base[: -len(".snap")]
        index = 1
        while True:
            candidate = f"{stem}-{index}.snap"
            if candidate not in entries and not (self.root / candidate).exists():
                return candidate
            index += 1

    def restore(self, ref: str) -> SnapshotRef:
        """把 ``ref`` 的前像原子写回它原来的目标路径。

        ``existed=False`` 的快照没有前像内容，返回元信息且**不修改目标**；
        是否删除目标由调用方（undo）根据 ``existed`` 决定。
        """
        with self._lock:
            entry = self._lookup(ref)
            if not entry.existed:
                return SnapshotRef(
                    ref=entry.ref, existed=False, bytes_before=entry.bytes_before
                )
            snapshot_path = self._resolve_snapshot_path(entry.ref)
            try:
                data = snapshot_path.read_bytes()
            except OSError as exc:
                raise SnapshotError(f"快照文件缺失或不可读：{entry.ref}（{exc}）") from exc
            self._restore_to(entry.path, data)
            return SnapshotRef(
                ref=entry.ref, existed=True, bytes_before=entry.bytes_before
            )

    def exists(self, ref: str) -> bool:
        """``ref`` 是否可还原：清单有条目，且需要前像时快照文件也在。"""
        if not _is_safe_ref(ref):
            return False
        with self._lock:
            try:
                entry = self._load_manifest().get(ref)
            except SnapshotError:
                return False
            if entry is None:
                return False
            if not entry.existed:
                return True
            return (self.root / entry.ref).is_file()

    def original_path(self, ref: str) -> Path:
        """返回 ``ref`` 对应快照记录的原目标路径（不存在则抛 ``SnapshotError``）。"""
        with self._lock:
            return self._lookup(ref).path

    def predecessor(self, ref: str) -> str | None:
        """同一路径上一次捕获的 ref（没有或清单不可读时返回 ``None``）。

        undo 用它确定同一文件多个前像的还原顺序：**按捕获链逆序**，而不是按
        副作用事件的记账顺序（并行写同一文件时两者可能不同）。
        """
        if not _is_safe_ref(ref):
            return None
        with self._lock:
            try:
                return self._load_manifest()[ref].prev_ref
            except (KeyError, SnapshotError):
                return None

    def import_refs(self, source: SnapshotStore, refs: Iterable[str]) -> int:
        """把别的会话里的快照（清单条目 + 前像文件）复制进本存储，返回复制了几条。

        分叉出来的会话带着分叉点之前的全部 ``SideEffectEvent`` / ``SnapshotEvent``，
        却没有那些事件指向的前像——不复制的话，分叉会话里"撤销分叉点之前的写入"必然
        失败（快照缺失），而日志明明说它可撤销。ref 保持不变（事件里的引用才对得上）。
        已经存在的 ref 跳过（幂等）。
        """
        copied = 0
        with self._lock:
            existing = self._load_manifest()
            for ref in refs:
                if ref in existing or not _is_safe_ref(ref):
                    continue
                entry = source._lookup(ref)
                source_path = source._resolve_snapshot_path(ref)
                if entry.existed:
                    if not source_path.is_file():
                        raise SnapshotError(f"源会话的快照文件缺失：{source_path}")
                    data = source_path.read_bytes()
                    self._ensure_root()
                    self._write_snapshot_file(self._resolve_snapshot_path(ref), data)
                self._ensure_root()
                self._append_manifest(entry)
                existing[ref] = entry
                copied += 1
        return copied

    def discard(self, ref: str) -> bool:
        """丢弃一条尚未真正生效的快照（写入失败/取消后的清理）。

        移除快照文件与清单条目，避免留下半截或孤儿快照；清单以原子替换重写。
        找不到该 ref 时返回 ``False``（幂等）。
        """
        if not _is_safe_ref(ref):
            return False
        with self._lock:
            if not self.manifest_path.is_file():
                return False
            entries = self._load_manifest()
            entry = entries.pop(ref, None)
            if entry is None:
                return False
            if entry.existed:
                (self.root / entry.ref).unlink(missing_ok=True)
            self._rewrite_manifest(entries)
        return True

    # -- 内部：目录、清单与原子写 ------------------------------------------ #

    def _ensure_root(self) -> None:
        if self.root.exists() and not self.root.is_dir():
            raise SnapshotError(f"快照根目录被文件占用：{self.root}")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                os.chmod(self.root, 0o700)
        except OSError as exc:
            raise SnapshotError(f"无法创建快照目录 {self.root}：{exc}") from exc

    def _write_snapshot_file(self, path: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(self.root)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if sys.platform != "win32":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        except BaseException as exc:
            tmp_path.unlink(missing_ok=True)
            if isinstance(exc, OSError):
                raise SnapshotError(f"无法写入快照文件 {path}：{exc}") from exc
            raise

    def _restore_to(self, target: Path, data: bytes) -> None:
        if target.is_dir():
            raise SnapshotError(f"无法还原：目标路径是目录：{target}")
        tmp_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            raise SnapshotError(f"无法还原快照到 {target}：{exc}") from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _append_manifest(self, entry: _ManifestEntry) -> None:
        line = _manifest_line(entry)
        try:
            with self.manifest_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise SnapshotError(f"无法写入快照清单 {self.manifest_path}：{exc}") from exc

    def _rewrite_manifest(self, entries: dict[str, _ManifestEntry]) -> None:
        if not entries:
            self.manifest_path.unlink(missing_ok=True)
            return
        lines = [_manifest_line(item) for item in entries.values()]
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{MANIFEST_NAME}.", suffix=".tmp", dir=str(self.root)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.manifest_path)
        except BaseException as exc:
            tmp_path.unlink(missing_ok=True)
            if isinstance(exc, OSError):
                raise SnapshotError(f"无法更新快照清单：{exc}") from exc
            raise

    def _lookup(self, ref: str) -> _ManifestEntry:
        if not _is_safe_ref(ref):
            raise SnapshotError(f"非法的快照引用：{ref!r}")
        entry = self._load_manifest().get(ref)
        if entry is None:
            raise SnapshotError(f"快照不存在：{ref}")
        return entry

    def _resolve_snapshot_path(self, ref: str) -> Path:
        if not _is_safe_ref(ref):
            raise SnapshotError(f"非法的快照引用：{ref!r}")
        return self.root / ref

    def _load_manifest(self) -> dict[str, _ManifestEntry]:
        if not self.manifest_path.is_file():
            return {}
        try:
            raw = self.manifest_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SnapshotError(f"无法读取快照清单 {self.manifest_path}：{exc}") from exc
        entries: dict[str, _ManifestEntry] = {}
        for number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            entry = _parse_manifest_line(line, number, self.manifest_path)
            entries[entry.ref] = entry
        return entries


def _make_ref(tool_call_id: str, target: Path) -> str:
    """由 ``tool_call_id`` 与目标路径哈希生成稳定且唯一的快照文件名。

    前段是可读的 ``tool_call_id`` 净化前缀，后段对 ``tool_call_id + 路径`` 整体取哈希：
    长 id 截断或不同 id 净化后撞名时，仍由哈希区分，避免快照互相覆盖。
    """
    safe_id = "".join(
        ch if ch.isalnum() or ch in "-_" else "_" for ch in tool_call_id
    )[:48] or "call"
    digest = hashlib.sha256(
        f"{tool_call_id}\0{target}".encode("utf-8")
    ).hexdigest()[:24]
    return f"{safe_id}-{digest}.snap"


def _is_safe_ref(ref: str) -> bool:
    """快照引用必须是我们生成的安全文件名（拒绝路径分隔符与 ``..``）。"""
    return bool(ref) and "/" not in ref and "\\" not in ref and Path(ref).name == ref


def _parse_manifest_line(line: str, number: int, path: Path) -> _ManifestEntry:
    try:
        row: Any = json.loads(line)
    except json.JSONDecodeError as exc:
        raise SnapshotError(
            f"快照清单第 {number} 行不是合法 JSON：{path.name}（{exc.msg}）"
        ) from exc
    if not isinstance(row, dict):
        raise SnapshotError(f"快照清单第 {number} 行必须是 JSON 对象：{path.name}")
    ref = row.get("ref")
    tool_call_id = row.get("tool_call_id")
    target = row.get("path")
    existed = row.get("existed")
    bytes_before = row.get("bytes_before")
    if not isinstance(ref, str) or not _is_safe_ref(ref):
        raise SnapshotError(f"快照清单第 {number} 行的 ref 非法：{ref!r}")
    if not isinstance(tool_call_id, str):
        raise SnapshotError(f"快照清单第 {number} 行的 tool_call_id 非法")
    if not isinstance(target, str) or not target:
        raise SnapshotError(f"快照清单第 {number} 行的 path 非法")
    if not isinstance(existed, bool):
        raise SnapshotError(f"快照清单第 {number} 行的 existed 必须是布尔值")
    if not isinstance(bytes_before, int) or isinstance(bytes_before, bool):
        raise SnapshotError(f"快照清单第 {number} 行的 bytes_before 必须是整数")
    prev_ref = row.get("prev_ref")
    if prev_ref is not None and (not isinstance(prev_ref, str) or not _is_safe_ref(prev_ref)):
        raise SnapshotError(f"快照清单第 {number} 行的 prev_ref 非法：{prev_ref!r}")
    return _ManifestEntry(
        ref=ref,
        tool_call_id=tool_call_id,
        path=Path(target),
        existed=existed,
        bytes_before=bytes_before,
        prev_ref=prev_ref,
    )


def _manifest_line(entry: _ManifestEntry) -> str:
    return json.dumps(
        {
            "ref": entry.ref,
            "tool_call_id": entry.tool_call_id,
            "path": str(entry.path),
            "existed": entry.existed,
            "bytes_before": entry.bytes_before,
            "prev_ref": entry.prev_ref,
        },
        ensure_ascii=False,
    )


def _latest_ref_for_path(
    entries: dict[str, _ManifestEntry], path: Path
) -> str | None:
    """清单里同一路径最近一次捕获的 ref（清单按追加顺序，取最后一个）。"""
    for entry in reversed(tuple(entries.values())):
        if entry.path == path:
            return entry.ref
    return None
