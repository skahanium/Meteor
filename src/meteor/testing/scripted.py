"""进程内脚本化模型提供者：**按 agent 分配剧本**（M7-2）。

`fake_model.py` 是一个真的 HTTP 服务器——它忠实、能抓包、能注入故障，但有一个在多智能体
下致命的性质：**剧本是全局的单个序号计数器**。两条并发的子智能体请求到达时，
"哪一步属于谁"取决于谁先到达，测试因此不确定；它的前缀缓存模拟也按**全局**上一条请求算，
交错请求会把命中算乱。

本模块补上这一块：一个符合 `ModelProvider` 协议、**完全在进程内**的桩：

* **每个 `agent_id` 一条独立剧本与独立序号**——`claim(agent_id)` 只推进该 agent 的指针；
  两个 agent 并发请求各自拿到**自己那条剧本**的第 N 步，与到达顺序无关；
* **缓存模拟也按 agent 分别比对**（`ModelRequest.cache_key` 就是 `agent_id`，见
  `context/assembler.py:124`）——交错请求不会互相打掉前缀；
* **确定性**：同一份剧本 + 同一串请求，逐字段相同的 `Usage` 与 `MessageStreamEvent`；
  不读时间、不读随机数、不依赖调度顺序；
* **不产生线程、不 sleep**：`stream()` 是 async 生成器，逐块 `yield`（`TextDelta` /
  `ToolCallDelta` / `MessageDone`），每次 yield 本身就是一个调度让出点；
* **未知 agent 显式失败**（`ScriptedAgentMissing`），**剧本耗尽显式失败**（`ScriptExhausted`）——
  测试应该大声失败，而不是悄悄给空回复。

它**不是** `FakeModel` 的替代品：HTTP 假模型测端到端（真实序列化、SSE 解析、错误码），
这个桩测并发与确定性（M7-2 施工单的取舍）。

用法::

    from meteor.testing.scripted import ScriptedProvider

    provider = ScriptedProvider(
        {
            "root": parse_replies([{"text": "开始委派"}, ...]),
            "child-a": parse_replies([{"text": "A 的结论"}]),
            "child-b": parse_replies([{"text": "B 的结论"}]),
        }
    )
    agent = ...  # model=provider
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from meteor.cancel import CancelToken
from meteor.testing.capture import compute_prefix_match, estimate_tokens
from meteor.testing.script import FaultStep, ScriptExhausted, ScriptStep
from meteor.types import (
    Message,
    MessageDone,
    ModelRequest,
    ModelStreamEvent,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    Usage,
)

__all__ = [
    "ScriptedProvider",
    "ScriptedAgentMissing",
    "ScriptedFaultUnsupported",
    "ScriptedRequest",
    "ScriptedUsage",
    "build_stream_events",
    "estimate_step_usage",
]


class ScriptedAgentMissing(LookupError):
    """请求了一个没有剧本的 ``agent_id``。"""


class ScriptedFaultUnsupported(ValueError):
    """剧本里出现故障步骤——``ScriptedProvider`` 只做正常回复。

    故障测试走 HTTP 假模型（``FakeModel``）；这里不是"缺剧本"而是"这个桩不支持
    故障"，用独立的异常类，免得调用方按 ``ScriptedAgentMissing`` 重试/降级时
    把故障误判成配置问题。
    """


@dataclass(frozen=True)
class ScriptedRequest:
    """一次被记录的请求（供测试断言"这个 agent 第 N 步收到了什么"）。"""

    agent_id: str
    index: int  # 该 agent 自己的第几步（从 1 起）
    step: ScriptStep
    request: ModelRequest


@dataclass(frozen=True)
class ScriptedUsage:
    """按 agent 模拟出来的用量（带缓存拆分）。"""

    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_creation_tokens: int

    @property
    def usage(self) -> Usage:
        return Usage(
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.prompt_tokens + self.completion_tokens,
            cached_tokens=self.cached_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
        )


def _request_as_dict(request: ModelRequest) -> dict[str, Any]:
    """把 ``ModelRequest`` 转成 ``capture.compute_prefix_match`` 吃的字典形状。

    复用 HTTP 假模型的同一套前缀比对（`tools` + `messages` + `model`），
    这样"两个桩对前缀的理解一致"，不会一个按旧一个按新。
    """
    messages: list[dict[str, Any]] = []
    if request.system:
        system_text = "\n\n".join(section.content for section in request.system if section.content)
        if system_text:
            messages.append({"role": "system", "content": system_text})
    for message in request.messages:
        messages.extend(_message_as_dicts(message))
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in request.tools
        ]
    return payload


def _message_as_dicts(message: Message) -> list[dict[str, Any]]:
    """按 Chat Completions 的序列化规则展开一条消息（与 chat_completions.py 一致）。"""
    if message.role == "assistant":
        item: dict[str, Any] = {"role": "assistant", "content": message.text}
        if message.reasoning:
            item["reasoning_content"] = message.reasoning
        if message.tool_calls:
            item["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_raw},
                }
                for call in message.tool_calls
            ]
        return [item]
    if message.role == "tool":
        return [
            {
                "role": "tool",
                "tool_call_id": result.tool_call_id,
                "content": result.content,
            }
            for result in message.tool_results
        ]
    return [{"role": message.role, "content": message.text}]


def _step_message(step: ScriptStep) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": step.text}
    if step.reasoning:
        message["reasoning_content"] = step.reasoning
    if step.tool_calls:
        message["tool_calls"] = list(step.tool_calls)
    return message


def estimate_step_usage(
    request: ModelRequest,
    step: ScriptStep,
    previous: ModelRequest | None,
) -> ScriptedUsage:
    """按**同一个 agent 的上一条请求**模拟前缀缓存（与 HTTP 假模型同口径）。

    * 第一次请求或 tools/model 变了 → 全部算 cache_creation；
    * 整条 messages + tools 未变 → 全部命中；
    * 部分前缀相同 → 命中前缀估算值，其余算 cache_creation；
    * 剧本带了 ``usage`` 字段 → 按字段覆盖（与 HTTP 假模型的覆盖语义一致）。
    """
    current = _request_as_dict(request)
    previous_dict = _request_as_dict(previous) if previous is not None else None
    messages = current.get("messages") or []
    tools = current.get("tools")
    prompt_tokens = estimate_tokens({"messages": messages, "tools": tools})
    completion_tokens = estimate_tokens(_step_message(step))

    match = compute_prefix_match(current, previous_dict)
    if match.is_first or match.invalidated:
        cached_tokens = 0
    elif match.matched_messages == len(messages) and (messages or tools):
        cached_tokens = prompt_tokens
    else:
        cached_payload: dict[str, Any] = {}
        if tools:
            cached_payload["tools"] = tools
        if match.matched_messages > 0:
            cached_payload["messages"] = messages[: match.matched_messages]
        cached_tokens = min(prompt_tokens, estimate_tokens(cached_payload)) if cached_payload else 0

    cache_creation = max(0, prompt_tokens - cached_tokens)
    if step.usage:
        prompt_tokens = int(step.usage.get("prompt_tokens", prompt_tokens))
        completion_tokens = int(step.usage.get("completion_tokens", completion_tokens))
        details = step.usage.get("prompt_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            cached_tokens = int(details["cached_tokens"] or 0)
        if "cache_creation_input_tokens" in step.usage:
            cache_creation = int(step.usage["cache_creation_input_tokens"] or 0)
        else:
            cache_creation = max(0, prompt_tokens - cached_tokens)
    return ScriptedUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=cache_creation,
    )


def build_stream_events(step: ScriptStep, usage: Usage) -> tuple[ModelStreamEvent, ...]:
    """把一步剧本展开成 ``ModelProvider.stream`` 应产出的事件序列（**确定性**）。

    顺序固定：``ReasoningDelta``（若有）→ ``TextDelta``（若有）→ 每个工具调用的
    ``ToolCallDelta``（先 id+name，再 arguments）→ 唯一的 ``MessageDone``。

    与 HTTP 假模型的 SSE 分片**不要求逐块一致**（那是传输层的分块），
    但**同一份剧本每次展开逐字段相同**——这是 M7-2 的确定性验收点之一。
    """
    events: list[ModelStreamEvent] = []
    if step.reasoning:
        events.append(ReasoningDelta(text=step.reasoning))
    if step.text:
        events.append(TextDelta(text=step.text))
    for index, call in enumerate(step.tool_calls):
        fn = call["function"]
        events.append(
            ToolCallDelta(
                index=index,
                id=call.get("id"),
                name=fn.get("name"),
                arguments_delta=fn.get("arguments", ""),
            )
        )
    events.append(MessageDone(finish_reason=step.resolved_finish_reason(), usage=usage))
    return tuple(events)


@dataclass
class ScriptedProvider:
    """按 ``agent_id`` 分配剧本的进程内模型桩（M7-2）。

    Attributes:
        scripts: ``agent_id → 该 agent 的剧本``。同一 agent 的多次请求按顺序消耗自己的剧本。
        history: 被记录的请求（按 agent 分组、组内按到达顺序）。
        last_requests: 上一个请求（**按 agent**），用于前缀缓存模拟。
    """

    scripts: Mapping[str, Sequence[ScriptStep | FaultStep]]
    history: dict[str, list[ScriptedRequest]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _next_index: dict[str, int] = field(default_factory=dict, repr=False)
    _last_requests: dict[str, ModelRequest] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        # 普通 dict 便于修改；Mapping 类型的参数保持只读契约。
        self.scripts = dict(self.scripts)
        self.history = {}

    # -- 剧本推进 ----------------------------------------------------------- #

    def _agent_id(self, request: ModelRequest) -> str:
        """从 ``ModelRequest`` 取 agent 身份：``cache_key`` 就是装配器填的 ``agent_id``
        （``context/assembler.py:124``）。

        没有身份就不知道该读谁那条剧本——**显式失败**，不猜。
        """
        agent_id = request.cache_key
        if not agent_id:
            raise ScriptedAgentMissing(
                "ModelRequest.cache_key 为空：ScriptedProvider 靠它区分 agent 的剧本（由 "
                + "DefaultContextAssembler 填成 agent_id）；直接构造的 ModelRequest 需显式设 cache_key"
            )
        return agent_id

    def _claim(self, agent_id: str, request: ModelRequest) -> tuple[int, ScriptStep, ModelRequest | None]:
        """在锁内只推进**该 agent** 的序号（别的 agent 互不影响）。"""
        with self._lock:
            script = self.scripts.get(agent_id)
            if script is None:
                raise ScriptedAgentMissing(
                    f"没有 agent {agent_id!r} 的剧本（可用：{sorted(self.scripts)}）"
                )
            index = self._next_index.get(agent_id, 0)
            if index >= len(script):
                raise ScriptExhausted(
                    f"agent {agent_id!r} 的第 {index + 1} 个请求没有剧本了（只有 {len(script)} 步）"
                )
            step = script[index]
            if isinstance(step, FaultStep):
                raise ScriptedFaultUnsupported(
                    f"agent {agent_id!r} 的第 {index + 1} 步是故障 {step.fault!r}；"
                    + "ScriptedProvider 只做正常回复（故障测试用 HTTP 假模型）"
                )
            self._next_index[agent_id] = index + 1
            previous = self._last_requests.get(agent_id)
            self._last_requests[agent_id] = request
            return index, step, previous

    def _record(self, record: ScriptedRequest) -> None:
        with self._lock:
            self.history.setdefault(record.agent_id, []).append(record)

    @property
    def requests(self) -> dict[str, list[ScriptedRequest]]:
        """按 agent 分组的请求记录（只读视图，便于断言）。"""
        with self._lock:
            return {agent_id: list(items) for agent_id, items in self.history.items()}

    def step_count(self, agent_id: str) -> int:
        """某个 agent 已消耗的步数。"""
        with self._lock:
            return self._next_index.get(agent_id, 0)

    def remaining(self, agent_id: str) -> int:
        """某个 agent 还剩几步剧本。"""
        with self._lock:
            script = self.scripts.get(agent_id)
            return 0 if script is None else max(0, len(script) - self._next_index.get(agent_id, 0))

    # -- ModelProvider 协议 ------------------------------------------------- #

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        """按 ``request.cache_key``（= agent_id）拿该 agent 的下一步并逐块产出。"""
        cancel.raise_if_cancelled()
        agent_id = self._agent_id(request)
        index, step, previous = self._claim(agent_id, request)
        usage = estimate_step_usage(request, step, previous)
        self._record(
            ScriptedRequest(
                agent_id=agent_id,
                index=index + 1,
                step=step,
                request=request,
            )
        )
        for event in build_stream_events(step, usage.usage):
            cancel.raise_if_cancelled()
            # 每次 yield 本身就是一次调度让出点——不需要额外的 sleep。
            yield event

    async def aclose(self) -> None:
        """与 ``ChatCompletionsProvider`` 的关闭接口对齐（无需关闭任何东西）。"""
        return None
