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
  ``AgentHandle`` 放在 ``agent/`` 层，避免底层词汇表反向依赖上层接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Literal

__all__ = [
    "Role",
    "SandboxMode",
    "WriteIsolation",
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
    "ModelRequest",
    "TextDelta",
    "ReasoningDelta",
    "ToolCallDelta",
    "MessageDone",
    "ModelStreamEvent",
    "Boundary",
    "Budget",
    "AgentSpec",
    "AgentSnapshot",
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
    "TextDeltaEvent",
    "ReasoningDeltaEvent",
    "LogEvent",
    "AgentEvent",
    "snapshot_to_dict",
]

Role = Literal["system", "user", "assistant", "tool", "harness"]
SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
WriteIsolation = Literal["private-dir", "git-worktree"]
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
    """一个智能体的能力边界声明。"""

    workspace: Path
    mode: SandboxMode = "workspace-write"
    write_isolation: WriteIsolation = "private-dir"
    allowed_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Budget:
    """一个智能体的执行预算上限。"""

    max_steps: int = 30
    max_tokens: int | None = None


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
    """智能体当前运行状态快照（ADR-0011 要求 3：供前端启动或重连时拿到全貌）。"""

    agent_id: str
    parent_id: str | None
    name: str
    status: AgentStatus
    step: int
    usage: Usage
    active_tool_calls: tuple[str, ...] = ()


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
            result["metadata"] = _serialize(value.metadata)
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
