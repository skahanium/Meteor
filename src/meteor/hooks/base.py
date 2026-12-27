"""钩子契约与注册表（M6-6 / ADR-0021）。

把 ``loop.svg`` 预留的三个点变成真实契约，同时守住两条红线：

* **钩子不是判定**：判定仍由 ``permission/engine.py`` 给出；钩子只是"额外的否决权"，
  **只有拒绝这一种能力**（allow → deny），不能放宽、也不能把 allow 改成 ask
  （要 ask 请写权限规则）；
* **一律进程内**：不做 shell / 子进程钩子。``boundary.md`` 记着实测——4 个用子进程跑判定钩子的
  生产 harness 在钩子崩溃后 **60/60 全部放行**；进程内的全部拒绝（0/30）。
  差别不在机制，在**是否把失败当失败**。

**失效即拒绝**：闸门型钩子抛异常 / 超时 / 返回格式错误 → 拒绝该次操作、会话继续；
观察型失效只记日志，不影响执行。

**钩子在工作线程里跑**（M6-7）：``asyncio.wait_for`` 拦不住纯 CPU 死循环——协程霸占事件
循环时没有任何计时器能触发。所以每个钩子都在**自己的守护线程**里跑（协程钩子在线程里
另起一个事件循环跑完），主循环只 ``wait_for`` 那个 future。**钩子因此拿不到主循环的对象**
（跨事件循环的 ``asyncio`` 原语会报 ``RuntimeError``，按失效处理）——钩子本来就只看事实、
给结论，不该需要主循环。代价如实记下：
**超时之后钩子线程仍在跑**——线程杀不掉，只能保证它不阻塞会话；钩子若真的死循环，
进程退出时那个守护线程会被直接丢掉（用守护线程而不是 ``asyncio.to_thread`` 正是为此：
默认执行器在 ``asyncio.run`` 收尾时会 join，卡死的钩子会把进程挂住）。

**依赖方向**：本模块只依赖 ``types`` / ``cancel``（与 ``permission/`` 同款位置），
被 ``agent/`` 与 ``tools/`` 依赖——``tools/`` 不能依赖 ``agent/``，所以钩子契约必须放在这一层。
架构守卫会抓。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from meteor.cancel import CancelError, CancelToken
from meteor.types import HookEvent, HookKind, HookPayload, HookPoint

__all__ = [
    "DEFAULT_HOOK_TIMEOUT",
    "Hook",
    "HookOutcome",
    "HookPayload",
    "HookRegistry",
    "HookResult",
    "fire_and_record",
]

#: 钩子超时（秒）。**拍的，待实测调整**——与判定超时（5 秒）同值，但**分别命名、分别配置**，
#: 免得"哪个超时触发了"说不清。
DEFAULT_HOOK_TIMEOUT = 5.0

#: 只有观察型钩子可以注册的点：这些点上没有"可拒绝的操作"。
#: 闸门型注册到这里会直接报错——否则它看起来在保护什么，实际上什么都没拦。
_OBSERVER_ONLY_POINTS: frozenset[str] = frozenset({"after_turn"})

#: 三个已知的钩子点（与 ``types.HookPoint`` 一致）。注册时校验——**写错点名的钩子永远不会
#: 触发**，而"永远不触发"在闸门型上等于"看起来在保护、其实什么都没拦"。
_KNOWN_POINTS: frozenset[str] = frozenset({"before_request", "permission", "after_turn"})

#: 两种钩子类型。失效语义按 ``kind`` 决定（闸门型拒绝、观察型只记日志），
#: 写错会被静默当成观察型——所以同样在注册时就报错。
_KNOWN_KINDS: frozenset[str] = frozenset({"observer", "gate"})


@dataclass(frozen=True)
class HookOutcome:
    """钩子的结论——**只有"拒绝"这一种能力**。``deny_reason`` 为空即放行。

    刻意没有 ``verdict`` / ``allow`` 字段：多一个字段就多一条"钩子放行"的路。
    """

    deny_reason: str | None = None


@dataclass(frozen=True)
class HookResult:
    """一个钩子在一个点上的结论（注册表产出，调用方转成 ``HookEvent`` 记账）。"""

    hook: str
    kind: HookKind
    #: ``pass`` / ``deny`` / ``error``。
    outcome: str
    reason: str = ""
    error: str = ""
    duration_ms: int = 0

    def to_event(
        self,
        *,
        agent_id: str,
        parent_id: str | None,
        point: HookPoint,
        tool_call_id: str = "",
    ) -> HookEvent:
        return HookEvent(
            agent_id=agent_id,
            parent_id=parent_id,
            point=point,
            hook=self.hook,
            kind=self.kind,
            outcome=self.outcome,
            reason=self.reason,
            error=self.error,
            duration_ms=self.duration_ms,
            tool_call_id=tool_call_id,
        )


@runtime_checkable
class Hook(Protocol):
    """一个钩子：在某个点上被调用，看完 ``HookPayload`` 后只能选择拒绝或放行。

    可选属性 ``timeout``（秒）：钩子自己声明超时，覆盖注册表的默认值
    （配置装载的 ``ConfigHook`` 就带一个）。不声明就用注册表的 ``timeout``。
    """

    @property
    def name(self) -> str:
        """钩子名字（进 ``HookEvent``，同一 ``point`` 下必须唯一）。"""
        ...

    @property
    def point(self) -> HookPoint:
        """在哪个点触发。"""
        ...

    @property
    def kind(self) -> HookKind:
        """观察型（``observer``）还是闸门型（``gate``）。"""
        ...

    async def run(self, payload: HookPayload, cancel: CancelToken) -> HookOutcome:
        """看事实、给结论。**不应有副作用**——钩子的副作用不在撤销范围内。"""
        ...


class HookRegistry:
    """按注册顺序持有钩子；``fire()`` 触发某个点上的全部钩子。

    同一个点上的多个钩子**全部都会跑**（注册顺序），不会因为前一个拒绝就跳过后面的——
    多记一条结论比少记一条有用，而且结果与注册顺序无关（任一闸门型拒绝即拒绝）。
    """

    def __init__(self, hooks: Iterable[Hook] = (), *, timeout: float = DEFAULT_HOOK_TIMEOUT) -> None:
        self._hooks: list[Hook] = []
        self.timeout = timeout
        for hook in hooks:
            self.register(hook)

    def register(self, hook: Hook) -> None:
        """登记一个钩子；构造期就把"看起来在保护、其实没用"的配置大声报出来。"""
        if not hook.name or not hook.name.strip():
            raise ValueError("钩子名不能为空")
        if hook.point not in _KNOWN_POINTS:
            raise ValueError(
                f"钩子 {hook.name!r} 的 point={hook.point!r} 未知"
                + f"（可用：{'、'.join(sorted(_KNOWN_POINTS))}）"
                + "——写错点名的钩子永远不会触发，闸门型尤其危险：它看起来在保护。"
            )
        if hook.kind not in _KNOWN_KINDS:
            raise ValueError(
                f"钩子 {hook.name!r} 的 kind={hook.kind!r} 非法（可用：observer、gate）"
                + "——失效语义按 kind 决定，写错会被静默当成观察型。"
            )
        if hook.point in _OBSERVER_ONLY_POINTS and hook.kind == "gate":
            raise ValueError(
                f"钩子 {hook.name!r} 是闸门型，但 {hook.point!r} 上没有可拒绝的操作——"
                + "闸门型只能注册在 before_request / permission 上"
            )
        if any(h.name == hook.name and h.point == hook.point for h in self._hooks):
            raise ValueError(f"钩子 {hook.name!r} 在 {hook.point!r} 上已注册，不允许重复")
        self._hooks.append(hook)

    def names(self, point: HookPoint | None = None) -> tuple[str, ...]:
        """按注册顺序列出钩子名；传 ``point`` 时只列那个点上的。"""
        return tuple(h.name for h in self.hooks(point))

    def hooks(self, point: HookPoint | None = None) -> tuple[Hook, ...]:
        """按注册顺序给出钩子对象（``--list-hooks`` 与横幅要读 ``point`` / ``kind``）。"""
        return tuple(h for h in self._hooks if point is None or h.point == point)

    def __len__(self) -> int:
        return len(self._hooks)

    def _timeout_for(self, hook: Hook) -> float:
        """钩子自带的 ``timeout`` 优先；否则用注册表的（``0`` / ``None`` 视为没声明）。"""
        own = getattr(hook, "timeout", None)
        if isinstance(own, (int, float)) and not isinstance(own, bool) and own > 0:
            return float(own)
        return self.timeout

    async def fire(
        self, point: HookPoint, payload: HookPayload, cancel: CancelToken
    ) -> tuple[HookResult, ...]:
        """触发某个点上的全部钩子，返回每一条结论。

        **协作取消向上透传**（``CancelError`` / ``CancelledError``）：Ctrl-C 不能被钩子吞掉。
        其余任何异常都在这里被转成结论，绝不向上抛——钩子自己坏了不能掀翻这一轮。
        """
        results: list[HookResult] = []
        for hook in self._hooks:
            if hook.point != point:
                continue
            results.append(await self._run_one(hook, payload, cancel))
        return tuple(results)

    async def _run_one(
        self, hook: Hook, payload: HookPayload, cancel: CancelToken
    ) -> HookResult:
        started = time.perf_counter()
        timeout = self._timeout_for(hook)
        try:
            outcome = await _await_in_thread(hook, payload, cancel, timeout)
            if not isinstance(outcome, HookOutcome):
                # 返回垃圾按"没有结论"处理，而不是"按默认值放行"（与判定的失效语义同款）。
                raise TypeError(
                    f"钩子 {hook.name!r} 返回了 {type(outcome).__name__}，应为 HookOutcome"
                )
        except (CancelError, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 —— 钩子失效不能掀翻这一轮
            error = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, asyncio.TimeoutError):
                error = f"超时（{timeout:g} 秒）"
            if hook.kind == "gate":
                # 闸门型失效即拒绝：60/60 放行的实测正是"钩子崩了就当没这回事"这条路。
                return HookResult(
                    hook.name, "gate", "deny",
                    reason=f"钩子失效，按拒绝处理：{error}", error=error,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            return HookResult(
                hook.name, "observer", "error", error=error,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        duration_ms = int((time.perf_counter() - started) * 1000)
        if outcome.deny_reason:
            if hook.kind == "gate":
                return HookResult(hook.name, "gate", "deny", reason=outcome.deny_reason,
                                  duration_ms=duration_ms)
            # 观察型没有拒绝能力：如实记成 pass，并写明"它试图拒绝、被忽略了"。
            return HookResult(
                hook.name, "observer", "pass",
                reason=f"观察型钩子无拒绝能力，忽略其 deny_reason：{outcome.deny_reason}",
                duration_ms=duration_ms,
            )
        return HookResult(hook.name, hook.kind, "pass", duration_ms=duration_ms)


def _invoke(hook: Hook, payload: HookPayload, cancel: CancelToken) -> Any:
    """在工作线程里把一个钩子跑完：同步钩子直接调，协程钩子在线程里另起事件循环。"""
    outcome = hook.run(payload, cancel)
    if inspect.isawaitable(outcome):

        async def _drive() -> Any:
            return await outcome

        return asyncio.run(_drive())
    return outcome


async def _await_in_thread(
    hook: Hook, payload: HookPayload, cancel: CancelToken, timeout: float
) -> Any:
    """在守护线程里跑钩子，主循环只等它的 future（超时由 ``wait_for`` 负责）。

    为什么不用 ``asyncio.to_thread``：它走默认执行器，而 ``asyncio.run`` 收尾会
    ``join`` 执行器——一个死循环钩子会把进程挂住。守护线程不会。
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def settle(apply: Callable[[Any], None], value: Any) -> None:
        # 超时 / 外层取消之后 future 已经结束：钩子线程的结论直接丢掉，不再触碰它。
        if future.done():
            return
        apply(value)

    def runner() -> None:
        try:
            outcome = _invoke(hook, payload, cancel)
        except BaseException as exc:  # noqa: BLE001 —— 原样送回主循环，由 ``_run_one`` 定性
            try:
                loop.call_soon_threadsafe(settle, future.set_exception, exc)
            except RuntimeError:  # 事件循环已关闭（进程在收尾）：钩子线程的结论无处可送
                return
        else:
            try:
                loop.call_soon_threadsafe(settle, future.set_result, outcome)
            except RuntimeError:
                return

    threading.Thread(target=runner, name=f"meteor-hook-{hook.name}", daemon=True).start()
    return await asyncio.wait_for(future, timeout)


async def fire_and_record(
    registry: HookRegistry | None,
    record: Callable[[Any], Any] | None,
    *,
    agent_id: str,
    parent_id: str | None,
    point: HookPoint,
    payload: HookPayload,
    cancel: CancelToken,
    tool_call_id: str = "",
) -> str | None:
    """触发一个点、把每条结论记成 ``HookEvent``，返回闸门型的拒绝原因（没有则 ``None``）。

    ``registry is None``（钩子未接线）时直接返回 ``None``——调用方不必判空。
    ``record is None`` 时静默跳过记账（与管道 ``ctx.record`` 同款）。
    """
    if registry is None:
        return None
    results = await registry.fire(point, payload, cancel)
    for result in results:
        if record is not None:
            record(result.to_event(
                agent_id=agent_id, parent_id=parent_id, point=point, tool_call_id=tool_call_id,
            ))
    for result in results:
        if result.kind == "gate" and result.outcome == "deny":
            return result.reason
    return None
