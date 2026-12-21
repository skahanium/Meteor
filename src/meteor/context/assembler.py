"""确定性上下文装配器：从会话日志投影出模型请求（ADR-0002 / ADR-0008 / 原则 4）。

关键纪律：

* **确定性**：同一份日志、智能体规格与工具清单，投影两次必须得到逐字段完全相同的
  ``ModelRequest``，保证前缀稳定以命中前缀缓存；
* **只追加，不改写**：历史消息按日志顺序线性投影；
* **DeepSeek 推理块规则**（ADR-0002）：同一 turn 内多步工具调用之间保留
  ``ReasoningBlock``，跨 turn（早于最近一条 ``UserMessageEvent``）默认剥离推理块，
  兼顾推理连续性与 token 成本；
* **边界内信任**（ADR-0006）：默认系统提示只声明身份、工作区与基础原语习惯，
  不强加预设工作流或计划模式。
"""

from __future__ import annotations

from typing import Protocol

from meteor.context.log import EventLog
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    HarnessMessageEvent,
    LogEvent,
    Message,
    ModelRequest,
    SystemSection,
    ToolResultEvent,
    ToolSpec,
    UserMessageEvent,
)

__all__ = ["DEFAULT_IDENTITY_PROMPT", "ContextAssembler", "DefaultContextAssembler"]

DEFAULT_IDENTITY_PROMPT = (
    "你是 Meteor，一个运行在用户本机工作区里的智能体。\n"
    "工具使用习惯：常规读取代码或文档请优先使用 read_file；"
    "运行测试、搜索、命令或自造脚本请使用 bash。"
)


class ContextAssembler(Protocol):
    """日志 → 模型请求的投影接口（解耦地图 #5）。"""

    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest: ...


class DefaultContextAssembler:
    """标准上下文投影器。"""

    def __init__(
        self,
        *,
        base_prompt: str = DEFAULT_IDENTITY_PROMPT,
        strip_past_turn_reasoning: bool = True,
    ) -> None:
        self._base_prompt = base_prompt
        self._strip_past_turn_reasoning = strip_past_turn_reasoning

    def assemble(
        self,
        log: EventLog,
        agent_id: str,
        spec: AgentSpec,
        tools: tuple[ToolSpec, ...],
    ) -> ModelRequest:
        events = log.events_for(agent_id)
        system = _build_system_sections(self._base_prompt, spec)
        messages = _project_messages(
            events,
            strip_past_turn_reasoning=self._strip_past_turn_reasoning,
        )
        return ModelRequest(
            system=system,
            messages=messages,
            tools=tools,
            model=spec.model,
            cache_key=agent_id,
        )


def _build_system_sections(base_prompt: str, spec: AgentSpec) -> tuple[SystemSection, ...]:
    sections: list[SystemSection] = []
    if base_prompt:
        sections.append(SystemSection(name="identity", content=base_prompt))
    sections.append(
        SystemSection(
            name="environment",
            content=f"工作区目录：{spec.boundary.workspace}",
        )
    )
    sections.extend(spec.system_sections)
    return tuple(sections)


def _project_messages(
    events: tuple[LogEvent, ...],
    *,
    strip_past_turn_reasoning: bool,
) -> tuple[Message, ...]:
    # 最近一条用户输入划定"当前 turn"的起点：
    # 之前的助手消息属于已完成的旧 turn，按 DeepSeek 规则默认剥离推理块。
    last_user_idx = -1
    for index, event in enumerate(events):
        if isinstance(event, UserMessageEvent):
            last_user_idx = index

    messages: list[Message] = []
    for index, event in enumerate(events):
        if isinstance(event, UserMessageEvent):
            messages.append(event.message)
        elif isinstance(event, AssistantMessageEvent):
            msg = event.message
            if strip_past_turn_reasoning and index < last_user_idx:
                msg = msg.without_reasoning()
            messages.append(msg)
        elif isinstance(event, ToolResultEvent):
            r = event.result
            messages.append(
                Message.tool_result(
                    r.tool_call_id,
                    r.content,
                    is_error=r.is_error,
                    metadata=r.metadata,
                )
            )
        elif isinstance(event, HarnessMessageEvent):
            messages.append(event.message)
    return tuple(messages)
