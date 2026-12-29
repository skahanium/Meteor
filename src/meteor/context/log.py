"""会话事件日志接缝（EventLog）与两种实现。

遵循 ADR-0008（日志是唯一事实来源）：
日志只追加、不改写已有记录；每条事件携带 ``agent_id`` / ``parent_id`` 与单调递增的
全局序号 ``seq``。上下文投影与主循环只依赖 ``EventLog`` 协议，
所以从内存实现换成落盘实现时，它们一行都不用改。

两种实现：

* ``InMemoryLog``：进程内列表，用于测试与一次性任务；
* ``FileSessionLog``：append-only JSONL 文件，用于真实会话（可恢复、可分叉、可审计）。

``FileSessionLog`` 的三条纪律（ADR-0017）：

1. **首行是格式头**，不属于事件序列；格式版本不匹配时明确报错，
   绝不"尽力解析"——旧会话不该因为格式升级而读出一份变形的历史；
2. **崩溃留下的尾部半行不是数据损坏**：那次 ``append()`` 本就没返回给调用方，
   丢弃它并记入 ``warnings``；但**中间行**损坏必须抛错，静默跳过等于伪造历史；
3. **只在 turn 边界同步**：每行都 ``flush()``（进程内异常不丢数据），
   只在 ``TurnFinishedEvent`` 处 ``fsync()``（磁盘同步很贵），
   崩溃后最多丢失当前未完成的一轮——这正是恢复语义本身允许的范围。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol, TextIO, TypeVar

from meteor.types import (
    LOG_FORMAT_VERSION,
    LogEvent,
    TurnFinishedEvent,
    UndoEvent,
    event_from_dict,
    utc_now,
)

__all__ = [
    "EventLog",
    "InMemoryLog",
    "FileSessionLog",
    "SessionLogError",
    "LogFormatError",
    "LogCorruptedError",
    "LOG_HEADER_MARKER",
    "read_events_readonly",
]

_E = TypeVar("_E", bound=LogEvent)

#: 日志首行的判别标记。
LOG_HEADER_MARKER = "log_header"


class SessionLogError(ValueError):
    """会话日志读写失败的基类。"""


class LogFormatError(SessionLogError):
    """日志格式版本不匹配或首行不是 Meteor 日志头。"""


class LogCorruptedError(SessionLogError):
    """日志中间行损坏——静默跳过等于伪造历史，所以必须报错。"""


class EventLog(Protocol):
    """只追加的会话事件日志协议。"""

    def append(self, event: _E) -> _E:
        """追加一条事件，自动分配单调递增序号并返回落账后的事件副本。"""
        ...

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        """按时间顺序返回属于指定智能体的全部事件。"""
        ...

    def all_events(self) -> tuple[LogEvent, ...]:
        """按时间顺序返回整棵智能体树的全部事件。"""
        ...


class InMemoryLog:
    """内存只追加日志（测试与一次性任务用）。"""

    def __init__(self) -> None:
        self._events: list[LogEvent] = []
        self._seq: int = 0

    def append(self, event: _E) -> _E:
        """追加事件并**始终**重新分配序号。

        调用方传入的 ``seq`` 一律被覆盖：序号是日志的位置属性，只能由日志自己分配，
        否则日志重放、恢复与分叉都会失去"每条事件唯一且单调"的前提。
        """
        self._seq += 1
        stamped = replace(event, seq=self._seq)
        self._events.append(stamped)
        return stamped

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        return tuple(event for event in self._events if event.agent_id == agent_id)

    def all_events(self) -> tuple[LogEvent, ...]:
        return tuple(self._events)

    def __len__(self) -> int:
        return len(self._events)


def read_events_readonly(path: str | Path) -> tuple[tuple[LogEvent, ...], tuple[str, ...]]:
    """**只读**读出一份日志的事件与告警，**绝不修改文件**。

    分叉要从源日志复制前缀，而"原日志一字不动"是硬要求（ADR-0017）。
    ``FileSessionLog`` 打开时会修复尾部半行（截断文件）——对恢复是对的，
    对分叉却是越权：分叉只是读，从没被授权修别人的日志。
    所以分叉必须走这里。

    Returns:
        ``(事件, 告警)``：事件按 ``seq`` 升序；告警描述被跳过的尾部半行等。

    Raises:
        LogFormatError: 首行不是 Meteor 日志头，或格式版本不匹配。
        LogCorruptedError: 中间行损坏（静默跳过等于伪造历史）。
        FileNotFoundError: 文件不存在。
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"会话日志不存在：{file_path}")

    raw_bytes = file_path.read_bytes()
    if not raw_bytes:
        return (), ()

    warnings: list[str] = []
    # 与 FileSessionLog._repair_tail 保持严格一致：
    # 只有**缺少末尾换行**的最后一行才可能是写入中途崩溃留下的残行；
    # 带换行符的损坏行（即使是最后一条事件）说明该行已写完却内容损坏，必须报错。
    has_unterminated_tail = not raw_bytes.endswith(b"\n")
    raw_lines = raw_bytes.split(b"\n")

    header_seen = False
    parsed: list[LogEvent] = []
    for number, raw_line in enumerate(raw_lines, start=1):
        is_unterminated_last = has_unterminated_tail and number == len(raw_lines)
        if not raw_line.strip():
            continue
        try:
            stripped = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            if is_unterminated_last:
                warnings.append(
                    f"跳过崩溃留下的尾部残行（第 {number} 行，{len(raw_line)} 字节）：{file_path.name}"
                )
                break
            raise LogCorruptedError(
                f"{file_path.name} 第 {number} 行不是合法 UTF-8：{exc.reason}"
            ) from exc

        if not header_seen:
            if is_unterminated_last:
                # 仅首行且缺换行：尝试按日志头解析，若完整则接受，残缺则报错
                _validate_header_line(stripped, number, file_path.name)
                header_seen = True
                continue
            _validate_header_line(stripped, number, file_path.name)
            header_seen = True
            continue

        try:
            row = json.loads(stripped)
        except json.JSONDecodeError as exc:
            if is_unterminated_last:
                warnings.append(
                    f"跳过崩溃留下的尾部残行（第 {number} 行，{len(raw_line)} 字节）：{file_path.name}"
                )
                break
            raise LogCorruptedError(
                f"{file_path.name} 第 {number} 行不是合法 JSON：{exc.msg}"
            ) from exc
        try:
            parsed.append(event_from_dict(row))
        except ValueError as exc:
            if is_unterminated_last:
                warnings.append(
                    f"跳过崩溃留下的尾部残行（第 {number} 行，{len(raw_line)} 字节）：{file_path.name}"
                )
                break
            raise LogCorruptedError(
                f"{file_path.name} 第 {number} 行不是合法事件：{exc}"
            ) from exc

    if not header_seen:
        return (), tuple(warnings)

    parsed.sort(key=lambda event: event.seq)
    return tuple(parsed), tuple(warnings)


def _validate_header_line(line: str, number: int, name: str) -> None:
    """校验日志头（模块级版本，供 ``read_events_readonly`` 与类共用）。"""
    try:
        row: Any = json.loads(line)
    except json.JSONDecodeError as exc:
        raise LogFormatError(f"{name} 第 {number} 行（日志头）不是合法 JSON：{exc.msg}") from exc
    if not isinstance(row, dict) or row.get("__meteor__") != LOG_HEADER_MARKER:
        raise LogFormatError(
            f"{name} 首行不是 Meteor 会话日志头"
            + f"（缺少 \"__meteor__\": \"{LOG_HEADER_MARKER}\"）"
        )
    version = row.get("version")
    if version != LOG_FORMAT_VERSION:
        raise LogFormatError(
            f"{name} 的日志格式版本不匹配：文件为 {version!r}，"
            + f"当前支持 {LOG_FORMAT_VERSION}"
        )


class FileSessionLog:
    """append-only JSONL 会话日志（ADR-0008 / ADR-0017）。

    文件结构::

        {"__meteor__": "log_header", "version": 1, "created": "..."}
        {"type": "turn_started", "agent_id": "root", "seq": 1, ...}
        {"type": "user_message", "agent_id": "root", "seq": 2, ...}

    **读取走内存镜像**：打开时把文件完整读入并解析，之后 ``append()`` 同时写文件与镜像，
    读侧不再重复解析。代价是**看不见其他进程的追加**——跨进程并发写不在 M2 范围内
    （ADR-0017 留了锁接口，未实现）。恢复时由新进程重新打开，文件仍是唯一事实来源。

    典型用法::

        with FileSessionLog(path) as log:
            agent = AgentHandle(..., log=log)
            ...
    """

    def __init__(self, path: str | Path, *, create: bool = True) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._events: list[LogEvent] = []
        self._seq = 0
        #: 读取过程中的问题（尾部半行被丢弃等），只增不减，供排障读取。
        self.warnings: list[str] = []
        self._handle: TextIO | None = None

        if self._path.exists():
            self._repair_tail()
            self._load()
        elif create:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self._path.open("w", encoding="utf-8", newline="\n")
            self._write_header()
        else:
            raise FileNotFoundError(f"会话日志不存在：{self._path}")

        if self._handle is None:
            self._handle = self._path.open("a", encoding="utf-8", newline="\n")

    # -- 属性与生命周期 ---------------------------------------------------- #

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        """刷盘并关闭文件句柄（重复调用安全）。"""
        with self._lock:
            if self._handle is not None:
                self._handle.flush()
                self._handle.close()
                self._handle = None

    def __enter__(self) -> FileSessionLog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- 写入 -------------------------------------------------------------- #

    def append(self, event: _E) -> _E:
        """追加一条事件：分配序号 → 写一行 → flush（turn 边界再 fsync）。"""
        with self._lock:
            if self._handle is None:
                raise SessionLogError(f"会话日志已关闭，无法追加：{self._path}")

            # 先序列化、再分配序号：序列化失败（事件里有不可 JSON 化的值）时如果已经
            # ``+1``，下一条事件就会拿到跳过的序号，日志从此"seq 不连续"——严格恢复与
            # 分叉自检都会拒绝这个会话，而原因只是一次失败的追加。
            stamped = replace(event, seq=self._seq + 1)
            line = json.dumps(stamped.to_dict(), ensure_ascii=False)
            self._seq += 1
            self._handle.write(line + "\n")
            # 每行都 flush：进程内异常不丢已写数据；fsync 很贵，只在 turn 边界做。
            self._handle.flush()
            # TurnFinished / UndoEvent 是语义边界：落盘同步一次（撤销已改真实文件）。
            if isinstance(stamped, (TurnFinishedEvent, UndoEvent)):
                os.fsync(self._handle.fileno())

            self._events.append(stamped)
            return stamped

    # -- 读取 -------------------------------------------------------------- #

    def all_events(self) -> tuple[LogEvent, ...]:
        return tuple(self._events)

    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]:
        return tuple(event for event in self._events if event.agent_id == agent_id)

    def __len__(self) -> int:
        return len(self._events)

    # -- 打开时的修复与加载 ------------------------------------------------ #

    def _write_header(self) -> None:
        assert self._handle is not None
        header = {
            "__meteor__": LOG_HEADER_MARKER,
            "version": LOG_FORMAT_VERSION,
            "created": utc_now(),
        }
        self._handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def _repair_tail(self) -> None:
        """修复崩溃留下的尾部残行。

        两种情况必须分开处理：

        * **完整 JSON 但缺换行**（写完内容、崩溃在换行之前）：这是真实事件，
          补上换行即可，不能丢；
        * **不完整 JSON**（写到一半被杀）：那次 ``append()`` 本就没返回给调用方，
          截掉并记入 ``warnings``。**必须截掉**，否则下次追加会接在同一行上，
          把一行完整的 JSON 变成垃圾，进而被误判成"中间行损坏"。
        """
        raw = self._path.read_bytes()
        if not raw or raw.endswith(b"\n"):
            return

        last_nl = raw.rfind(b"\n")
        tail = raw[last_nl + 1 :]
        if not tail.strip():
            # 只有空白残留：直接截掉
            with self._path.open("r+b") as fh:
                fh.truncate(last_nl + 1)
            return

        try:
            row = json.loads(tail.decode("utf-8"))
            if not isinstance(row, dict):
                raise ValueError("尾部残行不是 JSON 对象")
            if row.get("__meteor__") != LOG_HEADER_MARKER:
                event_from_dict(row)  # 校验它确实是完整事件
            keep = True
        except (UnicodeDecodeError, ValueError):
            keep = False

        if keep:
            with self._path.open("ab") as fh:
                fh.write(b"\n")
            self.warnings.append(
                f"日志末尾有完整但缺换行的一行，已补上换行：{self._path.name}"
            )
        else:
            with self._path.open("r+b") as fh:
                fh.truncate(last_nl + 1)
            self.warnings.append(
                f"丢弃崩溃留下的尾部半行（{len(tail)} 字节）：{self._path.name}"
            )

    def _load(self) -> None:
        """把文件完整读入并解析成内存镜像，同时确定续接的 ``seq``。"""
        raw_text = self._path.read_text(encoding="utf-8")
        lines = raw_text.split("\n")

        header_seen = False
        parsed: list[LogEvent] = []
        for number, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue

            if not header_seen:
                self._validate_header(stripped, number)
                header_seen = True
                continue

            try:
                row = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise LogCorruptedError(
                    f"{self._path.name} 第 {number} 行不是合法 JSON：{exc.msg}"
                ) from exc
            try:
                parsed.append(event_from_dict(row))
            except ValueError as exc:
                raise LogCorruptedError(
                    f"{self._path.name} 第 {number} 行不是合法事件：{exc}"
                ) from exc

        if not header_seen:
            # 空文件：视作全新日志，由调用方补写格式头
            self._handle = self._path.open("a", encoding="utf-8", newline="\n")
            self._write_header()
            return

        parsed.sort(key=lambda event: event.seq)
        self._events = parsed
        self._seq = max((event.seq for event in parsed), default=0)

    def _validate_header(self, line: str, number: int) -> None:
        """校验日志头：与模块级 ``_validate_header_line`` 是同一份逻辑。"""
        _validate_header_line(line, number, self._path.name)
