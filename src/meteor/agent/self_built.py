"""自造工具 L2：会话内注册（M7-13 / ADR-0005 / ADR-0026）。

模型调元工具 ``register_tool``，把"名字 + 参数 Schema + 命令模板"注册成真工具，
后续请求里就能直接调。四条硬约束（ADR-0005 已定）：

* **材料限制**：实现是一段**命令模板**（shell 命令 + 工作区文件），**不是**在 harness
  进程里执行的代码——注册本身不执行任何东西；调用时把模板渲染成一条命令，走 ``bash``
  那条既有路径（收窄 env + 沙箱包装 + 取消杀进程树）；
* **同一条管道**：注册出来的就是一个普通 ``Tool``，校验 → 判定 → 沙箱 → 钩子 → 执行 →
  截断 → 记账零特殊分支（``access = exec + opaque``，与 ``bash`` 同款声明）；
* **成本上限**：每会话最多 :data:`MAX_SELF_BUILT_TOOLS` 个；连续
  :data:`IDLE_TURNS_BEFORE_EVICTION` 轮没被调用就在**拥有者自己的 turn 边界**摘掉
  （两个数都是拍的，待实测调整）；
* **作用域**：A 造的工具只有 A 与它的后代能用，兄弟节点看不到。

**作用域怎么落地**（M7-13 审查后定形）：注册表对象在树里是**共享**的——恢复 / 分叉
出来的树、以及恢复后的 wiring（技能、MCP 工具）都依赖"一张表大家看"。所以作用域不靠
"每个句柄一张表"，而靠两件事：

1. 注册前把树里**不属于拥有者子树、却与拥有者共用同一张表**的句柄拆成副本
   （:func:`_detach_foreign`）——兄弟节点从此看不到；
2. 自造工具标记 ``runtime_registered``，``ToolRegistry.narrow`` 不按 ``allowed_tools``
   名单过滤它——子智能体的名单是派生那一刻冻结的，而自造工具是之后才存在的
   （否则 ``delegate`` 派生的子智能体永远用不上自造工具）。

**不进日志恢复**：注册 / 摘除各记一条事件（审计用），但恢复 / 分叉出来的会话**不会**
把自造工具装回去——"日志里的一段命令模板在恢复时自动变成可执行工具"等于隐式授权，
L2 是**会话内**注册（ADR-0005），要用了就重新注册。

落点在 ``agent/``（``tools/`` 不能依赖 ``agent/``，守卫规则 1），由 ``app/`` 装配进
``default_tool_registry``，追加在内置原语之后（说明书顺序稳定）。
"""

from __future__ import annotations

import copy
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolRegistry, ToolResult
from meteor.tools.bash import make_bash_tool
from meteor.tools.validate import unsupported_keywords
from meteor.types import ToolRegisteredEvent, ToolRemovedEvent

if TYPE_CHECKING:  # pragma: no cover - 类型检查用
    from meteor.agent.handle import AgentHandle

__all__ = [
    "MAX_SELF_BUILT_TOOLS",
    "IDLE_TURNS_BEFORE_EVICTION",
    "MAX_DESCRIPTION_CHARS",
    "REGISTER_TOOL_SCHEMA",
    "REGISTER_TOOL_DESCRIPTION",
    "SelfBuiltError",
    "SelfBuiltEntry",
    "SelfBuiltStore",
    "begin_self_built_turn",
    "is_self_built",
    "make_register_tool",
    "register_self_built",
    "render_command",
    "store_of",
    "strip_self_built",
]

#: 每会话自造工具数量上限（ADR-0005 的示例值，拍板）。
MAX_SELF_BUILT_TOOLS = 20
#: 连续多少轮没被调用就摘掉（**拍的**，待实测调整）。
IDLE_TURNS_BEFORE_EVICTION = 6
#: 说明书长度上限：说明书每轮都要重付成本，不该用来塞长文。
MAX_DESCRIPTION_CHARS = 1000

#: 工具名的合法形状：小写字母开头，只含小写字母 / 数字 / 下划线，最长 64。
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: 命令模板里的占位符：``{{参数名}}``（双花括号——单花括号留给 awk / jq 之类）。
_PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")

REGISTER_TOOL_DESCRIPTION = (
    "把「名字 + 参数 Schema + 命令模板」注册成一个真工具，之后可以直接调用它。"
    "实现是一段 shell 命令模板：调用时 harness 先把每个参数值 shell 引用后赋给变量 "
    "M_参数名，再把模板里的 {{参数名}} 换成对该变量的引用（heredoc 里是 $M_参数名，"
    "其他位置是 \"${M_参数名}\"），最后按 bash 那条路径执行（同样的边界判定、沙箱与取消）。"
    "参数值永远只是数据，不会被当成命令再执行。**注册期会拒绝几种写法**：单引号里、"
    "反斜杠或 $ 后面的占位符（不会展开）；$(( )) / (( )) 算术展开里的占位符（会被再求值）；"
    "let / eval / expr / declare / typeset 命令（会把值再当代码求值）。"
    "**什么时候不该用**：只跑一两次的命令直接用 bash——每个注册的工具的说明书每轮都要重付成本"
    f"（本会话上限 {MAX_SELF_BUILT_TOOLS} 个；连续 {IDLE_TURNS_BEFORE_EVICTION} 轮没被调用"
    "会在轮次边界自动摘除）。注册本身不执行任何命令。"
)

REGISTER_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "工具名：小写字母开头，只含小写字母、数字与下划线",
        },
        "description": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_DESCRIPTION_CHARS,
            "description": "给模型看的说明书（每轮请求都会带上）——写清它做什么、什么时候用",
        },
        "parameters": {
            "type": "object",
            "description": (
                "参数的 JSON Schema（type 必须是 object）。校验器不认识的关键字会在"
                "注册期报错，不会静默放过。"
            ),
        },
        "command": {
            "type": "string",
            "minLength": 1,
            "description": (
                "命令模板。{{参数名}} 会被替换成 shell 引用后的参数值（占位符必须在"
                "引号外）；没传的参数替换为空串。模板本身是命令，不要写 Python 代码。"
            ),
        },
    },
    "required": ["name", "description", "parameters", "command"],
    "additionalProperties": False,
}


class SelfBuiltError(ValueError):
    """注册被拒绝——原因必须可读（不静默截断、不悄悄放宽）。"""


@dataclass
class SelfBuiltEntry:
    """一个已注册的自造工具（账本条目）。"""

    name: str
    #: 拥有者句柄：作用域沿它的子树（它自己 + 全部后代）。账本持有强引用——
    #: 拥有者不再活动时条目只是留着不结算（上限 20 封顶），不会误删别人的工具。
    owner: Any
    description: str
    parameters: dict[str, Any]
    command: str
    registered_turn: int
    #: 最后一次被调用时拥有者的轮次号；"已结束且没用过"的轮次数 =
    #: ``拥有者当前轮次 - 1 - last_used_turn``。
    last_used_turn: int
    tool: Tool | None = None


@dataclass
class SelfBuiltStore:
    """会话级账本：挂在根句柄上（``AgentHandle.self_built``）。

    轮次按**拥有者自己**计（``turns``）：别的智能体跑多少轮都不影响"它连续几轮没用"；
    结算只在 turn 边界做（轮次中间抽工具会让同一次请求前后不一致）。
    """

    entries: dict[str, SelfBuiltEntry] = field(default_factory=dict)
    #: 每个智能体**自己**的轮次计数（``agent_id`` → 已开始的轮次数）。"连续 N 轮没被
    #: 调用"按拥有者自己的轮次算——整棵树共用一个计数时，六个子智能体各跑一轮就能把
    #: 父智能体正在用的工具淘汰掉（M7 审查发现）。
    turns: dict[str, int] = field(default_factory=dict)

    def turn_of(self, agent: Any) -> int:
        return self.turns.get(str(getattr(agent, "id", "")), 0)

    def mark_used(self, entry: SelfBuiltEntry) -> None:
        """条目在拥有者的**当前轮次**被调用（后代在父的委派里调用也算父这一轮）。"""
        entry.last_used_turn = max(entry.last_used_turn, self.turn_of(entry.owner))


def store_of(agent: AgentHandle) -> SelfBuiltStore:
    """取本会话的账本（沿 ``parent`` 走到根；没有就惰性创建）。"""
    root: Any = agent
    while getattr(root, "parent", None) is not None:
        root = root.parent
    store = getattr(root, "self_built", None)
    if not isinstance(store, SelfBuiltStore):
        store = SelfBuiltStore()
        root.self_built = store
    return store


def _subtree(agent: Any) -> list[Any]:
    """拥有者自己 + 全部后代（先序）。作用域就是这棵子树。"""
    out: list[Any] = [agent]
    for child in tuple(getattr(agent, "children", ()) or ()):
        out.extend(_subtree(child))
    return out


def _tree(agent: Any) -> list[Any]:
    """整棵树（从根开始先序）——拆开共用注册表时要看得见兄弟节点。"""
    root: Any = agent
    while getattr(root, "parent", None) is not None:
        root = root.parent
    return _subtree(root)


def is_self_built(tool: Tool) -> bool:
    """这个工具是不是注册出来的自造工具（靠 ``Tool.runtime_registered`` 声明）。"""
    return tool.runtime_registered


def strip_self_built(registry: ToolRegistry) -> ToolRegistry:
    """返回去掉自造工具的注册表（顺序不变）。

    恢复 / 分叉用：L2 是**会话内**注册，不随日志重建（见模块文档）。
    """
    kept = tuple(registry.get(name) for name in registry.names())
    return ToolRegistry(tuple(tool for tool in kept if tool is not None and not is_self_built(tool)))


#: 占位符所在的下文。安全的只有三种：引号外、双引号内、（分隔符未引用的）heredoc 体内。
_CONTEXT_PLAIN = "plain"
_CONTEXT_DOUBLE = "double"
_CONTEXT_HEREDOC = "heredoc"
_SAFE_CONTEXTS = frozenset({_CONTEXT_PLAIN, _CONTEXT_DOUBLE, _CONTEXT_HEREDOC})


@dataclass(frozen=True)
class _Slot:
    """模板里的一个占位符：位置、参数名、所在下文。"""

    start: int
    end: int
    name: str
    context: str


def _scan_placeholders(template: str) -> tuple[list[_Slot], str]:
    """一次扫描，找出全部占位符及其所在下文，并返回"引号外的模板"（供关键字检查）。

    为什么不能只看"在不在引号里"：``shlex.quote`` 只在 bash **尊重引用**的位置保护值。
    bash 有几处会对已经引用过的内容**再求值**——未引用分隔符的 heredoc 体会展开
    ``$(...)``、算术展开 ``$(( ))`` 会把值当表达式解析（``a[$(cmd)]`` 能执行命令）、
    ``"${x:-"…"}"`` 里的嵌套引号会改变引用边界。所以这里按 bash 的规则走一遍：
    引号状态、heredoc 头与体、算术展开范围、反斜杠转义，各自给出下文。

    Returns:
        ``(占位符列表, 屏蔽了引号内与 heredoc 体内容的模板副本)``。
    """
    slots: list[_Slot] = []
    masked = list(template)
    length = len(template)
    index = 0
    in_single = False
    in_double = False
    # 等待开始的 heredoc：``(分隔符, 是否 <<-, 分隔符是否被引用)``；同一行可以写多个。
    pending: list[tuple[str, bool, bool]] = []
    heredoc: tuple[str, bool, bool] | None = None
    arithmetic = 0  # 算术展开的括号深度；0 = 不在算术展开里

    def mask(start: int, stop: int) -> None:
        for position in range(start, min(stop, length)):
            if masked[position] not in "\n":
                masked[position] = " "

    while index < length:
        if heredoc is not None:
            newline = template.find("\n", index)
            line_end = length if newline == -1 else newline
            line = template[index:line_end]
            body = line.lstrip("\t") if heredoc[1] else line
            if body == heredoc[0]:
                heredoc = None
                mask(index, line_end + 1)
                index = line_end + 1
                continue
            mask(index, line_end + 1)
            # heredoc 体是数据：引号字符是字面量，只有反斜杠能转义下一个字符。
            position = index
            while position < line_end:
                if template[position] == "\\" and position + 1 < line_end:
                    position += 2
                    continue
                match = _PLACEHOLDER.match(template, position)
                if match is not None:
                    context = (
                        "heredoc_quoted" if heredoc[2] else _CONTEXT_HEREDOC
                    )
                    slots.append(_Slot(position, match.end(), match.group(1), context))
                    position = match.end()
                    continue
                position += 1
            index = line_end + 1
            continue

        char = template[index]
        if arithmetic:
            if arithmetic == 1 and template.startswith("))", index):
                arithmetic = 0
                index += 2
                continue
            if char == "(":
                arithmetic += 1
            elif char == ")":
                arithmetic -= 1
            match = _PLACEHOLDER.match(template, index)
            if match is not None:
                slots.append(_Slot(index, match.end(), match.group(1), "arithmetic"))
                index = match.end()
                continue
            index += 1
            continue
        if in_single:
            if char == "'":
                in_single = False
            else:
                masked[index] = " "
                match = _PLACEHOLDER.match(template, index)
                if match is not None:
                    slots.append(_Slot(index, match.end(), match.group(1), "single"))
                    index = match.end()
                    continue
            index += 1
            continue
        # ---- 双引号内 / 引号外 ----
        if char == "\\":
            match = _PLACEHOLDER.match(template, index + 1)
            if match is not None:
                slots.append(_Slot(index + 1, match.end(), match.group(1), "escaped"))
                index = match.end()
                continue
            mask(index, index + 1)
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = True
            index += 1
            continue
        if char == '"':
            in_double = not in_double
            index += 1
            continue
        if template.startswith("$((", index):
            arithmetic = 1
            index += 3
            continue
        if (
            not in_double
            and template.startswith("((", index)
            and (index == 0 or template[index - 1] in ";&|({ \t\n")
        ):
            arithmetic = 1
            index += 2
            continue
        if char == "$" and _PLACEHOLDER.match(template, index + 1) is not None:
            match = _PLACEHOLDER.match(template, index + 1)
            assert match is not None
            slots.append(_Slot(index + 1, match.end(), match.group(1), "dollar"))
            index = match.end()
            continue
        if (
            not in_double
            and template.startswith("<<", index)
            and not template.startswith("<<<", index)
        ):
            # heredoc 头：``<<[-] 分隔符``；分隔符带引号（或反斜杠）时 heredoc 体不展开。
            cursor = index + 2
            strip_tabs = template.startswith("-", cursor)
            if strip_tabs:
                cursor += 1
            while cursor < length and template[cursor] in " \t":
                cursor += 1
            quoted = False
            delimiter = ""
            if cursor < length and template[cursor] in "\"'":
                quote = template[cursor]
                closing = template.find(quote, cursor + 1)
                closing = length - 1 if closing == -1 else closing
                delimiter = template[cursor + 1 : closing]
                quoted = True
                cursor = closing + 1
            else:
                stop = cursor
                while stop < length and template[stop] not in " \t\n;&|<>()":
                    stop += 1
                raw = template[cursor:stop]
                if raw.startswith("\\"):
                    quoted = True
                    raw = raw[1:]
                delimiter = raw
                cursor = stop
            if delimiter:
                pending.append((delimiter, strip_tabs, quoted))
            index = cursor
            continue
        match = _PLACEHOLDER.match(template, index)
        if match is not None:
            context = _CONTEXT_DOUBLE if in_double else _CONTEXT_PLAIN
            slots.append(_Slot(index, match.end(), match.group(1), context))
            index = match.end()
            continue
        if in_double:
            masked[index] = " "
        index += 1
        if char == "\n" and pending and heredoc is None:
            heredoc = pending.pop(0)
    return slots, "".join(masked)


#: 会把"已经引用过的参数"再当代码 / 算术表达式求值的命令——模板里不允许出现。
#: 只在**命令位置**匹配（行首 / ``;`` ``&`` ``|`` ``(`` ``{`` 之后），引号里的文字不算。
_REEVALUATING_COMMANDS = re.compile(
    r"(?:^|[;&|({\n])[ \t]*(?:let|eval|expr|declare|typeset)\b"
)


def _scalar(value: Any, name: str) -> tuple[str, str | None]:
    """参数值 → 可放进 shell 变量赋值的文本（非标量给出可读错误）。"""
    if value is None:
        return "", None
    if isinstance(value, bool):
        return "true" if value else "false", None
    if isinstance(value, (int, float)):
        return str(value), None
    if isinstance(value, str):
        return value, None
    return "", (
        f"参数 {name!r} 是 {type(value).__name__}——命令模板只接受标量"
        "（字符串 / 数字 / 布尔）；数组与对象请先在命令里用 jq / awk 之类处理。"
    )


def _variable(name: str) -> str:
    """占位符对应的 shell 变量名（``{{file}}`` → ``M_file``）。"""
    return f"M_{name}"


def render_command(template: str, args: dict[str, Any]) -> tuple[str, str | None]:
    """把模板里的 ``{{参数名}}`` 换成对**预赋值 shell 变量**的引用。

    值不直接拼进命令：渲染结果形如 ``M_path='a b'; cat "${M_path}"``——每个参数先在
    命令开头用 ``shlex.quote`` 赋给一个变量，模板里只出现变量引用。这样无论模板把
    占位符放在哪里（引号外、双引号内、嵌套的 ``"${x:-…}"``、heredoc 体），bash 的
    引用规则都由**变量引用**本身保证，而不是靠"值在引号外面所以安全"的推断：
    值里的空格 / 引号 / ``$(...)`` / 换行都只是数据。

    两个例外在注册期就拒绝（见 :func:`_validate`）：单引号里与反斜杠后的占位符
    （变量不会展开，值会丢），以及算术展开里的占位符（bash 会把值再当表达式求值）。

    Returns:
        ``(渲染后的命令, 错误说明或 None)``。
    """
    slots, _masked = _scan_placeholders(template)
    error: str | None = None
    pieces: list[str] = []
    assignments: list[str] = []
    assigned: set[str] = set()
    position = 0
    for slot in slots:
        value, slot_error = _scalar(args.get(slot.name), slot.name)
        if slot_error is not None and error is None:
            error = slot_error
        variable = _variable(slot.name)
        if variable not in assigned:
            assigned.add(variable)
            assignments.append(f"{variable}={shlex.quote(value)}")
        reference = f"${variable}" if slot.context == _CONTEXT_HEREDOC else f'"${{{variable}}}"'
        pieces.append(template[position : slot.start])
        pieces.append(reference)
        position = slot.end
    pieces.append(template[position:])
    prefix = "".join(f"{item}; " for item in assignments)
    return prefix + "".join(pieces), error


def _bash_tool_for(ctx: ToolContext) -> Tool:
    """本次调用该用哪个 ``bash``：优先用本智能体注册表里的（同一 shell 实现）。

    读的是句柄当前的表而不是本批次的快照：L2 工具只关心"用哪个 shell 实现"，
    不关心本批次可见的名单。
    """
    registry = getattr(ctx.agent, "tools", None)
    found = registry.get("bash") if isinstance(registry, ToolRegistry) else None
    return found if found is not None else make_bash_tool()


def _make_tool(entry: SelfBuiltEntry, store: SelfBuiltStore) -> Tool:
    """把账本条目变成一个普通 ``Tool``（管道零特殊分支）。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        # 自造工具按 bash 路径执行：这个智能体**能用 bash** 才能执行它。allowed_tools 明确
        # 不含 bash 的智能体（被父收窄成只读工具），不能借自造工具拿回一个 shell。
        allowed = getattr(getattr(ctx.agent, "spec", None), "allowed_tools", None)
        if allowed is not None and "bash" not in allowed:
            return ToolResult(
                content=(
                    f"错误：自造工具 {entry.name!r} 按 bash 路径执行，而当前智能体可用的工具里"
                    "没有 bash——它不能执行这个工具。"
                ),
                is_error=True,
            )
        store.mark_used(entry)  # 被调用了：刷新"上次使用"（按拥有者自己的轮次计）
        rendered, error = render_command(entry.command, args)
        if error is not None:
            return ToolResult(
                content=f"错误：自造工具 {entry.name!r} 无法渲染命令：{error}",
                is_error=True,
            )
        result = await _bash_tool_for(ctx).execute({"command": rendered}, ctx)
        metadata = dict(result.metadata or {})
        metadata.update(
            {"self_built": True, "owner": entry.owner.id, "rendered_command": rendered}
        )
        return ToolResult(content=result.content, is_error=result.is_error, metadata=metadata)

    def command_of(args: dict[str, Any]) -> str | None:
        """审批提示 / 钩子 / 副作用记账要看到**渲染后**的命令，不是参数原文。"""
        rendered, error = render_command(entry.command, args)
        return None if error is not None or not rendered else rendered

    return Tool(
        name=entry.name,
        description=entry.description,
        parameters=entry.parameters,
        execute=execute,
        # 与 bash 同款声明：明知是执行命令、会被沙箱包住（ADR-0026 的 ToolAccess 规范）。
        access=ToolAccess(action="exec", opaque=True),
        # 作用域靠树、不靠名单：子智能体的 allowed_tools 是派生那一刻冻结的。
        runtime_registered=True,
        command_of=command_of,
    )


def _validate(
    agent: AgentHandle,
    store: SelfBuiltStore,
    *,
    name: str,
    description: str,
    parameters: Any,
    command: str,
) -> None:
    """注册前的全部校验——任何一条不满足都抛可读的 :class:`SelfBuiltError`。"""
    if not _TOOL_NAME.match(name):
        raise SelfBuiltError(
            f"工具名 {name!r} 不合法：必须以小写字母开头，只含小写字母、数字与下划线，最长 64 个字符。"
        )
    if name in agent.tools:
        raise SelfBuiltError(
            f"工具名 {name!r} 已被占用——当前工具表里已经有同名工具，换一个名字。"
        )
    existing = store.entries.get(name)
    if existing is not None:
        raise SelfBuiltError(
            f"本会话已经注册过名为 {name!r} 的自造工具（由 {existing.owner.id!r} 注册）——"
            + "自造工具的名字在整个会话里必须唯一，换一个名字。"
        )
    if len(store.entries) >= MAX_SELF_BUILT_TOOLS:
        raise SelfBuiltError(
            f"本会话的自造工具已达上限 {MAX_SELF_BUILT_TOOLS} 个，不再注册。"
            + f"连续 {IDLE_TURNS_BEFORE_EVICTION} 轮没被调用的会在轮次边界自动摘除；"
            + "先把不用的工具用起来，或等它被淘汰后再注册。"
        )
    if not description.strip():
        raise SelfBuiltError("说明书不能为空——它每轮都会进请求，写清这个工具做什么、什么时候用。")
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SelfBuiltError(
            f"说明书太长（{len(description)} 字符，上限 {MAX_DESCRIPTION_CHARS}）——"
            + "说明书每轮都要重付成本，请写短一点。"
        )
    if not isinstance(parameters, dict) or parameters.get("type") != "object":
        raise SelfBuiltError('参数 Schema 必须是 JSON 对象且 "type" 为 "object"。')
    properties = parameters.get("properties", {})
    if not isinstance(properties, dict):
        raise SelfBuiltError('参数 Schema 的 "properties" 必须是对象（参数名 → 各自的 Schema）。')
    unsupported = unsupported_keywords(parameters)
    if unsupported:
        raise SelfBuiltError(
            "参数 Schema 用到了校验器不支持的关键字（注册期报错，不静默放过）："
            + "、".join(unsupported)
            + "。支持的关键字见 tools/validate.py。"
        )
    if not command.strip():
        raise SelfBuiltError("命令模板不能为空。")
    slots, masked = _scan_placeholders(command)
    undeclared = sorted({slot.name for slot in slots if slot.name not in properties})
    if undeclared:
        raise SelfBuiltError(
            "命令模板里的占位符没有在参数 Schema 里声明：" + "、".join(undeclared)
            + "（占位符写成 {{参数名}}，且必须在 properties 里有同名参数）。"
        )
    single = sorted({slot.name for slot in slots if slot.context == "single"})
    if single:
        raise SelfBuiltError(
            "占位符不能写在单引号内：" + "、".join(single)
            + "——harness 把值赋给 shell 变量后在模板里引用，单引号里的引用不会展开，值会丢。"
            + "请把占位符移到单引号外面（需要引用时让 harness 加双引号：直接写 {{参数名}}）。"
        )
    literal = sorted(
        {slot.name for slot in slots if slot.context in ("escaped", "dollar", "heredoc_quoted")}
    )
    if literal:
        raise SelfBuiltError(
            "这些占位符所在的写法不会展开变量，值会丢：" + "、".join(literal)
            + "——占位符前面不能有反斜杠或 $，也不能放在用引号 / 反斜杠引用了分隔符的 heredoc 里"
            + "（如 <<'EOF'）。"
        )
    arithmetic = sorted({slot.name for slot in slots if slot.context == "arithmetic"})
    if arithmetic:
        raise SelfBuiltError(
            "占位符不能出现在算术展开里：" + "、".join(arithmetic)
            + "——bash 的 $(( )) / (( )) 会把值当成算术表达式再求值一次，"
            + "值里的 a[$(命令)] 这类内容能执行命令，引用挡不住。请改成先给普通变量赋值、"
            + "在算术里引用变量名之外的普通命令，或把计算放进独立步骤。"
        )
    reevaluating = sorted(set(_REEVALUATING_COMMANDS.findall(masked)))
    if reevaluating:
        raise SelfBuiltError(
            "命令模板里不能使用 " + "、".join(reevaluating)
            + "：这些命令会把参数值再当成代码或算术表达式求值一次，引用挡不住注入。"
        )
    reserved = sorted(set(properties) & {"grant_paths", "grant_hosts"})
    if reserved:
        raise SelfBuiltError(
            "参数名不能是 " + "、".join(reserved)
            + "：它们是内置工具用来显式申请越界资源的保留字段，自造工具的参数只是数据。"
        )


def _detach_foreign(agent: Any, owner: Any) -> None:
    """把树里**不属于拥有者子树、却与拥有者共用同一张注册表**的句柄拆成副本。

    注册表对象在树里默认是共享的（恢复 / 分叉出来的树、恢复后的 wiring 都依赖这一点）。
    作用域要求兄弟节点看不到自造工具，所以注册前先把"共用同一张表"的外部句柄换成
    副本——此后它们不再跟着这张表走（后续 wiring 也不会传播到它们，代价已知）。
    """
    subtree = {id(handle) for handle in _subtree(owner)}
    for handle in _tree(agent):
        if id(handle) not in subtree and handle.tools is owner.tools:
            handle.tools = owner.tools.copy()


def register_self_built(
    agent: AgentHandle,
    *,
    name: str,
    description: str,
    parameters: dict[str, Any],
    command: str,
    record: Callable[[Any], Any] | None = None,
) -> Tool:
    """校验并注册一个自造工具，返回工具对象（已追加进拥有者与后代的注册表）。

    **注册不执行任何命令**：模板只是被存下来，等模型真的调用时才渲染并执行。

    Raises:
        SelfBuiltError: 任何一条校验不通过（原因可读）。
    """
    store = store_of(agent)
    _validate(
        agent, store, name=name, description=description, parameters=parameters, command=command
    )
    # 冲突预检：子树里的每张表都不能已有同名工具——否则摘除时会误删别人的工具。
    for handle in _subtree(agent):
        if name in handle.tools:
            raise SelfBuiltError(
                f"后代智能体 {handle.id!r} 的工具表里已有同名工具 {name!r}——"
                + "自造工具的名字在整个会话里必须唯一，换一个名字。"
            )
    schema = copy.deepcopy(dict(parameters))
    entry = SelfBuiltEntry(
        name=name,
        owner=agent,
        description=description,
        parameters=schema,
        command=command,
        registered_turn=store.turn_of(agent),
        last_used_turn=store.turn_of(agent),
    )
    tool = _make_tool(entry, store)
    entry.tool = tool
    recorder = record if record is not None else getattr(agent, "record", None)
    # 先记账、后落地：记账失败（会话已关闭等）时不能留下一个"装好了却没留痕"的工具。
    if recorder is not None:
        recorder(
            ToolRegisteredEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                tool_name=name,
                description=description,
                parameters=copy.deepcopy(schema),
                command=command,
                tool_count=len(agent.tools) + 1,
            )
        )
    _detach_foreign(agent, agent)
    store.entries[name] = entry
    for handle in _subtree(agent):
        if name not in handle.tools:
            handle.tools.register(tool)  # 追加在尾部：前面的说明书顺序不动
    return tool


def _evict(
    store: SelfBuiltStore, entry: SelfBuiltEntry, idle_turns: int, *, reason: str = "idle"
) -> None:
    """摘掉一个自造工具：从账本与拥有者子树的每张注册表里移除，并记一条事件。

    **按对象身份移除**：只删"确实是这个自造工具"的那一项，绝不误删后代表里
    同名的别的工具。记账失败（会话已关闭等）不能掀翻轮次。
    """
    store.entries.pop(entry.name, None)
    for handle in _subtree(entry.owner):
        if handle.tools.get(entry.name) is entry.tool:
            handle.tools.remove(entry.name)
    try:
        entry.owner.record(
            ToolRemovedEvent(
                agent_id=entry.owner.id,
                parent_id=entry.owner.parent_id,
                tool_name=entry.name,
                reason=reason,
                idle_turns=idle_turns,
                tool_count=len(entry.owner.tools),
            )
        )
    except Exception:  # noqa: BLE001 —— 摘除失败不能掀翻轮次
        return


def begin_self_built_turn(agent: AgentHandle) -> None:
    """turn 边界：轮次计数 +1，并摘掉**本智能体拥有**且连续多轮没被调用的自造工具。

    由 ``agent/tree.py::open_turn`` 调用——**只在 turn 边界摘除**（ADR-0026）：
    摘除会改工具说明书、进而改请求前缀，轮次中间做等于让同一次请求前后不一致。

    轮次按拥有者自己计；**结算只看拥有者是本智能体的条目**（别的智能体的轮次边界不能
    把它的工具从轮次中间抽走），外加拥有者已经结束、不再在树上的条目（释放上限）。

    摘除顺序：从**最后注册**的开始，前面的说明书顺序尽量不动。
    """
    store = store_of(agent)
    store.turns[agent.id] = store.turn_of(agent) + 1
    current = store.turns[agent.id]
    live = {id(handle) for handle in _tree(agent)}
    for entry in reversed(list(store.entries.values())):
        if entry.owner is agent:
            idle = current - 1 - entry.last_used_turn
            if idle >= IDLE_TURNS_BEFORE_EVICTION:
                _evict(store, entry, idle)
        elif id(entry.owner) not in live:
            # 拥有者已经结束并被摘出树：它的子树不可能再跑（父结束则子必须结束），
            # 条目留着只会占着 20 个的上限——在任何 turn 边界回收都安全。
            _evict(store, entry, 0, reason="owner_finished")


def make_register_tool() -> Tool:
    """构造元工具 ``register_tool``（由 ``app/`` 装配进注册表）。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        agent = ctx.agent
        if agent is None:
            return ToolResult(
                content="错误：register_tool 需要智能体句柄（当前上下文没有接线）。",
                is_error=True,
            )
        try:
            tool = register_self_built(
                agent,
                name=str(args["name"]),
                description=str(args["description"]),
                parameters=args["parameters"],
                command=str(args["command"]),
                record=ctx.record,
            )
        except (SelfBuiltError, ValueError) as exc:
            return ToolResult(content=f"错误：注册被拒绝——{exc}", is_error=True)
        store = store_of(agent)
        return ToolResult(
            content=(
                f"已注册工具 {tool.name!r}（本会话第 {len(store.entries)} / "
                + f"{MAX_SELF_BUILT_TOOLS} 个自造工具）。下一次请求起可以直接调用它；"
                + f"连续 {IDLE_TURNS_BEFORE_EVICTION} 轮没被调用会在轮次边界自动摘除。"
            ),
            metadata={"self_built": True, "tool_name": tool.name},
        )

    return Tool(
        name="register_tool",
        description=REGISTER_TOOL_DESCRIPTION,
        parameters=REGISTER_TOOL_SCHEMA,
        execute=execute,
        # 注册本身不执行命令；它装进表里的那个工具会在**调用时**按 exec + opaque 判定。
        # 声明成 exec + opaque：注册不碰工作区（边界内放行），真正的越界在调用时才判定。
        access=ToolAccess(action="exec", opaque=True),
        # 如实声明：注册不碰工作区、不起进程——否则管道会按 exec 记一条
        # "启动了进程"的假副作用事件（参数里正好有 command 字段）。
        side_effects=False,
    )
