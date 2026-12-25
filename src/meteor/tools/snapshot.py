"""写前文件快照存储（M5-9 / ADR-0020）。

只做**单文件写前快照**：结构化写原语（``write_file`` / ``edit_file``）在原子替换前
把目标文件的当前字节复制进快照目录，目标不存在则记 ``existed=False``（无需前像）。

三条纪律：

* **原子落盘**：快照先写同目录临时文件再 ``os.replace``，失败不留半截文件；
* **映射可查**：文件名由 ``tool_call_id + 路径哈希`` 生成，``manifest.jsonl``
  记录 ref → 原路径的映射，``restore(ref)`` 据此把前像原子写回原路径；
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["MANIFEST_NAME", "SnapshotError", "SnapshotRef", "SnapshotStore"]

#: 快照清单文件名（位于快照根目录下）。
MANIFEST_NAME = "manifest.jsonl"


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
        if target_path.exists():
            if not target_path.is_file():
                raise SnapshotError(f"写前快照目标不是普通文件：{target_path}")
            try:
                data: bytes | None = target_path.read_bytes()
            except OSError as exc:
                raise SnapshotError(f"无法读取写前快照目标 {target_path}：{exc}") from exc
            existed = True
            bytes_before = len(data)
        else:
            data = None
            existed = False
            bytes_before = 0

        ref = _make_ref(tool_call_id, target_path)
        with self._lock:
            self._ensure_root()
            snapshot_path = self.root / ref
            if data is not None:
                self._write_snapshot_file(snapshot_path, data)
            else:
                snapshot_path = None
            try:
                self._append_manifest(
                    _ManifestEntry(
                        ref=ref,
                        tool_call_id=tool_call_id,
                        path=target_path,
                        existed=existed,
                        bytes_before=bytes_before,
                    )
                )
            except BaseException:
                # 清单没记上就不算快照：清掉刚写的内容文件，避免孤儿/半截快照。
                if snapshot_path is not None:
                    snapshot_path.unlink(missing_ok=True)
                raise
        return SnapshotRef(ref=ref, existed=existed, bytes_before=bytes_before)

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
        line = json.dumps(
            {
                "ref": entry.ref,
                "tool_call_id": entry.tool_call_id,
                "path": str(entry.path),
                "existed": entry.existed,
                "bytes_before": entry.bytes_before,
            },
            ensure_ascii=False,
        )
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
        lines = [
            json.dumps(
                {
                    "ref": item.ref,
                    "tool_call_id": item.tool_call_id,
                    "path": str(item.path),
                    "existed": item.existed,
                    "bytes_before": item.bytes_before,
                },
                ensure_ascii=False,
            )
            for item in entries.values()
        ]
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
    return _ManifestEntry(
        ref=ref,
        tool_call_id=tool_call_id,
        path=Path(target),
        existed=existed,
        bytes_before=bytes_before,
    )
