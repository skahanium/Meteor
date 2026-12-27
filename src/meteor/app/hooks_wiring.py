"""钩子装载与接线（M6-7）。

**装载期与运行期的失败语义不一样**，这是本模块存在的理由：

* **装载期失败 = 报错退出**：入口不可导入、``point`` 未知、``kind`` 非法、名字重复、
  配置文件落在工作区内、入口模块落在工作区内——一律大声报出来并**指出是哪个钩子**。
  不跳过、不默认放行：一个装不上的闸门型钩子如果被"容错"掉，用户会以为它在拦；
* **运行期失败 = 失效即拒绝**（``hooks/base.py``）：闸门型拒绝该次操作、观察型只记日志，
  会话继续。装载期与运行期都是"失效即拒绝"，只是一个拒绝启动、一个拒绝操作。

两条安全校验都在**装载时**做，且都发生在**导入入口之前**：

1. **配置文件必须在工作区之外**（与 ``permission/rules.py`` 的规则文件同款约束）：
   能改钩子配置就等于能改所有钩子——落在工作区内，模型就能自己装一个钩子；
2. **入口模块必须在工作区之外**：钩子是**在 harness 进程里跑的任意 Python 代码**。
   入口模块落在工作区内，等于给模型一条"写文件 → 进程内代码执行"的提权通道。
   校验用 ``importlib.util.find_spec``（**只定位、不执行**），所以拒绝发生在导入之前——
   先导入再检查等于已经执行了它的模块级代码。

``--config`` 可以指向任意路径，所以第一条校验看的是**实际读的那个文件**，
并且先 ``resolve()`` 再比较（防符号链接逃逸）。
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from meteor.agent.handle import AgentHandle
from meteor.cancel import CancelToken
from meteor.config import Config, HookConfig
from meteor.hooks.base import HookRegistry
from meteor.permission.paths import is_within, normalize
from meteor.types import HookKind, HookPayload, HookPoint

__all__ = ["ConfigHook", "HookLoadError", "describe_hooks", "load_hooks", "wire_hooks"]


class HookLoadError(Exception):
    """钩子装载失败（启动期）。消息必须点名是哪个钩子、为什么装不上。"""


@dataclass(frozen=True)
class ConfigHook:
    """配置声明的一个钩子：``name`` / ``point`` / ``kind`` 由配置说了算，入口只负责跑。

    入口可以是：

    * 函数 ``fn(payload, cancel) -> HookOutcome``（同步或 ``async``）；
    * 带 ``run(payload, cancel)`` 的实例；
    * 类——用**无参**构造后按上一种处理。
    """

    name: str
    point: HookPoint
    kind: HookKind
    entry: str
    fn: Callable[[HookPayload, CancelToken], Any] = field(repr=False)
    #: 本钩子的超时秒数；``None`` = 用注册表默认（``HookRegistry`` 读这个属性）。
    timeout: float | None = None

    async def run(self, payload: HookPayload, cancel: CancelToken) -> Any:
        """跑入口；同步入口的返回值直接透传（注册表负责判定它是不是 ``HookOutcome``）。"""
        outcome = self.fn(payload, cancel)
        if inspect.isawaitable(outcome):
            return await outcome
        return outcome


def load_hooks(config: Config, *, workspace: Path | None = None) -> HookRegistry:
    """按配置装载钩子注册表；任何一条装不上都抛 ``HookLoadError``（**不跳过**）。

    Args:
        config: 已解析的配置（``config.hooks`` 为空时返回空注册表）。
        workspace: 能力边界的工作区；缺省用 ``config.workspace``。
            **恢复 / 分叉时必须传句柄实际生效的工作区**——会话记录的工作区可能与
            本次启动的配置不同，安全校验看的是模型真正被限制的那个目录。
    """
    if not config.hooks:
        return HookRegistry()

    ws = workspace if workspace is not None else config.workspace
    _ensure_config_outside_workspace(config.source_path, ws)

    registry = HookRegistry()
    for spec in config.hooks:
        fn = _load_entry(spec, workspace=ws)
        hook = ConfigHook(
            name=spec.name, point=spec.point, kind=spec.kind, entry=spec.entry,
            fn=fn, timeout=spec.timeout,
        )
        try:
            registry.register(hook)
        except ValueError as exc:
            raise HookLoadError(f"钩子 {spec.name!r} 注册失败：{exc}") from exc
    return registry


def wire_hooks(agent: AgentHandle, config: Config) -> HookRegistry:
    """把按配置装载的注册表装到句柄上（与 ``wire_sandbox`` / ``wire_permissions`` 同款）。"""
    registry = load_hooks(config, workspace=agent.spec.boundary.workspace)
    agent.hooks = registry
    return registry


def describe_hooks(registry: HookRegistry) -> str:
    """把当前生效的钩子渲染成纯文本（``--list-hooks`` 用；横幅用 ``banner.hook_banner_lines``）。

    用户不该被一个看不见的钩子影响行为——装了谁、挂在哪个点、是观察型还是闸门型，
    都要能一眼看到。
    """
    hooks = registry.hooks()
    if not hooks:
        return "钩子：无（未装载任何钩子）\n"
    lines = [f"钩子：已装载 {len(hooks)} 个"]
    for hook in hooks:
        kind = "闸门型（只能加严）" if hook.kind == "gate" else "观察型（只记日志）"
        own = getattr(hook, "timeout", None)
        timeout = own if isinstance(own, (int, float)) and own > 0 else registry.timeout
        entry = getattr(hook, "entry", "")
        suffix = f"，入口 {entry}" if entry else ""
        lines.append(f"  · {hook.name}（{hook.point}，{kind}，超时 {timeout:g} 秒{suffix}）")
    return "\n".join(lines) + "\n"


def _ensure_config_outside_workspace(path: Path | None, workspace: Path) -> None:
    """硬约束：声明了钩子的配置文件不得落在工作区之内（做法同规则文件 / 会话目录）。"""
    if path is None:
        return
    resolved = normalize(path)
    if is_within(resolved, workspace):
        raise HookLoadError(
            f"钩子配置文件 {resolved} 位于工作区 {normalize(workspace)} 之内——"
            + "能改钩子配置就等于能改所有钩子（钩子是在 harness 进程里跑的任意 Python 代码），"
            + "必须放在模型够不到的工作区之外。请把 config.toml 移到 ~/.config/meteor/ 下。"
        )


def _load_entry(spec: HookConfig, *, workspace: Path) -> Callable[[HookPayload, CancelToken], Any]:
    """导入入口并返回可调用对象；失败一律抛 ``HookLoadError`` 并点名这个钩子。"""
    module_name, _, attr = spec.entry.partition(":")
    _refuse_module_inside_workspace(module_name, workspace=workspace, hook=spec.name)

    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 —— 入口模块的导入错误必须变成"点名报错"
        raise HookLoadError(
            f"钩子 {spec.name!r} 的入口 {spec.entry!r} 不可导入：{type(exc).__name__}: {exc}"
        ) from exc

    if not hasattr(module, attr):
        raise HookLoadError(
            f"钩子 {spec.name!r} 的入口 {spec.entry!r} 不可导入：模块 {module_name!r} 里没有 {attr!r}"
        )
    target: Any = getattr(module, attr)

    if inspect.isclass(target):
        try:
            target = target()
        except TypeError as exc:
            raise HookLoadError(
                f"钩子 {spec.name!r} 的入口 {spec.entry!r} 是类，但无参构造失败：{exc}。"
                + "请改成“包.模块:工厂函数”，或让类的 __init__ 不需要参数。"
            ) from exc

    run = getattr(target, "run", None)
    fn = run if callable(run) else target
    if not callable(fn):
        raise HookLoadError(
            f"钩子 {spec.name!r} 的入口 {spec.entry!r} 既不是可调用对象，也没有 run() 方法"
        )
    return fn


def _refuse_module_inside_workspace(module_name: str, *, workspace: Path, hook: str) -> None:
    """入口模块落在工作区内就拒绝——**在导入之前**（``find_spec`` 只定位、不执行）。"""
    top = module_name.split(".")[0]
    for name in (top, module_name):
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError) as exc:
            raise HookLoadError(
                f"钩子 {hook!r} 的入口模块 {name!r} 不可导入：{type(exc).__name__}: {exc}"
            ) from exc
        if spec is None:
            raise HookLoadError(f"钩子 {hook!r} 的入口模块 {name!r} 不可导入：找不到该模块")
        candidates: list[str] = []
        if spec.origin:
            candidates.append(spec.origin)
        candidates.extend(str(item) for item in (spec.submodule_search_locations or ()))
        for candidate in candidates:
            if is_within(candidate, workspace):
                raise HookLoadError(
                    f"钩子 {hook!r} 的入口模块 {name!r}（{normalize(candidate)}）位于工作区 "
                    + f"{normalize(workspace)} 之内——钩子在 harness 进程里执行任意 Python 代码，"
                    + "入口模块必须放在模型够不到的工作区之外。"
                )
