"""Meteor 共享词汇表：内容块、消息、模型请求、用量、智能体规格与事件流。

按解耦地图（``docs/20-design/decoupling.md``），这是全项目唯一允许被所有层共同依赖的
底层数据模块，只定义不可变数据结构和轻量只读辅助方法，不引用任何上层实现。

关键设计约定：

* **内容块一等公民**（ADR-0002）：消息体由有序 ``ContentBlock`` 组成，显式区分
  文本、推理块（``ReasoningBlock``）、工具调用与工具结果；
* **前缀缓存字段齐全**（ADR-0002 / M0）：``ModelRequest`` 预留 ``cache_key`` 与
  ``cache_breakpoints``，``Usage`` 显式拆分 ``cached_tokens`` 与 ``cache_creation_tokens``；
* **多智能体与事件流**（ADR-0004 / ADR-0008 / ADR-0011）：每条事件都携带
  ``agent_id``、``parent_id``、``seq``、``ts`` 且自描述，支持直接序列化为 JSONL；
* **运行时句柄不在本模块**：持有 ``ModelProvider`` / ``EventLog`` 等运行期协作对象的
  ``AgentHandle`` 放在 ``agent/`` 层，避免底层词汇表反向依赖上层接口；
* **编解码对称**（ADR-0008 / ADR-0017）：``to_dict()`` 与 ``event_from_dict()`` 严格互逆，
  ``metadata`` 里的 ``Path`` / ``tuple`` 用 ``__type__`` 标签保真——
  只有写没有读的系统，落盘等于单向倾倒。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Literal

__all__ = [
    "Role",
    "AccessAction",
    "PermissionVerdict",
    "SideEffectKind",
    "BudgetLimit",
    "MarkKind",
    "MarkSource",
    "InboxKind",
    "InboxMessage",
    "SandboxMode",
    "WriteIsolation",
    "WorktreeAction",
    "AgentStatus",
    "utc_now",
    "TextBlock",
    "ReasoningBlock",
    "ToolCallBlock",
    "ToolResultBlock",
    "ContentBlock",
    "Message",
    "SystemSection",
    "ToolSpec",
    "Usage",
    "PriceTable",
    "ModelRequest",
    "TextDelta",
    "ReasoningDelta",
    "ToolCallDelta",
    "MessageDone",
    "ModelStreamEvent",
    "Boundary",
    "SandboxPolicy",
    "Budget",
    "AgentSpec",
    "AgentSnapshot",
    "TreeNodeSnapshot",
    "TreeSnapshot",
    "AgentSpawnedEvent",
    "AgentFinishedEvent",
    "WorktreeEvent",
    "ToolRegisteredEvent",
    "ToolRemovedEvent",
    "BaseEvent",
    "TurnStartedEvent",
    "UserMessageEvent",
    "AssistantMessageEvent",
    "ToolCallStartedEvent",
    "ToolResultEvent",
    "HarnessMessageEvent",
    "TurnFinishedEvent",
    "AgentCancelledEvent",
    "ErrorEvent",
    "PermissionDecisionEvent",
    "ApprovalRequestedEvent",
    "ApprovalResolvedEvent",
    "SideEffectEvent",
    "ContextMarkedEvent",
    "CompactionSummaryEvent",
    "CompactionPausedEvent",
    "SweepRequestedEvent",
    "ModelAttemptEvent",
    "ModelDegradedEvent",
    "SandboxDegradedEvent",
    "HookPoint",
    "HookKind",
    "HookPayload",
    "HookEvent",
    "SkillLoadedEvent",
    "McpServerEvent",
    "McpToolCallEvent",
    "BudgetExhaustedEvent",
    "SnapshotEvent",
    "UndoEvent",
    "TextDeltaEvent",
    "ReasoningDeltaEvent",
    "LogEvent",
    "AgentEvent",
    "snapshot_to_dict",
    "LOG_FORMAT_VERSION",
    "METADATA_TYPE_KEY",
    "EVENT_REGISTRY",
    "encode_metadata",
    "decode_metadata",
    "event_from_dict",
]

Role = Literal["system", "user", "assistant", "tool", "harness"]
#: 一次操作的动作类型（判定请求与记账事件共用）。
AccessAction = Literal["read", "write", "exec", "network", "unknown"]
#: 判定结论。``error`` **只由管道在判定失效时写入**——判定器本身只返回前三种。
PermissionVerdict = Literal["allow", "deny", "ask", "error"]
#: 副作用种类。``reversible`` 留给 M5 的快照 / undo。
SideEffectKind = Literal["file_write", "file_edit", "process_spawn"]
#: 预算耗尽的原因分类（与 ``Budget`` 的字段 + 连续截断熔断对应）。
BudgetLimit = Literal[
    "max_steps",
    "max_tokens",
    "max_cost",
    "consecutive_truncations",
    "tree_max_tokens",
    "tree_max_cost",
]
#: 标记种类（ADR-0014 决定 1 的四类死内容）。
MarkKind = Literal["superseded", "stale", "duplicate", "similar", "explicit"]
#: 标记来源——**2×2 实验的第二个变量就靠它区分**（规则标记 vs 模型显式标记）。
MarkSource = Literal["rule", "model"]
#: 收件箱消息种类：用户的转向 / 子智能体的返回（M7-6）。
InboxKind = Literal["steering", "child_return"]
SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
WriteIsolation = Literal["private-dir", "git-worktree"]
#: 工程档写隔离的记账动作（M7-8）。
WorktreeAction = Literal[
    "created", "degraded", "merged", "merge_failed", "cleaned"
]
#: 钩子点（M6-6，对齐 ``docs/20-design/loop.svg`` 预留的三处）：
#: ``before_request`` 装配后、发模型前；``permission`` 工具管道判定之后、执行之前；
#: ``after_turn`` 记账后。**只有三个**——"钩子只在明确的几个点"（解耦地图第 4 条）。
HookPoint = Literal["before_request", "permission", "after_turn"]
#: 钩子类型：观察型（失效只记日志）与闸门型（失效即拒绝、只有"拒绝"这一种能力）。
HookKind = Literal["observer", "gate"]
AgentStatus = Literal["idle", "running", "waiting_approval", "completed", "cancelled", "error"]


def utc_now() -> str:
    """返回 ISO-8601 格式的 UTC 时间戳（秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# 内容块与消息（ADR-0002）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TextBlock:
    """普通文本内容块。"""

    text: str


@dataclass(frozen=True)
class ReasoningBlock:
    """推理/思考内容块（如 DeepSeek 的 ``reasoning_content``）。

    ``opaque`` 预留给需要原样回传加密签名或不透明元数据的厂商。
    """

    text: str
    opaque: str | None = None


@dataclass(frozen=True)
class ToolCallBlock:
    """模型提议的一次工具调用。

    ``arguments_raw`` 保持原始 JSON 字符串，不在解析前修改，确保截断/残缺 JSON
    也能忠实落账并由工具管道报错。
    """

    id: str
    name: str
    arguments_raw: str


@dataclass(frozen=True)
class ToolResultBlock:
    """一次工具调用的执行结果，通过 ``tool_call_id`` 与提议配对。"""

    tool_call_id: str
    content: str
    is_error: bool = False
    metadata: dict[str, Any] | None = None


ContentBlock = TextBlock | ReasoningBlock | ToolCallBlock | ToolResultBlock


@dataclass(frozen=True)
class InboxMessage:
    """一条进入智能体收件箱的消息（M7-6）。

    收件箱是**非持久**的运行期队列：``AgentHandle.inbox`` 里的消息在循环的合适节点
    由 ``agent/steering.py::drain_steering`` 取出，再以日志事件进入该智能体的当前轮
    （转向消息 → ``UserMessageEvent``；子智能体返回 → ``HarnessMessageEvent``）。

    * ``steering``：用户的转向输入（智能体正在干活时又输入的话，插进**当前这一轮**）；
    * ``child_return``：子智能体的返回（``source_id`` 是子智能体 id），只进父的上下文。
    """

    kind: InboxKind
    text: str
    source_id: str | None = None


@dataclass(frozen=True)
class Message:
    """对话中的一条结构化消息。"""

    role: Role
    content: tuple[ContentBlock, ...]

    @classmethod
    def system(cls, text: str) -> Message:
        return cls(role="system", content=(TextBlock(text=text),))

    @classmethod
    def user(cls, text: str) -> Message:
        return cls(role="user", content=(TextBlock(text=text),))

    @classmethod
    def harness(cls, text: str) -> Message:
        return cls(role="harness", content=(TextBlock(text=text),))

    @classmethod
    def assistant(
        cls,
        text: str = "",
        *,
        reasoning: str = "",
        reasoning_opaque: str | None = None,
        tool_calls: tuple[ToolCallBlock, ...] = (),
    ) -> Message:
        blocks: list[ContentBlock] = []
        if reasoning or reasoning_opaque is not None:
            blocks.append(ReasoningBlock(text=reasoning, opaque=reasoning_opaque))
        if text:
            blocks.append(TextBlock(text=text))
        blocks.extend(tool_calls)
        return cls(role="assistant", content=tuple(blocks))

    @classmethod
    def tool_result(
        cls,
        tool_call_id: str,
        content: str,
        *,
        is_error: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> Message:
        return cls(
            role="tool",
            content=(
                ToolResultBlock(
                    tool_call_id=tool_call_id,
                    content=content,
                    is_error=is_error,
                    metadata=metadata,
                ),
            ),
        )

    @property
    def text(self) -> str:
        """拼合消息中的所有普通文本块。"""
        return "".join(block.text for block in self.content if isinstance(block, TextBlock))

    @property
    def reasoning(self) -> str:
        """拼合消息中的所有推理块文本。"""
        return "".join(block.text for block in self.content if isinstance(block, ReasoningBlock))

    @property
    def tool_calls(self) -> tuple[ToolCallBlock, ...]:
        """提取消息中的所有工具调用提议。"""
        return tuple(block for block in self.content if isinstance(block, ToolCallBlock))

    @property
    def tool_results(self) -> tuple[ToolResultBlock, ...]:
        """提取消息中的所有工具结果块。"""
        return tuple(block for block in self.content if isinstance(block, ToolResultBlock))

    def without_reasoning(self) -> Message:
        """返回剥离推理块后的新消息（跨 turn 上下文投影时使用）。"""
        filtered = tuple(block for block in self.content if not isinstance(block, ReasoningBlock))
        return Message(role=self.role, content=filtered)


# --------------------------------------------------------------------------- #
# 模型请求、用量与流式事件
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SystemSection:
    """系统提示词的一个命名分段，便于按智能体继承或替换。"""

    name: str
    content: str


@dataclass(frozen=True)
class ToolSpec:
    """给模型看的单个工具说明书。"""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    """一次模型调用或累计会话的 token 账本（含缓存拆分）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cache_creation_tokens: int = 0

    @property
    def uncached_tokens(self) -> int:
        return max(0, self.prompt_tokens - self.cached_tokens)

    @property
    def cache_hit_rate(self) -> float:
        if self.prompt_tokens <= 0:
            return 0.0
        return min(1.0, max(0.0, self.cached_tokens / self.prompt_tokens))

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            cache_creation_tokens=self.cache_creation_tokens + other.cache_creation_tokens,
        )


@dataclass(frozen=True)
class PriceTable:
    """每百万 token 的四档估算单价（**配置项、缺省不启用；单价由用户提供，非内置价目表**）。"""

    input_per_million: float | None = None
    cached_per_million: float | None = None
    cache_creation_per_million: float | None = None
    output_per_million: float | None = None

    def __post_init__(self) -> None:
        for name in (
            "input_per_million",
            "cached_per_million",
            "cache_creation_per_million",
            "output_per_million",
        ):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"{name} 必须是数字或 None（单位：每百万 token），实际为 {value!r}"
                )
            numeric = float(value)
            if not math.isfinite(numeric) or numeric < 0:
                raise ValueError(
                    f"{name} 必须是 >=0 的有限数字（单位：每百万 token），实际为 {value!r}"
                )

    @property
    def is_complete(self) -> bool:
        """四档价格是否齐全；缺任一项都无法可靠计价。"""
        return (
            self.input_per_million is not None
            and self.cached_per_million is not None
            and self.cache_creation_per_million is not None
            and self.output_per_million is not None
        )


@dataclass(frozen=True)
class ModelRequest:
    """上下文装配产出的标准模型请求（厂商无关）。"""

    system: tuple[SystemSection, ...]
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    model: str = ""
    cache_key: str | None = None
    cache_breakpoints: tuple[int, ...] = ()


@dataclass(frozen=True)
class TextDelta:
    """模型流式吐出的一小段普通文本。"""

    text: str


@dataclass(frozen=True)
class ReasoningDelta:
    """模型流式吐出的一小段推理/思考文本。"""

    text: str
    opaque: str | None = None


@dataclass(frozen=True)
class ToolCallDelta:
    """模型流式吐出的工具调用分片。"""

    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""


@dataclass(frozen=True)
class MessageDone:
    """一次流式回复结束的收尾信号（含结束原因与用量）。"""

    finish_reason: str
    usage: Usage = field(default_factory=Usage)


ModelStreamEvent = TextDelta | ReasoningDelta | ToolCallDelta | MessageDone


# --------------------------------------------------------------------------- #
# 智能体规格、边界、预算与状态快照（ADR-0004 / ADR-0007 / ADR-0011）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Boundary:
    """一个智能体的能力边界声明。

    ``write_root`` 是**写收窄**（M7-7）：给定时该智能体只能写这个目录
    （默认档写隔离下是 ``<工作区>/.meteor/agents/<agent_id>/``），读范围仍是
    ``workspace``。``None`` 表示沿用档位对工作区的默认可写范围（根智能体）。
    """

    workspace: Path
    mode: SandboxMode = "workspace-write"
    write_isolation: WriteIsolation = "private-dir"
    allowed_hosts: tuple[str, ...] = ()
    write_root: Path | None = None


@dataclass(frozen=True)
class SandboxPolicy:
    """一次子进程沙箱策略（**纯数据、零行为**）。

    放在词汇表里而不是 ``sandbox/``：``Boundary`` / ``SandboxMode`` 已经在
    ``types.py``，它是同族词汇；而 ``tools`` / ``agent`` / ``app`` 三层都要读它，
    放这里就不必让这三层都依赖 ``sandbox/``。生成它的 ``sandbox/policy.py``
    依赖 ``types`` + ``permission``，方向仍然向下。

    **根必须是解析后的真实路径**——M6-1 实测 Seatbelt 的 ``subpath`` 按解析后的路径
    匹配：放行 ``/tmp/...`` 无效，必须写 ``/private/tmp/...``；``/var/folders`` 同理。
    归一化（realpath + macOS 上的大小写折叠）由生成方负责，本类只承载数据。

    **谁生成它**：判定结论 + ``Boundary``，不是工具自报——判定管"这次操作该不该做"，
    沙箱管"这个进程实际上能碰什么"（能力边界第二节）。
    """

    readable_roots: tuple[Path, ...] = ()
    writable_roots: tuple[Path, ...] = ()
    denied_roots: tuple[Path, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    #: 允许派生与执行进程。M6-1 实测：``process-exec`` 与 ``process-fork`` 必须一起放行
    #: ——少了 fork，连 ``echo a | tr`` 都会失败（M6-3 渲染 profile 时成对处理）。
    allow_process_exec: bool = True


@dataclass(frozen=True)
class HookPayload:
    """一次钩子调用看到的上下文——**只给事实，不给能力**（M6-6）。

    钩子拿不到判定器、审批器、日志或工具注册表：它能做的只有"看完事实后拒绝"。
    三个点各填各的字段（见 ``HookPoint``），其余留默认值。
    """

    agent_id: str
    point: HookPoint
    turn_id: str = ""
    step: int = 0
    #: ``permission`` 点：这次工具调用的身份与判定给出的具体值。
    tool_call_id: str = ""
    tool_name: str = ""
    action: AccessAction = "unknown"
    #: 判定是否已经由人批准过具体值（``ask`` 获批后为真）。
    approved: bool = False
    targets: tuple[str, ...] = ()
    #: ``bash`` 的完整命令文本（只有工具参数里有 ``command`` 时才有）。
    command: str | None = None
    #: ``after_turn`` 点：这一轮怎么结束的。
    finish_reason: str = ""
    steps: int = 0


@dataclass(frozen=True)
class Budget:
    """一个智能体的执行预算上限。

    ``max_steps`` 是**每轮**上限；``max_tokens`` / ``max_cost`` 是**会话累计**
    （从日志投影，M5-6）。``max_cost`` 以元为单位，需配置完整价目表才生效。

    命令行显式给过的上限会记进 ``session.json``，恢复 / 分叉会话时沿用
    （见 ``meteor.session.SessionBudget``）；这里只描述一次运行生效的预算。
    """

    max_steps: int = 30
    max_tokens: int | None = None
    max_cost: float | None = None


@dataclass(frozen=True)
class AgentSpec:
    """一个智能体的静态规格：身份名、模型、边界、提示段、工具范围与预算。"""

    name: str
    model: str
    boundary: Boundary
    system_sections: tuple[SystemSection, ...] = ()
    allowed_tools: tuple[str, ...] | None = None
    budget: Budget = field(default_factory=Budget)
    max_depth: int = 3


@dataclass(frozen=True)
class AgentSnapshot:
    """智能体当前运行状态快照（ADR-0011 要求 3：供前端启动或重连时拿到全貌）。

    **单节点**语义（M7-3 明确不改）：它描述**一个**智能体。整棵树的状态看
    ``TreeSnapshot``（由多个 ``AgentSnapshot`` 聚合出来，不另算一套事实）。
    """

    agent_id: str
    parent_id: str | None
    name: str
    status: AgentStatus
    step: int
    usage: Usage
    active_tool_calls: tuple[str, ...] = ()


@dataclass(frozen=True)
class TreeNodeSnapshot:
    """树级快照里的一个节点（M7-3）：单节点快照 + 树位置 + 每节点预算。"""

    agent: AgentSnapshot
    depth: int = 0
    children: tuple[str, ...] = ()
    budget: Budget = field(default_factory=Budget)


@dataclass(frozen=True)
class TreeSnapshot:
    """整棵智能体树的当前状态快照（ADR-0011 要求 3；M7-3）。

    ``nodes`` 按树的**先序遍历**（根在前、子节点跟在各自父节点之后）——父子的相对次序
    由列表确定，两份快照的逐字段比较也确定。每棵树共享一个日志，根是唯一持有会话身份、
    日志文件与关闭责任的那一个。
    """

    root_id: str
    nodes: tuple[TreeNodeSnapshot, ...] = ()


# --------------------------------------------------------------------------- #
# 日志事件与对外事件流（ADR-0004 / ADR-0008 / ADR-0011）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, kw_only=True)
class BaseEvent:
    """所有事件的公共头：携带血缘（agent_id / parent_id）、序号与时间戳。"""

    event_type: ClassVar[str]

    agent_id: str
    parent_id: str | None = None
    seq: int = 0
    ts: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        """序列化为自描述的纯 JSON 兼容字典。"""
        data: dict[str, Any] = {"type": self.event_type}
        for item in fields(self):
            data[item.name] = _serialize(getattr(self, item.name))
        return data


@dataclass(frozen=True, kw_only=True)
class TurnStartedEvent(BaseEvent):
    event_type: ClassVar[str] = "turn_started"
    turn_id: str


@dataclass(frozen=True, kw_only=True)
class UserMessageEvent(BaseEvent):
    event_type: ClassVar[str] = "user_message"
    message: Message


@dataclass(frozen=True, kw_only=True)
class AssistantMessageEvent(BaseEvent):
    event_type: ClassVar[str] = "assistant_message"
    message: Message
    finish_reason: str
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True, kw_only=True)
class ToolCallStartedEvent(BaseEvent):
    event_type: ClassVar[str] = "tool_call_started"
    tool_call_id: str
    name: str
    arguments_raw: str


@dataclass(frozen=True, kw_only=True)
class ToolResultEvent(BaseEvent):
    event_type: ClassVar[str] = "tool_result"
    name: str
    result: ToolResultBlock
    duration_ms: int = 0


@dataclass(frozen=True, kw_only=True)
class HarnessMessageEvent(BaseEvent):
    event_type: ClassVar[str] = "harness_message"
    message: Message


@dataclass(frozen=True, kw_only=True)
class TurnFinishedEvent(BaseEvent):
    event_type: ClassVar[str] = "turn_finished"
    turn_id: str
    finish_reason: str
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True, kw_only=True)
class AgentCancelledEvent(BaseEvent):
    event_type: ClassVar[str] = "agent_cancelled"
    reason: str


@dataclass(frozen=True, kw_only=True)
class ErrorEvent(BaseEvent):
    event_type: ClassVar[str] = "error"
    code: str
    message: str


@dataclass(frozen=True, kw_only=True)
class PermissionDecisionEvent(BaseEvent):
    """一次权限判定（与可能的审批）的记账事件（M3-1 / ADR-0018）。

    **只记账，不拦任何东西**：它的价值是让"到底拦没拦、为什么"事后可查
    （ADR-0006 要求记录判定调用次数与结论）。

    三个容易踩的点：

    * ``verdict="error"`` 表示**判定自己失效**（抛异常 / 超时 / 返回格式错误），
      操作因此被拒绝——它**不是**一种判定结论，判定器本身只返回 allow / deny / ask；
    * ``targets`` 是**被判定与被批准的具体值**（规范化后的路径或主机），
      不是目录、不是规则。批准 ``~/.config/app/foo.json`` 不等于批准整个 ``~/.config/``；
    * ``decide_ms`` 与 ``approve_ms`` **分开记**：混在一起就分不清"判定慢"和"人想得久"，
      M5 做预算分析时也用得上。

    本事件**不投影进模型上下文**——审计数据不是上下文。
    """

    event_type: ClassVar[str] = "permission_decision"

    tool_call_id: str
    tool_name: str
    action: AccessAction
    verdict: PermissionVerdict
    reason: str
    targets: tuple[str, ...] = ()
    approver: str | None = None
    decide_ms: int = 0
    approve_ms: int = 0


@dataclass(frozen=True, kw_only=True)
class ApprovalRequestedEvent(BaseEvent):
    """一次审批请求已经发出、正在等人回答（M7-11 / ADR-0025）。

    与 ``PermissionDecisionEvent`` 的分工：判定事件记"判了什么、最后怎样"（事后可查）；
    本事件在**发出请求的那一刻**落账，让前端在人还没回答时就能把请求放进待批准队列，
    并把该智能体显示为 ``waiting_approval``；回答由 ``ApprovalResolvedEvent`` 记。

    ``targets`` 是请求批准的**具体值**（规范化后的路径 / 主机），``reason`` 是判定给出的原因。
    本事件**不投影进模型上下文**——审批是人与 harness 之间的事，不是模型的历史。
    """

    event_type: ClassVar[str] = "approval_requested"

    tool_call_id: str
    tool_name: str
    action: AccessAction
    targets: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class ApprovalResolvedEvent(BaseEvent):
    """一次审批请求得到了回答（M7-11 / ADR-0025）。

    ``approved=False`` 可能是人拒绝，也可能是等待被取消（``approver="cancelled"``）——
    两者对工具调用的结果一样（按拒绝收尾），但审计上要分得清。
    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "approval_resolved"

    tool_call_id: str
    tool_name: str
    approved: bool
    targets: tuple[str, ...] = ()
    approver: str = ""


@dataclass(frozen=True, kw_only=True)
class SideEffectEvent(BaseEvent):
    """一次**真实发生过**的副作用的记账事件（M3-1 / ADR-0018）。

    判定事件的 ``verdict`` 说"打算怎么做"，本事件说"实际发生了什么"——
    两者必须分开，否则"批准了但没执行"和"没批准却执行了"在日志里长得一样。

    ``reversible`` 留给 M5 的写前快照 / undo：M3 的写原语一律记 ``False``，
    因为此时还没有任何恢复机制——**如实记，不要提前假装可逆**。
    M5 起，只有确实存了写前快照（``snapshot_ref`` 非空）的写才记 ``reversible=True``；
    ``bash`` 的 ``process_spawn`` 没有路径、无法做单文件快照，仍然如实记 ``False``。

    ``sha256_after`` 是这次写入**写进文件的内容**的 SHA-256（十六进制）。撤销前先比对
    文件现在的内容：还是这份内容才还原，否则说明有人在写入之后改过它——不还原、
    不覆盖。旧日志没有这个字段，解码为空串（撤销时不做比对）。

    本事件**不投影进模型上下文**——审计数据不是上下文。
    """

    event_type: ClassVar[str] = "side_effect"

    tool_call_id: str
    tool_name: str
    kind: SideEffectKind
    target: str
    reversible: bool = False
    snapshot_ref: str | None = None
    sha256_after: str = ""

    def __post_init__(self) -> None:
        if self.reversible and not self.snapshot_ref:
            raise ValueError(
                "SideEffectEvent 的 reversible=True 必须带非空 snapshot_ref——没有快照不能记可逆"
            )


@dataclass(frozen=True, kw_only=True)
class ContextMarkedEvent(BaseEvent):
    """一条"这段历史已经没用了"的标记（M4-1 / ADR-0014 决定 1）。

    **标记廉价**：只追加这一条事件，**不改写历史、不破坏前缀缓存**。
    真正跳过内容的是"清扫"（投影时跳过），那是昂贵的动作——
    两者必须分开，否则无法回答"为什么这条没进请求"。

    三个容易踩的点：

    * ``target_seq`` 指向**已存在的**某条事件；标记不能凭空创造内容；
    * ``paths`` 是 ``tuple[Path, ...]`` 而非 ``str``——活锁检测要跨平台比较路径
      （Windows 大小写不敏感、POSIX 敏感），字符串比较会出错；
    * ``source`` 区分"确定性规则标记"与"模型显式标记"——ADR-0014 的 2×2 实验
      靠它区分第二个变量。

    本事件**不投影进模型上下文**——标记是给清扫用的内部信号，不是给模型看的。
    （**与 ``CompactionSummaryEvent`` 的区别**：那个必须让模型知道，
    这个不能——模型看到"某条历史被标记为无用了"没有意义，只会被误导。）
    """

    event_type: ClassVar[str] = "context_marked"

    target_seq: int
    kind: MarkKind
    reason: str
    paths: tuple[Path, ...] = ()
    source: MarkSource = "rule"


@dataclass(frozen=True, kw_only=True)
class CompactionSummaryEvent(BaseEvent):
    """一次清扫的摘要（M4-1 / ADR-0014 的共同原则）。

    ADR-0014 要求清理**有记录、可逆到日志、让模型知道**——本事件同时满足前两条，
    而"让模型知道"由装配器把它投影成一条 ``HarnessMessageEvent`` 追加在历史末尾
    （原则 4：只追加，不改已有消息）。

    **本事件与 M3 的判定/副作用事件性质不同**：那些是纯审计数据，
    绝不能进模型上下文；本事件**必须让模型知道**——
    模型不知道自己的历史被清掉了，就会重读被清掉的文件（活锁的起点）。

    **原始事件一条都没丢**：清扫只是"投影时跳过"，日志里它们永远还在。
    所以压缩是可逆到日志的。

    ``saved_tokens_estimate`` 是**估算**（按 4 字符 1 token 粗算），
    不是真实 token 数——真实值由厂商的分词器决定，读文档时不要当成实测。
    """

    event_type: ClassVar[str] = "compaction_summary"

    swept_seqs: tuple[int, ...]
    kept_seqs: tuple[int, ...] = ()
    paths: tuple[Path, ...] = ()
    reason: str = ""
    saved_tokens_estimate: int = 0


@dataclass(frozen=True, kw_only=True)
class CompactionPausedEvent(BaseEvent):
    """活锁命中后写入的"暂停清扫"标记（M4-5 / ADR-0014 决定 4）。

    压缩会诱发自诱导活锁：压缩丢掉模型需要的文件 → 模型重读 → 又触发压缩
    → 丢掉另一个文件 → 无限循环（2612.29384 实测六个已发布 harness 里四个转到超时）。
    命中后必须**暂停清扫**，否则每一轮都在重复同一个循环。

    **暂停必须落日志**：放内存会在恢复会话后丢失，而"恢复后接着烧同一个活锁"
    正是要防的事。读侧只需要拿 ``until_turn`` 与当前用户轮次比一下就知道是否仍生效。

    三个容易踩的点：

    * ``summary_seq`` 指向**诱发这次重读的那次清扫**（一条 ``CompactionSummaryEvent``），
      用来去重——同一次清扫的同一个路径只提示一次，不刷屏；
    * ``paths`` 是被重读的路径，只认 ``read_file`` 的 ``metadata["path"]`` **精确匹配**；
      ``bash`` 绕道读（``sed`` / ``python -c``）追踪不到，这是诚实的盲区；
    * ``until_turn`` 按**用户轮次**算（不按 step）：暂停到该轮结束，
      下一条用户消息到来即自动失效——所以**不会永久卡死**。

    本事件**不投影进模型上下文**——给模型看的是那条 ``HarnessMessageEvent`` 提示
    （原理 02 规律 4 的"第三个声音"），暂停标记本身是给清扫器看的内部信号。
    """

    event_type: ClassVar[str] = "compaction_paused"

    summary_seq: int
    paths: tuple[Path, ...]
    reason: str
    until_turn: int


@dataclass(frozen=True, kw_only=True)
class SweepRequestedEvent(BaseEvent):
    """模型**请求**清扫某些条目（M4-4 的"模型自管"触发）。

    **它只是一个请求，不是结果**：真正扫哪几条由装配器的 ``sweep_context()`` 判定——
    不存在的序号、暂停期间的清扫都不会兑现。
    工具不能绕过判定直接清，否则活锁防护形同虚设。

    **不要求先标记**：模型自己点名就是它的判断。``model_self`` 的定义是"模型自己管"，
    框架再要求"必须先 mark_context"就等于替模型管了一半。

    本事件**不投影进模型上下文**：模型的意图已经在它的工具调用里，
    真正要告诉模型的是之后那条 ``CompactionSummaryEvent``（"你的历史被清掉了什么"）。
    """

    event_type: ClassVar[str] = "sweep_requested"

    requested_seqs: tuple[int, ...]
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class ModelAttemptEvent(BaseEvent):
    """一次模型调用尝试的记账事件（M5-3 重试与退避）。

    每次尝试（包括第一次）都记一条——**尝试次数必须能从事后日志里数出来**，
    否则"重试了几次、为什么慢"只能靠猜。不改写旧事件，只追加。

    ``delay_ms`` 是这次尝试**之前**等待的退避时长（第一次为 0），
    ``error_kind`` / ``status_code`` 描述**这次尝试的失败**（成功时为空/None）。

    ``model`` 是这次尝试**实际请求**的模型名：降级之后备用模型的第 1 次尝试与主模型
    的第 1 次尝试序号相同，没有它就无法从日志里分辨"重试了几次"与"换模型后又试了
    几次"。旧日志没有这个字段，解码为空串。

    本事件**不投影进模型上下文**——审计/信号数据不是上下文。
    """

    event_type: ClassVar[str] = "model_attempt"

    attempt: int
    max_attempts: int
    delay_ms: int = 0
    error_kind: str = ""
    status_code: int | None = None
    model: str = ""


@dataclass(frozen=True, kw_only=True)
class ModelDegradedEvent(BaseEvent):
    """重试耗尽后切换到显式配置的备用模型/端点（M5-4）。

    **降级必须留痕**：主模型失败后换了谁、为什么、试了几次——
    少了这条，用户只会看到"回复风格变了"却不知道发生了什么。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "model_degraded"

    from_model: str
    to_model: str
    reason: str
    attempts: int


@dataclass(frozen=True, kw_only=True)
class SandboxDegradedEvent(BaseEvent):
    """生效的拦截级别**低于要求的级别**（M6-2；M7-14 扩展）。

    **降级不是错误**：会话照常进行，但必须留痕。ADR-0007 的代价第三条点名的失败
    模式正是"以为有沙箱其实没有"——横幅说明之外，日志里也要查得到。

    M6-2 起：生效级别是第 1 级（没有操作系统强制）时记一条。
    M7-14 起：**要求**第 3 级隔离环境（``require_isolation=True``）而拿不到时也记一条
    （此时 ``level`` 可以是 2）。默认会话不要求隔离环境，所以"第 3 级未实装"本身
    不记事件——记了就是谎报。

    ``platform`` 是探测时的平台标识，``reason`` 是**人可读**的降级原因
    （"找不到 sandbox-exec" / "自检失败" / "探测抛异常：…"；要求第 3 级时同时写明
    第 3 级为什么没生效与实际生效的是什么），``level`` 是降级后实际生效的拦截级别。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "sandbox_degraded"

    platform: str
    reason: str
    level: int


@dataclass(frozen=True, kw_only=True)
class HookEvent(BaseEvent):
    """一个钩子在一个点上的结论（M6-6）。

    ``outcome`` 是 ``pass`` / ``deny`` / ``error``：钩子自己只返回 ``HookOutcome``，
    ``error`` 由注册表在钩子失效（异常 / 超时 / 返回格式错误）时写入。
    ``kind`` 说明它是观察型还是闸门型——闸门型的 ``deny`` 会拦下这次操作，
    观察型的 ``deny`` 不影响执行（观察型没有拒绝能力）。

    本事件**不投影进模型上下文**：钩子的决策只进日志，恢复 / 分叉不重放钩子。
    """

    event_type: ClassVar[str] = "hook"

    point: HookPoint
    hook: str
    kind: HookKind
    outcome: str
    reason: str = ""
    error: str = ""
    duration_ms: int = 0
    tool_call_id: str = ""


@dataclass(frozen=True, kw_only=True)
class SkillLoadedEvent(BaseEvent):
    """一次技能全文加载（M6-8）。

    ``bytes`` 是全文的**字节**数（字符数会误导——落盘与截断按字节算）；
    ``has_verification`` 装载后恒为真（缺"怎么验证做对了"一节的技能根本装不进来），
    字段留着是为了让日志自解释：读到一条 ``has_verification=false``，
    就说明装载规则被绕过了。

    本事件**不投影进模型上下文**：全文以**工具结果**的形式进上下文，
    因此可被 M4 的标记 / 清扫管理（这是"全文按需加载"相对"注入系统提示"的全部理由）。
    """

    event_type: ClassVar[str] = "skill_loaded"

    name: str
    bytes: int
    has_verification: bool = True


@dataclass(frozen=True, kw_only=True)
class McpServerEvent(BaseEvent):
    """一个 MCP 服务器的连接结果（M6-12）。

    ``ok=False`` 时带 ``error``——连接失败**不是**致命错误：会话照常继续，
    只是那台服务器的工具没注册进来（与沙箱降级同款：如实记录、不静默）。
    ``tools`` 是实际注册进工具表的工具数（收窄之后）。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "mcp_server"

    server: str
    ok: bool
    tools: int = 0
    error: str = ""
    duration_ms: int = 0


@dataclass(frozen=True, kw_only=True)
class McpToolCallEvent(BaseEvent):
    """一次 MCP 工具调用（M6-12）。

    ``ok=False`` 时 ``error`` 写原因、``error_kind`` 标类别——
    与 ``mcp.errors`` 的四个子类对应：``protocol``（协议错）/ ``tool``（工具执行错误）/
    ``timeout``（超时）/ ``crashed``（服务器崩溃）/ ``cancelled``（取消）。

    本事件**不投影进模型上下文**：工具结果本身已经进了（成功是结果、失败是错误结果）。
    """

    event_type: ClassVar[str] = "mcp_tool_call"

    server: str
    tool: str
    ok: bool
    error_kind: str = ""
    error: str = ""
    duration_ms: int = 0


@dataclass(frozen=True, kw_only=True)
class BudgetExhaustedEvent(BaseEvent):
    """预算触顶导致本轮停止（M5-6）。

    **"因为预算停下来了"与"模型自己说完了"必须在日志里分得清**——
    所以记一条独立事件，而不是只改 ``TurnFinishedEvent.finish_reason``。
    ``limit`` 是哪个维度（``max_steps`` / ``max_tokens`` / ``max_cost`` /
    ``consecutive_truncations``），``used`` 与 ``limit_value`` 说明用来对照的数字。
    成本维度按"分"记整数（``max_cost`` 是小数元，乘以 100 取整）以免浮点日志难看。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "budget_exhausted"

    limit: BudgetLimit
    used: int
    limit_value: int


@dataclass(frozen=True, kw_only=True)
class SnapshotEvent(BaseEvent):
    """一次写前快照的记账事件（M5-9 / ADR-0020）。

    **快照是写操作可逆的前提**：只有真的存下了前像，``SideEffectEvent`` 才允许记
    ``reversible=True``。``existed=False`` 表示目标原先不存在（无需前像，撤销即删除）。

    本事件**不投影进模型上下文**——快照目录在宪法层，模型不可读写。
    """

    event_type: ClassVar[str] = "snapshot"

    tool_call_id: str
    path: Path
    ref: str
    existed: bool
    bytes_before: int


@dataclass(frozen=True, kw_only=True)
class UndoEvent(BaseEvent):
    """一次撤销操作的记账事件（M5-10 / ADR-0020）。

    **撤销只追加、不改写历史**（原则 4 / ADR-0008）：它记录"还原了哪些副作用、
    跳过了哪些、涉及哪些路径、为什么"，原日志前缀逐字不变。
    ``restored`` / ``skipped`` 是 ``SideEffectEvent`` 的序号；``skip_reasons`` 与
    ``skipped`` 一一对应，说明每一条为什么跳过（不可逆、被更晚的写遮蔽、文件在写入之后
    被改动过、还原失败……）。没有它，事后看日志只知道"跳过了第 8 条"，不知道原因。
    旧日志没有这个字段，解码为空元组。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "undo"

    restored: tuple[int, ...]
    skipped: tuple[int, ...]
    paths: tuple[Path, ...]
    reason: str
    skip_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.skip_reasons and len(self.skip_reasons) != len(self.skipped):
            raise ValueError(
                "UndoEvent 的 skip_reasons 必须与 skipped 一一对应："
                + f"{len(self.skip_reasons)} 条原因对 {len(self.skipped)} 个序号"
            )


@dataclass(frozen=True, kw_only=True)
class AgentSpawnedEvent(BaseEvent):
    """一个子智能体被派生（M7-3）。

    **记在父的事件流上**还是子的事件流上？——记在**父的日志**里（``agent_id=父``，
    ``parent_id=父的父``，``child_id`` 是派生出的那个节点）。这样"谁派生了谁"从一条
    事件就读得出来，不依赖再扫一遍子智能体的事件。
    子智能体的第一条事件是它自己的 turn/消息，那时它已经存在。

    ``depth`` 是子节点在树里的深度（根为 0）；``max_depth`` 是**生效的**深度上限
    （= 子 spec 的 ``max_depth``），供审计与前端显示。

    「谁记这条事件」：``agent/tree.py`` 的 ``spawn_child``。
    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "agent_spawned"

    child_id: str
    child_name: str = ""
    depth: int = 0
    max_depth: int = 3
    model: str = ""
    #: 派生那一刻子智能体**实际可用**的工具名（显式白名单或保守默认）。``None`` = 旧日志
    #: 没记，恢复时沿用父的。记下它是因为恢复只能从日志重建子规格：不记的话，一个被
    #: 收窄成只读工具的子智能体恢复后会拿回全部工具（M7 审查发现）。
    allowed_tools: tuple[str, ...] | None = None
    #: 派生那一刻子智能体生效的预算（与 ``Budget`` 同口径；成本按"分"记整数）。
    #: ``None`` = 没记 / 没限制，恢复时沿用父的。
    budget_max_steps: int | None = None
    budget_max_tokens: int | None = None
    budget_max_cost_cents: int | None = None


@dataclass(frozen=True, kw_only=True)
class AgentFinishedEvent(BaseEvent):
    """一个子智能体结束（M7-3）。

    ``reason`` 是结束原因（``completed`` / ``cancelled`` / ``error``）。
    记在**子智能体自己的事件流上**（``agent_id=子``，``parent_id=它的父``）——
    结束是它自己的事；父从自己的日志里也能看到"它派生了谁、回了什么"。

    本事件**不投影进模型上下文**。
    """

    event_type: ClassVar[str] = "agent_finished"

    reason: str = "completed"


@dataclass(frozen=True, kw_only=True)
class WorktreeEvent(BaseEvent):
    """工程档（git worktree）写隔离的记账事件（M7-8 / ADR-0024）。

    ``action`` 说明发生了什么：``created``（创建了 worktree）、``degraded``
    （非 Git / 零 commit 自动降级为默认档私有目录并告知父智能体）、``merged``
    （父显式合并成功）、``merge_failed``（合并冲突 / 失败，主工作区未改）、
    ``cleaned``（清理 / 放弃）。
    ``files`` 是合并的路径清单（相对工作区）；``reason`` 是可读说明。

    本事件**不投影进模型上下文**——模型通过工具结果（delegate / merge_worktree）
    知道发生了什么。
    """

    event_type: ClassVar[str] = "worktree"

    action: WorktreeAction
    child_id: str = ""
    path: str = ""
    branch: str = ""
    files: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class ToolRegisteredEvent(BaseEvent):
    """一个自造工具（L2）注册成功（M7-13 / ADR-0026）。

    记在**注册它的智能体**自己的事件流上：``agent_id`` 就是作用域的拥有者——
    该工具只有它与它的后代能用（兄弟节点看不到）。``parameters`` 是注册时交的
    JSON Schema、``command`` 是命令模板，两者原样落账：审计要能回答
    "这个工具当时被注册成什么样"，而不是只看现在的注册表。

    ``tool_count`` 是注册后**该智能体**工具表里的工具数——说明书前缀变长的幅度
    （注册 / 摘除都会打掉一次前缀缓存，原则 4 要求改写要算账）。

    本事件**不投影进模型上下文**：模型通过 ``register_tool`` 的工具结果知道结果。
    """

    event_type: ClassVar[str] = "tool_registered"

    tool_name: str
    description: str
    parameters: dict[str, Any]
    command: str
    tool_count: int = 0


@dataclass(frozen=True, kw_only=True)
class ToolRemovedEvent(BaseEvent):
    """一个自造工具（L2）被摘除（M7-13 / ADR-0026）。

    只在**拥有者自己的 turn 边界**发生（``reason="idle"``：连续 ``idle_turns`` 轮没被
    调用；轮次计数整棵树共享，但别的智能体的轮次不会摘它的工具）。摘除**按对象身份**
    移除（不会误删后代表里同名的别的工具），其余项的相对顺序不变——**不保证被摘的一定
    在尾部**。记在**拥有者**的事件流上，``tool_count`` 是摘除后拥有者工具表里的工具数。

    本事件**不投影进模型上下文**——工具消失会在下一次请求里体现为"工具不在表里"。
    """

    event_type: ClassVar[str] = "tool_removed"

    tool_name: str
    reason: str = "idle"
    idle_turns: int = 0
    tool_count: int = 0


@dataclass(frozen=True, kw_only=True)
class TextDeltaEvent(BaseEvent):
    """前端实时渲染用的文本增量事件（不落持久化日志）。"""

    event_type: ClassVar[str] = "text_delta"
    text: str


@dataclass(frozen=True, kw_only=True)
class ReasoningDeltaEvent(BaseEvent):
    """前端实时渲染用的推理增量事件（不落持久化日志）。"""

    event_type: ClassVar[str] = "reasoning_delta"
    text: str


#: 写入会话日志的持久化事件联合类型（上下文投影与审计的唯一事实来源）。
LogEvent = (
    TurnStartedEvent
    | UserMessageEvent
    | AssistantMessageEvent
    | ToolCallStartedEvent
    | ToolResultEvent
    | HarnessMessageEvent
    | TurnFinishedEvent
    | AgentCancelledEvent
    | ErrorEvent
    | PermissionDecisionEvent
    | ApprovalRequestedEvent
    | ApprovalResolvedEvent
    | SideEffectEvent
    | ContextMarkedEvent
    | CompactionSummaryEvent
    | CompactionPausedEvent
    | SweepRequestedEvent
    | ModelAttemptEvent
    | ModelDegradedEvent
    | SandboxDegradedEvent
    | HookEvent
    | SkillLoadedEvent
    | McpServerEvent
    | McpToolCallEvent
    | BudgetExhaustedEvent
    | SnapshotEvent
    | UndoEvent
    | AgentSpawnedEvent
    | AgentFinishedEvent
    | WorktreeEvent
    | ToolRegisteredEvent
    | ToolRemovedEvent
)

#: 核心发往前端的全部事件联合类型（持久化事件 + 流式增量事件）。
AgentEvent = LogEvent | TextDeltaEvent | ReasoningDeltaEvent


def _serialize(value: Any) -> Any:
    """递归把 dataclass、Path、tuple 等转为可直接 ``json.dumps`` 的对象。"""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, TextBlock):
        return {"type": "text", "text": value.text}
    if isinstance(value, ReasoningBlock):
        result: dict[str, Any] = {"type": "reasoning", "text": value.text}
        if value.opaque is not None:
            result["opaque"] = value.opaque
        return result
    if isinstance(value, ToolCallBlock):
        return {
            "type": "tool_call",
            "id": value.id,
            "name": value.name,
            "arguments_raw": value.arguments_raw,
        }
    if isinstance(value, ToolResultBlock):
        result = {
            "type": "tool_result",
            "tool_call_id": value.tool_call_id,
            "content": value.content,
            "is_error": value.is_error,
        }
        if value.metadata is not None:
            # metadata 里可能有 Path / tuple，必须走带类型标签的编码（ADR-0008）。
            result["metadata"] = encode_metadata(value.metadata)
        return result
    if isinstance(value, BaseEvent):
        return value.to_dict()
    if hasattr(value, "__dataclass_fields__"):
        return {item.name: _serialize(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_serialize(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _serialize(v) for k, v in value.items()}
    return value


def snapshot_to_dict(snapshot: AgentSnapshot) -> dict[str, Any]:
    """把 ``AgentSnapshot`` 转为自描述 JSON 兼容字典。"""
    return {"type": "agent_snapshot", **_serialize(snapshot)}


# --------------------------------------------------------------------------- #
# 事件编解码（ADR-0008 / ADR-0017）
# --------------------------------------------------------------------------- #

#: 会话日志格式版本号（写进日志首行）。格式变了就 +1，旧日志据此拒绝或迁移。
LOG_FORMAT_VERSION = 1

#: metadata 类型标签的键名。固定前缀，避免与真实数据撞名。
METADATA_TYPE_KEY = "__type__"


def encode_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """把 metadata 编码成 JSON 兼容字典，**保留 Path 与 tuple 的类型信息**。

    只对 ``metadata`` 打标签：工具结果里的普通字符串/数字不需要，
    否则日志会膨胀且难读（见 ADR-0008）。

    标签形式固定为 ``{"__type__": "path", "value": "..."}`` /
    ``{"__type__": "tuple", "value": [...]}``，递归处理嵌套的 dict / list / tuple。
    """
    encoded: dict[str, Any] = {}
    for key, value in metadata.items():
        encoded[str(key)] = _encode_metadata_value(value)
    return encoded


def _encode_metadata_value(value: Any) -> Any:
    if isinstance(value, Path):
        return {METADATA_TYPE_KEY: "path", "value": str(value)}
    if isinstance(value, tuple):
        return {
            METADATA_TYPE_KEY: "tuple",
            "value": [_encode_metadata_value(item) for item in value],
        }
    if isinstance(value, list):
        return [_encode_metadata_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _encode_metadata_value(v) for k, v in value.items()}
    if isinstance(value, BaseEvent):
        return value.to_dict()
    if hasattr(value, "__dataclass_fields__"):
        return {
            item.name: _encode_metadata_value(getattr(value, item.name))
            for item in fields(value)
        }
    return value


def decode_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    """把编码后的 metadata 还原，**恢复 Path 与 tuple 的真实类型**。

    Raises:
        ValueError: 遇到不认识的 ``__type__`` 标签——宁可报错也不猜，
            猜错会让恢复后的会话带着变形的元数据继续跑。
    """
    decoded: dict[str, Any] = {}
    for key, value in raw.items():
        decoded[str(key)] = _decode_metadata_value(value)
    return decoded


def _decode_metadata_value(value: Any) -> Any:
    if isinstance(value, dict):
        tag = value.get(METADATA_TYPE_KEY)
        if tag is None:
            return {str(k): _decode_metadata_value(v) for k, v in value.items()}
        if tag == "path":
            extra = set(value) - {METADATA_TYPE_KEY, "value"}
            if extra:
                raise ValueError(
                    f"metadata 的 path 标签出现未定义字段：{'、'.join(sorted(extra))}"
                )
            raw_path = value.get("value")
            if not isinstance(raw_path, str):
                raise ValueError(
                    f"metadata 的 path 标签必须带 str 类型的 value，实际为 {type(raw_path).__name__}"
                )
            return Path(raw_path)
        if tag == "tuple":
            extra = set(value) - {METADATA_TYPE_KEY, "value"}
            if extra:
                raise ValueError(
                    f"metadata 的 tuple 标签出现未定义字段：{'、'.join(sorted(extra))}"
                )
            if "value" not in value:
                raise ValueError("metadata 的 tuple 标签缺少必填字段 'value'")
            inner = value["value"]
            if not isinstance(inner, list):
                raise ValueError(
                    f"metadata 的 tuple 标签必须带 list 类型的 value，实际为 {type(inner).__name__}"
                )
            return tuple(_decode_metadata_value(item) for item in inner)
        raise ValueError(f"metadata 出现不认识的类型标签 {tag!r}（可能是日志格式版本不匹配）")
    if isinstance(value, list):
        return [_decode_metadata_value(item) for item in value]
    return value


#: 事件类型 → 事件类。只包含**持久化**事件（``LogEvent`` 的全部成员）；
#: 流式增量事件（``text_delta`` / ``reasoning_delta``）刻意不在其中——
#: 它们描述传输过程而非发生过什么，写进日志会让恢复重建出碎片消息。
EVENT_REGISTRY: dict[str, type[LogEvent]] = {
    cls.event_type: cls
    for cls in (
        TurnStartedEvent,
        UserMessageEvent,
        AssistantMessageEvent,
        ToolCallStartedEvent,
        ToolResultEvent,
        HarnessMessageEvent,
        TurnFinishedEvent,
        AgentCancelledEvent,
        ErrorEvent,
        PermissionDecisionEvent,
        ApprovalRequestedEvent,
        ApprovalResolvedEvent,
        SideEffectEvent,
        ContextMarkedEvent,
        CompactionSummaryEvent,
        CompactionPausedEvent,
        SweepRequestedEvent,
        ModelAttemptEvent,
        ModelDegradedEvent,
        SandboxDegradedEvent,
        HookEvent,
        SkillLoadedEvent,
        McpServerEvent,
        McpToolCallEvent,
        BudgetExhaustedEvent,
        SnapshotEvent,
        UndoEvent,
        AgentSpawnedEvent,
        AgentFinishedEvent,
        WorktreeEvent,
        ToolRegisteredEvent,
        ToolRemovedEvent,
    )
}


def event_from_dict(row: Any) -> LogEvent:
    """把 ``to_dict()`` 的产物还原成事件对象（与 ``to_dict`` 严格互逆）。

    入参声明为 ``Any``：落盘读回的行来自外部数据，类型不可信，
    必须在函数内自检并给出可读错误，而不是让调用方先做 ``cast``。
    返回类型是 ``LogEvent`` 而非 ``BaseEvent``：只注册了持久化事件，
    流式增量事件在入口就被拒绝，所以返回值必然属于 ``LogEvent``。

    Raises:
        ValueError: 行不是对象、缺 ``type``、``type`` 未注册（未知事件或流式增量事件）、
            缺少必填字段、或出现未定义的多余字段。错误信息一律带上类型名或字段名，
            绝不抛出裸 ``KeyError``——恢复路径需要可读的问题描述。
    """
    if not isinstance(row, dict):
        raise ValueError(f"事件行必须是 JSON 对象，实际为 {type(row).__name__}")

    raw_type = row.get("type")
    if not isinstance(raw_type, str) or not raw_type:
        raise ValueError(f"事件行缺少字符串字段 'type'：{row!r:.120}")
    cls = EVENT_REGISTRY.get(raw_type)
    if cls is None:
        known = "、".join(sorted(EVENT_REGISTRY))
        raise ValueError(f"事件类型 {raw_type!r} 未注册（不是可持久化事件）；已注册：{known}")

    common = _common_event_fields(row, raw_type)
    # type 是判别标签而非事件字段：必须与公共头一起排除，否则会被误判成多余字段。
    reserved = {*common, "type"}
    payload = {key: value for key, value in row.items() if key not in reserved}
    kwargs: dict[str, Any] = dict(common)

    if cls in (UserMessageEvent, HarnessMessageEvent):
        kwargs["message"] = _message_from_dict(_require(row, "message", raw_type), raw_type)
    elif cls is AssistantMessageEvent:
        kwargs["message"] = _message_from_dict(_require(row, "message", raw_type), raw_type)
        kwargs["finish_reason"] = _require_str(row, "finish_reason", raw_type)
        kwargs["usage"] = _usage_from_dict(row.get("usage"), raw_type)
    elif cls is TurnStartedEvent:
        kwargs["turn_id"] = _require_str(row, "turn_id", raw_type)
    elif cls is TurnFinishedEvent:
        kwargs["turn_id"] = _require_str(row, "turn_id", raw_type)
        kwargs["finish_reason"] = _require_str(row, "finish_reason", raw_type)
        kwargs["usage"] = _usage_from_dict(row.get("usage"), raw_type)
    elif cls is ToolCallStartedEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["name"] = _require_str(row, "name", raw_type)
        kwargs["arguments_raw"] = _require_str(row, "arguments_raw", raw_type)
    elif cls is ToolResultEvent:
        kwargs["name"] = _require_str(row, "name", raw_type)
        kwargs["result"] = _tool_result_from_dict(_require(row, "result", raw_type), raw_type)
        duration = row.get("duration_ms", 0)
        if not isinstance(duration, int) or isinstance(duration, bool):
            raise ValueError(f"事件 {raw_type!r} 的字段 'duration_ms' 必须是整数，实际为 {duration!r}")
        kwargs["duration_ms"] = duration
    elif cls is AgentCancelledEvent:
        kwargs["reason"] = _require_str(row, "reason", raw_type)
    elif cls is ErrorEvent:
        kwargs["code"] = _require_str(row, "code", raw_type)
        kwargs["message"] = _require_str(row, "message", raw_type)
    elif cls is PermissionDecisionEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["action"] = _require_choice(
            row, "action", raw_type, ("read", "write", "exec", "network", "unknown")
        )
        kwargs["verdict"] = _require_choice(
            row, "verdict", raw_type, ("allow", "deny", "ask", "error")
        )
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        kwargs["targets"] = _require_str_tuple(row, "targets", raw_type)
        approver = row.get("approver")
        if approver is not None and not isinstance(approver, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'approver' 必须是字符串或 null，实际为 {type(approver).__name__}"
            )
        kwargs["approver"] = approver
        kwargs["decide_ms"] = _optional_int(row, "decide_ms", raw_type, 0)
        kwargs["approve_ms"] = _optional_int(row, "approve_ms", raw_type, 0)
    elif cls is ApprovalRequestedEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["action"] = _require_choice(
            row, "action", raw_type, ("read", "write", "exec", "network", "unknown")
        )
        kwargs["targets"] = _require_str_tuple(row, "targets", raw_type)
        kwargs["reason"] = _optional_str(row, "reason", raw_type, "")
    elif cls is ApprovalResolvedEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["approved"] = _require_bool(row, "approved", raw_type)
        kwargs["targets"] = _require_str_tuple(row, "targets", raw_type)
        kwargs["approver"] = _optional_str(row, "approver", raw_type, "")
    elif cls is SideEffectEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["kind"] = _require_choice(
            row, "kind", raw_type, ("file_write", "file_edit", "process_spawn")
        )
        kwargs["target"] = _require_str(row, "target", raw_type)
        reversible = row.get("reversible", False)
        if not isinstance(reversible, bool):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'reversible' 必须是布尔值，实际为 {type(reversible).__name__}"
            )
        kwargs["reversible"] = reversible
        snapshot_ref = row.get("snapshot_ref")
        if snapshot_ref is not None and not isinstance(snapshot_ref, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'snapshot_ref' 必须是字符串或 null，"
                + f"实际为 {type(snapshot_ref).__name__}"
            )
        kwargs["snapshot_ref"] = snapshot_ref
        sha256_after = row.get("sha256_after", "")
        if not isinstance(sha256_after, str) or (
            sha256_after and not _is_sha256_hex(sha256_after)
        ):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'sha256_after' 必须是 64 位小写十六进制或空串，"
                + f"实际为 {sha256_after!r}"
            )
        kwargs["sha256_after"] = sha256_after
    elif cls is ContextMarkedEvent:
        kwargs["target_seq"] = _require_int(row, "target_seq", raw_type)
        kwargs["kind"] = _require_choice(
            row, "kind", raw_type,
            ("superseded", "stale", "duplicate", "similar", "explicit"),
        )
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        kwargs["paths"] = _require_path_tuple(row, "paths", raw_type)
        kwargs["source"] = _require_choice(row, "source", raw_type, ("rule", "model"))
    elif cls is CompactionSummaryEvent:
        kwargs["swept_seqs"] = _require_int_tuple(row, "swept_seqs", raw_type)
        kwargs["kept_seqs"] = _require_int_tuple(row, "kept_seqs", raw_type, allow_missing=True)
        kwargs["paths"] = _require_path_tuple(row, "paths", raw_type, allow_missing=True)
        kwargs["reason"] = row.get("reason", "")
        reason = kwargs["reason"]
        if not isinstance(reason, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'reason' 必须是字符串，实际为 {type(reason).__name__}"
            )
        kwargs["saved_tokens_estimate"] = _optional_int(
            row, "saved_tokens_estimate", raw_type, 0
        )
    elif cls is CompactionPausedEvent:
        kwargs["summary_seq"] = _require_int(row, "summary_seq", raw_type)
        kwargs["paths"] = _require_path_tuple(row, "paths", raw_type)
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        kwargs["until_turn"] = _require_int(row, "until_turn", raw_type)
    elif cls is SweepRequestedEvent:
        kwargs["requested_seqs"] = _require_int_tuple(row, "requested_seqs", raw_type)
        reason = row.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'reason' 必须是字符串，实际为 {type(reason).__name__}"
            )
        kwargs["reason"] = reason
    elif cls is ModelAttemptEvent:
        kwargs["attempt"] = _require_int(row, "attempt", raw_type)
        kwargs["max_attempts"] = _require_int(row, "max_attempts", raw_type)
        kwargs["delay_ms"] = _optional_int(row, "delay_ms", raw_type, 0)
        kwargs["error_kind"] = _optional_str(row, "error_kind", raw_type, "")
        status_code = row.get("status_code")
        if status_code is not None and (
            not isinstance(status_code, int) or isinstance(status_code, bool)
        ):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'status_code' 必须是整数或 null，"
                + f"实际为 {status_code!r}"
            )
        kwargs["status_code"] = status_code
        kwargs["model"] = _optional_str(row, "model", raw_type, "")
    elif cls is ModelDegradedEvent:
        kwargs["from_model"] = _require_str(row, "from_model", raw_type)
        kwargs["to_model"] = _require_str(row, "to_model", raw_type)
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        kwargs["attempts"] = _require_int(row, "attempts", raw_type)
    elif cls is SandboxDegradedEvent:
        kwargs["platform"] = _require_str(row, "platform", raw_type)
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        kwargs["level"] = _require_int(row, "level", raw_type)
    elif cls is HookEvent:
        kwargs["point"] = _require_choice(
            row, "point", raw_type, ("before_request", "permission", "after_turn")
        )
        kwargs["hook"] = _require_str(row, "hook", raw_type)
        kwargs["kind"] = _require_choice(row, "kind", raw_type, ("observer", "gate"))
        kwargs["outcome"] = _require_choice(row, "outcome", raw_type, ("pass", "deny", "error"))
        kwargs["reason"] = _optional_str(row, "reason", raw_type, "")
        kwargs["error"] = _optional_str(row, "error", raw_type, "")
        kwargs["duration_ms"] = _require_int(row, "duration_ms", raw_type)
        kwargs["tool_call_id"] = _optional_str(row, "tool_call_id", raw_type, "")
    elif cls is SkillLoadedEvent:
        kwargs["name"] = _require_str(row, "name", raw_type)
        kwargs["bytes"] = _require_int(row, "bytes", raw_type)
        kwargs["has_verification"] = _require_bool(row, "has_verification", raw_type)
    elif cls is McpServerEvent:
        kwargs["server"] = _require_str(row, "server", raw_type)
        kwargs["ok"] = _require_bool(row, "ok", raw_type)
        kwargs["tools"] = _optional_int(row, "tools", raw_type, 0)
        kwargs["error"] = _optional_str(row, "error", raw_type, "")
        kwargs["duration_ms"] = _optional_int(row, "duration_ms", raw_type, 0)
    elif cls is McpToolCallEvent:
        kwargs["server"] = _require_str(row, "server", raw_type)
        kwargs["tool"] = _require_str(row, "tool", raw_type)
        kwargs["ok"] = _require_bool(row, "ok", raw_type)
        kwargs["error_kind"] = _optional_str(row, "error_kind", raw_type, "")
        kwargs["error"] = _optional_str(row, "error", raw_type, "")
        kwargs["duration_ms"] = _optional_int(row, "duration_ms", raw_type, 0)
    elif cls is BudgetExhaustedEvent:
        kwargs["limit"] = _require_choice(
            row,
            "limit",
            raw_type,
            (
                "max_steps",
                "max_tokens",
                "max_cost",
                "consecutive_truncations",
                "tree_max_tokens",
                "tree_max_cost",
            ),
        )
        kwargs["used"] = _require_int(row, "used", raw_type)
        kwargs["limit_value"] = _require_int(row, "limit_value", raw_type)
    elif cls is SnapshotEvent:
        kwargs["tool_call_id"] = _require_str(row, "tool_call_id", raw_type)
        kwargs["path"] = _require_path(row, "path", raw_type)
        kwargs["ref"] = _require_str(row, "ref", raw_type)
        kwargs["existed"] = _require_bool(row, "existed", raw_type)
        kwargs["bytes_before"] = _require_int(row, "bytes_before", raw_type)
    elif cls is UndoEvent:
        kwargs["restored"] = _require_int_tuple(row, "restored", raw_type)
        kwargs["skipped"] = _require_int_tuple(row, "skipped", raw_type)
        kwargs["paths"] = _require_path_tuple(row, "paths", raw_type)
        kwargs["reason"] = _require_str(row, "reason", raw_type)
        if "skip_reasons" in row:
            kwargs["skip_reasons"] = _require_str_tuple(row, "skip_reasons", raw_type)

    elif cls is AgentSpawnedEvent:
        kwargs["child_id"] = _require_str(row, "child_id", raw_type)
        if not kwargs["child_id"] or not kwargs.get("agent_id"):
            raise ValueError(f"事件 {raw_type!r} 的 agent_id / child_id 不能为空字符串")
        kwargs["child_name"] = _optional_str(row, "child_name", raw_type, "")
        kwargs["depth"] = _optional_int(row, "depth", raw_type, 0)
        kwargs["max_depth"] = _optional_int(row, "max_depth", raw_type, 3)
        kwargs["model"] = _optional_str(row, "model", raw_type, "")
        if row.get("allowed_tools") is not None:
            kwargs["allowed_tools"] = _require_str_tuple(row, "allowed_tools", raw_type)
        for key in ("budget_max_steps", "budget_max_tokens", "budget_max_cost_cents"):
            value = row.get(key)
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError(f"{raw_type}：{key} 必须是整数")
                kwargs[key] = value
    elif cls is AgentFinishedEvent:
        kwargs["reason"] = _require_choice(
            row, "reason", raw_type, ("completed", "cancelled", "error")
        ) if "reason" in row else "completed"
    elif cls is WorktreeEvent:
        kwargs["action"] = _require_choice(
            row,
            "action",
            raw_type,
            ("created", "degraded", "merged", "merge_failed", "cleaned"),
        )
        kwargs["child_id"] = _optional_str(row, "child_id", raw_type, "")
        kwargs["path"] = _optional_str(row, "path", raw_type, "")
        kwargs["branch"] = _optional_str(row, "branch", raw_type, "")
        kwargs["files"] = _require_str_tuple(row, "files", raw_type) if "files" in row else ()
        kwargs["reason"] = _optional_str(row, "reason", raw_type, "")
    elif cls is ToolRegisteredEvent:
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["description"] = _require_str(row, "description", raw_type)
        parameters = row.get("parameters")
        if not isinstance(parameters, dict):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 'parameters' 必须是 JSON 对象，"
                + f"实际为 {type(parameters).__name__}"
            )
        kwargs["parameters"] = parameters
        kwargs["command"] = _require_str(row, "command", raw_type)
        kwargs["tool_count"] = _optional_int(row, "tool_count", raw_type, 0)
    elif cls is ToolRemovedEvent:
        kwargs["tool_name"] = _require_str(row, "tool_name", raw_type)
        kwargs["reason"] = _optional_str(row, "reason", raw_type, "idle")
        kwargs["idle_turns"] = _optional_int(row, "idle_turns", raw_type, 0)
        kwargs["tool_count"] = _optional_int(row, "tool_count", raw_type, 0)

    # 未知的多余字段直接报错：日志格式是严格契约，悄悄丢弃等于伪造历史。
    known_fields = {item.name for item in fields(cls)}
    unexpected = set(payload) - known_fields
    if unexpected:
        raise ValueError(
            f"事件 {raw_type!r} 出现未定义的字段：{'、'.join(sorted(unexpected))}"
            + f"（可能是日志格式版本不匹配，当前版本 {LOG_FORMAT_VERSION}）"
        )

    return cls(**kwargs)


def _common_event_fields(row: dict[str, Any], raw_type: str) -> dict[str, Any]:
    agent_id = _require_str(row, "agent_id", raw_type)
    parent_id = row.get("parent_id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 'parent_id' 必须是字符串或 null，实际为 {parent_id!r}"
        )
    seq = row.get("seq", 0)
    if not isinstance(seq, int) or isinstance(seq, bool):
        raise ValueError(f"事件 {raw_type!r} 的字段 'seq' 必须是整数，实际为 {seq!r}")
    ts = row.get("ts")
    if ts is None:
        ts = utc_now()
    elif not isinstance(ts, str):
        raise ValueError(f"事件 {raw_type!r} 的字段 'ts' 必须是字符串，实际为 {ts!r}")
    return {"agent_id": agent_id, "parent_id": parent_id, "seq": seq, "ts": ts}


def _require(row: dict[str, Any], name: str, raw_type: str) -> Any:
    if name not in row:
        raise ValueError(f"事件 {raw_type!r} 缺少必填字段 {name!r}")
    return row[name]


def _is_sha256_hex(value: str) -> bool:
    """是否是 SHA-256 的十六进制形式（64 位小写）。"""
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _require_str(row: dict[str, Any], name: str, where: str) -> str:
    """取出必填字符串字段。``where`` 是错误信息里的位置描述（事件类型名或内容块位置）。"""
    if name not in row:
        raise ValueError(f"{where} 缺少必填字段 {name!r}")
    value = row[name]
    if not isinstance(value, str):
        raise ValueError(
            f"{where} 的字段 {name!r} 必须是字符串，实际为 {type(value).__name__}"
        )
    return value


def _require_choice(
    row: dict[str, Any], name: str, raw_type: str, allowed: tuple[str, ...]
) -> str:
    """取出必填的枚举字段。取值不在允许列表里就报错——**不猜、不回落默认值**。

    判定结论尤其不能猜：把一个不认识的 ``verdict`` 悄悄当成 ``allow``，
    就等于给失效的判定开了一扇后门。
    """
    value = _require_str(row, name, raw_type)
    if value not in allowed:
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 取值 {value!r} 不在允许列表中：{'、'.join(allowed)}"
        )
    return value


def _require_str_tuple(row: dict[str, Any], name: str, raw_type: str) -> tuple[str, ...]:
    """取出必填的字符串元组字段。

    **顶层字段没有 metadata 那样的 ``__type__`` 标签**：``to_dict()`` 会把 ``tuple``
    序列化成 JSON 数组，读回必须在这里显式还原成 ``tuple``——
    否则往返后 ``targets`` 变成 ``list``，相等断言立刻失败，
    而"批准的具体值"也会从不可变变成可变。
    """
    value = _require(row, name, raw_type)
    if not isinstance(value, list):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是字符串数组，实际为 {type(value).__name__}"
        )
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 {name}[{index}] 必须是字符串，实际为 {type(item).__name__}"
            )
        items.append(item)
    return tuple(items)


def _require_path(row: dict[str, Any], name: str, raw_type: str) -> Path:
    """取出必填路径字段，还原成 ``Path``（顶层字段没有 ``__type__`` 标签）。"""
    value = _require_str(row, name, raw_type)
    return Path(value)


def _require_bool(row: dict[str, Any], name: str, raw_type: str) -> bool:
    """取出必填布尔字段；非布尔值报错，不猜。"""
    value = _require(row, name, raw_type)
    if not isinstance(value, bool):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是布尔值，实际为 {type(value).__name__}"
        )
    return value


def _require_path_tuple(
    row: dict[str, Any], name: str, raw_type: str, *, allow_missing: bool = False
) -> tuple[Path, ...]:
    """取出路径元组字段，**还原成 ``tuple[Path, ...]``**。

    顶层字段没有 ``metadata`` 那样的 ``__type__`` 标签：``to_dict()`` 会把 ``Path``
    序列化成字符串、把 ``tuple`` 序列化成数组，读回必须在这里显式还原——
    活锁检测要跨平台比较路径（Windows 大小写不敏感、POSIX 敏感），
    字符串比较会出错。
    """
    if name not in row:
        if allow_missing:
            return ()
        raise ValueError(f"事件 {raw_type!r} 缺少必填字段 {name!r}")
    value = row[name]
    if not isinstance(value, list):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是数组，实际为 {type(value).__name__}"
        )
    items: list[Path] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 {name}[{index}] 必须是字符串路径，"
                + f"实际为 {type(item).__name__}"
            )
        items.append(Path(item))
    return tuple(items)


def _require_int(row: dict[str, Any], name: str, raw_type: str) -> int:
    """取出必填整数字段。``bool`` 不算整数（``isinstance(True, int)`` 为真）。"""
    value = _require(row, name, raw_type)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是整数，实际为 {value!r}"
        )
    return value


def _require_int_tuple(
    row: dict[str, Any], name: str, raw_type: str, *, allow_missing: bool = False
) -> tuple[int, ...]:
    """取出整数元组字段（还原成 ``tuple``）。"""
    if name not in row:
        if allow_missing:
            return ()
        raise ValueError(f"事件 {raw_type!r} 缺少必填字段 {name!r}")
    value = row[name]
    if not isinstance(value, list):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是整数数组，实际为 {type(value).__name__}"
        )
    items: list[int] = []
    for index, item in enumerate(value):
        if not isinstance(item, int) or isinstance(item, bool):
            raise ValueError(
                f"事件 {raw_type!r} 的字段 {name}[{index}] 必须是整数，实际为 {item!r}"
            )
        items.append(item)
    return tuple(items)


def _optional_str(row: dict[str, Any], name: str, raw_type: str, default: str) -> str:
    """取出可选字符串字段（缺省时用 ``default``）。"""
    value = row.get(name, default)
    if not isinstance(value, str):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是字符串，实际为 {type(value).__name__}"
        )
    return value


def _optional_int(row: dict[str, Any], name: str, raw_type: str, default: int) -> int:
    """取出可选整数字段（缺省时用 ``default``）。``bool`` 不算整数。"""
    value = row.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(
            f"事件 {raw_type!r} 的字段 {name!r} 必须是整数，实际为 {value!r}"
        )
    return value


def _usage_from_dict(raw: Any, raw_type: str) -> Usage:
    if raw is None:
        return Usage()
    if not isinstance(raw, dict):
        raise ValueError(f"事件 {raw_type!r} 的字段 'usage' 必须是对象，实际为 {type(raw).__name__}")
    values: dict[str, int] = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "cache_creation_tokens"):
        value = raw.get(name, 0)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(
                f"事件 {raw_type!r} 的 usage.{name} 必须是整数，实际为 {value!r}"
            )
        values[name] = value
    return Usage(**values)


def _message_from_dict(raw: Any, raw_type: str) -> Message:
    if not isinstance(raw, dict):
        raise ValueError(f"事件 {raw_type!r} 的字段 'message' 必须是对象，实际为 {type(raw).__name__}")
    role = _require_str(raw, "role", f"{raw_type}.message")
    if role not in ("system", "user", "assistant", "tool", "harness"):
        raise ValueError(f"消息角色 {role!r} 不认识")
    content = raw.get("content")
    if not isinstance(content, list):
        raise ValueError(
            f"消息 {raw_type}.message 的 'content' 必须是内容块数组，实际为 {type(content).__name__}"
        )
    return Message(role=role, content=tuple(_block_from_dict(block, role) for block in content))


def _block_from_dict(raw: Any, role: str) -> ContentBlock:
    """还原一个内容块。**严格契约**：缺字段、类型不对、多余字段一律报错。

    静默把缺失字段补成空串是恢复路径的隐患——损坏的块会被读成空文本或空
    ``tool_call_id``，模型照常接收，而日志校验完全发现不了。
    """
    if not isinstance(raw, dict):
        raise ValueError(f"内容块必须是对象，实际为 {type(raw).__name__}")
    kind = raw.get("type")
    where = f"消息（角色 {role!r}）的内容块 {kind!r}"

    if kind == "text":
        _reject_unexpected_fields(raw, {"type", "text"}, where)
        return TextBlock(text=_require_str(raw, "text", where))

    if kind == "reasoning":
        _reject_unexpected_fields(raw, {"type", "text", "opaque"}, where)
        opaque = raw.get("opaque")
        if opaque is not None and not isinstance(opaque, str):
            raise ValueError(f"{where} 的 'opaque' 必须是字符串或缺省，实际为 {type(opaque).__name__}")
        return ReasoningBlock(text=_require_str(raw, "text", where), opaque=opaque)

    if kind == "tool_call":
        _reject_unexpected_fields(raw, {"type", "id", "name", "arguments_raw"}, where)
        return ToolCallBlock(
            id=_require_str(raw, "id", where),
            name=_require_str(raw, "name", where),
            arguments_raw=_require_str(raw, "arguments_raw", where),
        )

    if kind == "tool_result":
        _reject_unexpected_fields(
            raw, {"type", "tool_call_id", "content", "is_error", "metadata"}, where
        )
        return _tool_result_from_dict(raw, where)

    raise ValueError(f"内容块类型 {kind!r} 不认识（消息角色 {role!r}）")


def _reject_unexpected_fields(raw: dict[str, Any], allowed: set[str], where: str) -> None:
    unexpected = set(raw) - allowed
    if unexpected:
        raise ValueError(
            f"{where} 出现未定义的字段：{'、'.join(sorted(unexpected))}"
            + f"（可能是日志格式版本不匹配，当前版本 {LOG_FORMAT_VERSION}）"
        )


def _tool_result_from_dict(raw: Any, where: str) -> ToolResultBlock:
    """还原工具结果块。**严格契约**：与事件层同样严格，不静默补默认值。"""
    if not isinstance(raw, dict):
        raise ValueError(f"{where} 的工具结果必须是对象，实际为 {type(raw).__name__}")

    is_error = raw.get("is_error", False)
    if not isinstance(is_error, bool):
        raise ValueError(
            f"{where} 的 'is_error' 必须是布尔值，实际为 {type(is_error).__name__}"
        )

    metadata = raw.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError(
            f"{where} 的 'metadata' 必须是对象或 null，实际为 {type(metadata).__name__}"
        )

    return ToolResultBlock(
        tool_call_id=_require_str(raw, "tool_call_id", where),
        content=_require_str(raw, "content", where),
        is_error=is_error,
        metadata=decode_metadata(metadata) if isinstance(metadata, dict) else None,
    )
