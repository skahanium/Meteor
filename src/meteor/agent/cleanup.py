"""中断清理：资源登记簿、spill 清理与未收尾 turn 的兜底（M5-7）。

三条纪律：

* **清理挂在循环外面**：循环只做编排，资源清理通过 ``CleanupRegistry`` 注册；
  挂载点是 ``CancelToken.on_cancel``（M5-7 起生产接入），取消时按 LIFO 执行；
* **失败隔离**：单个清理回调抛异常不阻断其余回调，异常记入 ``errors``；
* **一次性**：``run()`` 执行后清空登记，重复调用安全且不重复执行；运行期间新登记的回调
  留到下一次。spill 清理只删除目录内的文件，不递归、不删父目录。

spill 目录（完整工具输出的落盘位置）只在**会话关闭**时清空——中途取消仍保留，
下一轮还能读得到“完整输出在哪”。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from meteor.cancel import CancelToken
from meteor.types import (
    AgentFinishedEvent,
    AgentStatus,
    AssistantMessageEvent,
    LogEvent,
    ToolResultBlock,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
)

__all__ = [
    "CleanupRegistry",
    "clear_spill_dir",
    "abort_unfinished_turn",
    "close_host_turns",
]

_ABORTED_TOOL_MESSAGE = "错误：本轮因未捕获异常中断，该工具调用没有产生结果。"


@dataclass
class _CleanupEntry:
    label: str
    callback: Callable[[str], None]
    #: 反注册后置假；``run()`` 已取走快照时据此跳过。
    active: bool = True


@dataclass
class CleanupRegistry:
    """资源清理回调登记簿（可按 LIFO 执行、可反注册、异常隔离）。"""

    _entries: list[_CleanupEntry] = field(default_factory=list, init=False, repr=False)
    #: 最近一次 ``run()`` 中失败的回调（不打断其余清理，供诊断读取）。
    errors: list[str] = field(default_factory=list, init=False)

    def __len__(self) -> int:
        return len(self._entries)

    def register(
        self, callback: Callable[[str], None], *, name: str = ""
    ) -> Callable[[], None]:
        """登记一个清理回调（参数是触发原因）；返回反注册函数。"""
        label = name or f"cleanup-{len(self._entries) + 1}"
        entry = _CleanupEntry(label=label, callback=callback)
        self._entries.append(entry)

        def unsubscribe() -> None:
            # 即使 run() 已经取走快照、正要执行到它，反注册之后也不再执行。
            entry.active = False
            try:
                self._entries.remove(entry)
            except ValueError:
                pass

        return unsubscribe

    def attach(self, token: CancelToken) -> Callable[[], None]:
        """把登记簿挂到取消令牌上（取消时以取消原因执行清理），返回反注册函数。"""
        return token.on_cancel(self.run)

    def clear(self) -> None:
        """清空全部登记（会话关闭后释放引用，避免回调泄漏）。"""
        self._entries.clear()

    def run(self, reason: str = "cleanup") -> None:
        """按 LIFO 执行全部已登记回调；单个失败记入 ``errors`` 并继续。

        执行前先取走并清空登记（一次性），所以取消之后再关闭会话不会重复清理；
        回调执行期间新登记的条目留给下一次 ``run()``；执行期间被反注册的条目会跳过。
        """
        entries = list(self._entries)
        self._entries.clear()
        for entry in reversed(entries):
            if not entry.active:
                continue
            try:
                entry.callback(reason)
            except Exception as exc:
                self.errors.append(f"{entry.label}: {type(exc).__name__}: {exc}")


def clear_spill_dir(directory: Path | None) -> int:
    """清空 spill 目录里的**文件**（不递归、不删除目录本身）；返回删除数量。

    spill 文件是工具完整输出的落盘副本（``<tool>-<call_id>.txt``），都直接放在
    会话临时目录顶层。只删文件/符号链接，不删子目录与父目录——避免误删非 spill
    内容（风险表：只清 ``full_output_dir`` 下的工具输出文件，不 ``rmtree`` 父目录）。
    """
    if directory is None:
        return 0
    root = Path(directory)
    # 根目录本身是符号链接（模型用 bash 把 tmp/<id> 换成了链接）：不跟着走进去删别人的文件。
    if root.is_symlink() or not root.is_dir():
        return 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        try:
            if entry.is_dir() and not entry.is_symlink():
                continue
            entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


class _TurnLog(Protocol):
    def events_for(self, agent_id: str) -> tuple[LogEvent, ...]: ...


class _TurnAgent(Protocol):
    id: str
    parent_id: str | None
    status: AgentStatus
    active_tool_calls: tuple[str, ...]

    @property
    def log(self) -> _TurnLog: ...

    def record(self, event: LogEvent) -> object: ...


def _pair_aborted_tool_calls(agent: _TurnAgent, events: tuple[LogEvent, ...]) -> None:
    """给最后一轮助手回复里尚未配对的 ``tool_call_id`` 补错误结果（异常兜底）。"""
    assistant = next(
        (event for event in reversed(events) if isinstance(event, AssistantMessageEvent)),
        None,
    )
    if assistant is None or not assistant.message.tool_calls:
        return
    resolved = {
        event.result.tool_call_id
        for event in events
        if isinstance(event, ToolResultEvent) and event.seq > assistant.seq
    }
    for call in assistant.message.tool_calls:
        if call.id in resolved:
            continue
        try:
            agent.record(
                ToolResultEvent(
                    agent_id=agent.id,
                    parent_id=agent.parent_id,
                    name=call.name,
                    result=ToolResultBlock(
                        tool_call_id=call.id,
                        content=_ABORTED_TOOL_MESSAGE,
                        is_error=True,
                    ),
                )
            )
        except Exception:
            # 记账本身持续失败时无法再补；原始异常由调用方继续向上抛。
            continue


def _discard_children_on_error(agent: _TurnAgent) -> None:
    """父以错误收尾时回收仍在树上的子节点（M7-3：父结束则子必须结束）。

    走 ``AgentHandle.reap_children``（回收逻辑在 ``agent/tree.py``）；最小测试桩
    没有这个方法时直接跳过——不影响纯单节点用例。
    """
    reap = getattr(agent, "reap_children", None)
    if not callable(reap):
        return
    try:
        reap(reason="error")
    except Exception:  # noqa: BLE001 - 收尾失败不能覆盖原始异常
        pass


def close_host_turns(agent: _TurnAgent) -> None:
    """收尾这一轮由父链托管的 turn 边界（父 → 根；幂等）；没有托管边界时什么都不做。

    ``agent/tree.py::open_turn`` 在非根智能体没有祖先 turn 开着时，按 根 → 父 的顺序开
    ``host-…`` 边界并记在句柄上；这里按相反顺序收尾——否则日志会留下"交叉收尾"，
    严格恢复会拒绝。
    """
    hosted: list[tuple[str, str | None, str]] = list(getattr(agent, "host_turns", ()))
    pending = getattr(agent, "host_turns", None)
    if isinstance(pending, list):
        pending.clear()
    for ancestor, parent_id, host_id in reversed(hosted):
        agent.record(
            TurnFinishedEvent(
                agent_id=ancestor,
                parent_id=parent_id,
                turn_id=host_id,
                finish_reason="host",
                usage=Usage(),
            )
        )


def abort_unfinished_turn(agent: _TurnAgent, turn_id: str, usage: Usage) -> bool:
    """给未收尾的 turn 补 ``TurnFinishedEvent``、复位状态，并收尾父链托管的 host 边界。

    每轮必经（循环的 ``finally``）：本轮已收尾时只收尾托管边界——恢复出的子智能体续写时
    由父链开的 ``host-…`` 边界必须在子 turn 之后按相反顺序关上。
    """
    try:
        return _abort_unfinished_turn(agent, turn_id, usage)
    finally:
        try:
            close_host_turns(agent)
        except Exception:  # noqa: BLE001 - 托管边界收尾失败不能覆盖原始异常
            pass


def _abort_unfinished_turn(agent: _TurnAgent, turn_id: str, usage: Usage) -> bool:
    """给未收尾的 turn 补一条 ``TurnFinishedEvent(finish_reason="error")`` 并复位状态。

    只在日志里**确实没有**该 turn 的收尾事件时动作（幂等）：正常返回、取消、模型错误
    路径都已经写过自己的 ``TurnFinishedEvent``，这里不会再补第二条。
    若当前 turn 已记下助手工具调用却因异常没来得及配对，先尽量补齐错误结果，
    保持“零悬空 ``tool_call_id}``不变量。
    不吞调用方异常——它只是 ``finally`` 里的兜底，清理失败不覆盖原始异常。

    Returns:
        是否**确实补写**了 ``TurnFinishedEvent``：该 turn 已收尾、日志读不了，
        或收尾事件本身写失败时为 ``False``（运行态复位仍会尽量完成）。
    """
    try:
        events = tuple(agent.log.events_for(agent.id))
    except Exception:
        # 日志读也坏了：至少完成运行态复位，不覆盖调用方的原始异常。
        agent.active_tool_calls = ()
        agent.status = "error"
        return False

    finished = [
        event
        for event in events
        if isinstance(event, TurnFinishedEvent) and event.turn_id == turn_id
    ]
    if finished:
        # 本轮已收尾；但若是错误收尾（ModelError 路径），父结束 → 子必须结束。
        if finished[-1].finish_reason == "error":
            _discard_children_on_error(agent)
        children = getattr(agent, "children", None) or ()
        if getattr(agent, "parent", None) is None and any(
            getattr(child, "recovered_incomplete", False) for child in children
        ):
            # 根的一轮正常结束了，而"宽松恢复"接回来的未完成子节点仍挂在树上——
            # 这一轮里没有人跑它（真跑了的话委派早就把它回收了）。按"父结束则子
            # 必须结束"收尾，否则它永远出现在 /snapshot 里、也永远没有 agent_finished。
            reap = getattr(agent, "reap_children", None)
            if callable(reap):
                try:
                    reap(reason="completed")
                except Exception:  # noqa: BLE001 - 回收失败不能覆盖调用方的原始异常
                    pass
        reason = getattr(agent, "pending_finish_reason", None)
        if reason is not None:
            # 被父回收时 turn 还开着的子智能体：现在它的收尾事件都落账了，补记"已结束"
            # （``agent/tree.py::finish_child`` 挂起的那一条）。
            setattr(agent, "pending_finish_reason", None)
            try:
                agent.record(
                    AgentFinishedEvent(
                        agent_id=agent.id, parent_id=agent.parent_id, reason=reason
                    )
                )
            except Exception:  # noqa: BLE001 - 补记失败不能覆盖调用方的原始异常
                pass
        return False

    turn_start: int | None = None
    for index, event in enumerate(events):
        if isinstance(event, TurnStartedEvent) and event.turn_id == turn_id:
            turn_start = index
    agent.active_tool_calls = ()
    agent.status = "error"
    if turn_start is None:
        return False

    _pair_aborted_tool_calls(agent, events[turn_start:])
    _discard_children_on_error(agent)
    try:
        agent.record(
            TurnFinishedEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                turn_id=turn_id,
                finish_reason="error",
                usage=usage,
            )
        )
    except Exception:
        # 记账本身也坏了：状态复位已在上面完成，原始异常由调用方继续向上抛；
        # 如实报告"没有补上"，不让调用方误以为日志已经自洽。
        return False
    return True
