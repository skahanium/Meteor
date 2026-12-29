"""工具接口定义、执行上下文、返回结果与注册表。

**工具只声明事实，不做判断**（解耦地图 #4）：``Tool.access`` 说"我碰哪个参数、
是读还是写"，权限判定由管道与 ``permission/`` 负责。这样内置原语、自造工具（L2）
与将来的 MCP 工具走完全相同的这条路。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.cancel import CancelToken
from meteor.hooks.base import HookRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import AccessAction, Boundary, SandboxPolicy, ToolSpec

__all__ = [
    "ToolContext",
    "ToolResult",
    "ToolExecute",
    "ToolAccess",
    "Tool",
    "ToolRegistry",
]


@dataclass(frozen=True)
class ToolAccess:
    """工具对"我碰什么"的**声明**（ADR-0018 决定三）。

    工具只说事实，不做判断——判定在管道里。

    * ``action``：这次操作是读、写、执行还是联网；
    * ``path_args``：``parameters.properties`` 里**哪些参数是路径**。
      构造 ``Tool`` 时会校验这些名字必须存在——参数名一改就静默失去路径信息，
      那是漏洞不是瑕疵；
    * ``opaque=True``：无法静态解析操作意图（如 ``bash`` 的自由文本命令）。
      管道会按"无法解析"处理，**绝不默认放行**——唯一的例外是 ``action="exec"``
      （明知是执行命令、且会被沙箱包住，如 ``bash``）：没申请越界资源时在边界内放行。
      其余 opaque（动作未知的 MCP 工具、未声明 access 的工具）默认 **ask**（M6-12）。
    """

    action: AccessAction
    path_args: tuple[str, ...] = ()
    opaque: bool = False


@dataclass(frozen=True)
class ToolContext:
    """管道传给工具执行函数的运行期上下文。

    多数字段带默认值：管道单测直接调 ``execute_tool_call``、不经过循环，
    没有句柄也没有边界——**``engine is None`` 表示判定未接线**（M3-3 的过渡态），
    此时管道跳过判定；接线后由 ``loop.py`` 传入。
    """

    agent_id: str
    workspace: Path
    cancel: CancelToken
    #: 本智能体的能力边界（三档模式在这里第一次生效）。
    boundary: Boundary | None = None
    #: 判定器；``None`` 表示判定未接线（见类文档）。
    engine: Any | None = None
    #: 审批回答者（M3-4）；``None`` 表示没有回答者——``ask`` 一律拒绝。
    approver: Any | None = None
    #: 同一批并行工具共用的一把锁：多个 ``ask`` 必须串行化，
    #: 否则终端提示会叠在一起、用户不知道自己批的是哪一次。
    approval_lock: Any | None = None
    #: 本次调用获批的具体值（只对这一次有效，不落盘、不写回规则集）。
    grants: tuple[str, ...] = ()
    #: **判定实际检查的规范化路径**（按声明顺序对应 ``access.path_args``）。
    #: 工具应当直接使用它，而不是自己再 ``resolve()`` 一次——
    #: 判定与执行各算各的，是 TOCTOU 漏洞最常见的来源。
    resolved_paths: tuple[str, ...] = ()
    #: 记账出口（``AgentHandle.record``）；``None`` 时管道静默跳过记账。
    #: 声明成 ``Callable[[Any], Any]``：``record`` 是泛型方法，直接写死
    #: ``BaseEvent`` 会与 ``AgentHandle.record`` 的签名不兼容。
    record: Callable[[Any], Any] | None = None
    #: **只读**解析器：``tool_call_id`` → 那条工具结果的日志序号（找不到返回 ``None``）。
    #: 上下文控制原语用它把模型点名的调用翻译成日志序号——**模型只知道自己的
    #: ``tool_call_id``，不知道日志 ``seq``**（M4-3 实验实测：按 ``seq`` 寻址时
    #: 模型自管两格永远空转，因为模型根本无从得知序号）。
    #: 由循环注入，工具层因此不必导入 ``context/``（架构守卫守着这条）。
    resolve_result_seq: Callable[[str], int | None] | None = None
    #: 写前快照存储（M5-9）；``None`` = 不拍快照，写原语行为与 M4 一致。
    snapshot_store: SnapshotStore | None = None
    #: 本次工具调用的 ``tool_call_id``（由管道注入）；快照引用与 ``SnapshotEvent`` 需要。
    tool_call_id: str = ""
    #: 沙箱提供者（M6-3）；``None`` = 沙箱未接线，``bash`` 按 M5 行为原样执行。
    #: 声明成 ``Any``：``tools/`` 不需要认识 ``sandbox/`` 的具体类型，只需要一个
    #: ``wrap(argv, *, policy)``（与 ``engine`` / ``approver`` 同款，不反向依赖）。
    sandbox: Any | None = None
    #: 本次调用的沙箱策略（M6-3），由**管道在判定之后**生成——规则来自判定结论 +
    #: ``Boundary``，工具不参与（工具自报"我要碰哪些路径"等于让模型自报边界）。
    #: ``None`` = 不包装 argv。
    sandbox_policy: SandboxPolicy | None = None
    #: 钩子注册表（M6-6）；``None`` = 钩子未接线，管道跳过 ``permission`` 点。
    hooks: HookRegistry | None = None
    #: 所属智能体在树里的父节点（多智能体用）；``HookEvent`` 的血缘需要它。
    parent_id: str | None = None
    #: 调用本工具的智能体句柄（M7-5）：``delegate`` 需要它派生继承后的子智能体。
    #: 声明为 ``Any`` 与 ``engine`` / ``approver`` 同款——工具层不反向依赖 ``agent/``。
    agent: Any | None = None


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

    ``access`` 是可选的声明（ADR-0018 决定三）：**缺省等价于 ``opaque``**，
    管道会按"无法静态解析"处理（ask），绝不默认放行——"不知道要碰什么"
    不等于"可以碰"。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    execute: ToolExecute
    access: ToolAccess | None = None
    #: 运行期注册的自造工具（L2，M7-13）。**不按 ``allowed_tools`` 的名字过滤**——
    #: 名单在注册之前就冻结了（子智能体的名单是派生那一刻父工具名的元组），而自造
    #: 工具是之后才存在的；作用域由树决定（拥有者 + 后代）。收窄时只看一件事：
    #: 该智能体的名单里有没有 ``bash``（自造工具按 bash 路径执行）。
    runtime_registered: bool = False
    #: 成功后要不要记 ``SideEffectEvent``（默认要）。**如实声明**：注册类元工具
    #: 不碰工作区、不起进程，声明 ``False``——否则管道会按 ``exec`` 记一条
    #: "启动了进程"的假事实（M7-13 审查发现）。
    side_effects: bool = True
    #: 从参数得到"这次实际会执行的命令文本"（审批提示 / 钩子 / 副作用记账用）；
    #: ``None`` = 按参数里的 ``command`` 字段猜（``bash`` 的形状）。自造工具用它
    #: 给出**渲染后**的命令——否则人批准时看不到它真正要跑什么。
    command_of: Callable[[dict[str, Any]], str | None] | None = None

    def __post_init__(self) -> None:
        """构造期校验 ``path_args`` 必须真的存在于参数 Schema 里。

        参数名漂移会让判定**静默**失去路径信息（所有路径都变成"无法解析"），
        所以这里让它在构造时大声报错，而不是等到越界时才暴露。
        """
        if self.access is None or not self.access.path_args:
            return
        properties = self.parameters.get("properties")
        if not isinstance(properties, dict):
            raise ValueError(
                f"工具 {self.name!r} 声明了路径参数 {list(self.access.path_args)}，"
                + "但 parameters 里没有 'properties'——判定将拿不到任何路径信息。"
            )
        missing = [name for name in self.access.path_args if name not in properties]
        if missing:
            raise ValueError(
                f"工具 {self.name!r} 声明的路径参数 {missing} 不在 parameters.properties 里"
                + f"（现有：{sorted(properties)}）——参数名改了判定就会静默失效。"
            )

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

    def copy(self) -> ToolRegistry:
        """复制一份注册表（工具对象共享，顺序不变）。

        多智能体下每个智能体要有**自己的**注册表：自造工具（L2）的作用域沿树
        （A 造的工具只有 A 与它的后代能用），共用同一个注册表对象就会漏给兄弟节点。
        """
        return ToolRegistry(tuple(self._tools.values()))

    def remove(self, name: str) -> Tool | None:
        """移除一个工具并返回它（不存在返回 ``None``）。

        **顺序稳定**：``dict`` 保持插入顺序，移除一项不会改动其余项的相对顺序。
        L2 的摘除靠的就是这条（ADR-0026）——它移除的是自造工具自己那一项，
        前面的说明书顺序不动；**不保证被移除的一定在尾部**（自造工具之后可能又
        注册了别的工具）。
        """
        return self._tools.pop(name, None)

    def names(self) -> tuple[str, ...]:
        return tuple(self._tools.keys())

    def narrow(self, allowed: Iterable[str] | None) -> ToolRegistry:
        """按允许名单收窄工具表（返回新注册表，保留原注册顺序）。

        **运行期注册的自造工具（L2）不按名字过滤，但按"能不能用 bash"过滤**：名单是
        注册之前冻结的，自造工具是之后才存在的，所以不能要求名字在名单里（M7-13：
        否则 ``delegate`` 派生的子智能体永远用不上自造工具）；但自造工具按 bash 路径
        执行，一个被父明确收窄掉 ``bash`` 的子智能体不能借它拿回 shell——
        名单里有 ``bash``（或没有名单）时自造工具可见，否则不可见。
        """
        if allowed is None:
            return ToolRegistry(tuple(self._tools.values()))
        allowed_set = set(allowed)
        bash_visible = "bash" in allowed_set
        return ToolRegistry(
            tuple(
                tool
                for name, tool in self._tools.items()
                if name in allowed_set or (bash_visible and tool.runtime_registered)
            )
        )

    def specs(self, allowed: Iterable[str] | None = None) -> tuple[ToolSpec, ...]:
        """按注册顺序导出工具说明书；传入 ``allowed`` 时收窄为子集。"""
        scoped = self if allowed is None else self.narrow(allowed)
        return tuple(tool.to_spec() for tool in scoped._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools
