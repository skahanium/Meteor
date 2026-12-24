"""OpenAI 兼容 Chat Completions 流式适配器（面向 DeepSeek，ADR-0002）。

核心职责：

1. **请求序列化**：把厂商无关的 ``ModelRequest``（含 ``SystemSection``、``ReasoningBlock``、
   ``ToolCallBlock``、``role="harness"``）确定性转换成 Chat Completions 请求体；
2. **SSE 流式解析**：增量产出 ``ReasoningDelta`` / ``TextDelta`` / ``ToolCallDelta``，
   在收到 ``[DONE]`` 后合并 ``finish_reason`` 与 ``usage`` 产出唯一的 ``MessageDone``；
3. **缓存用量归一化**：兼容 OpenAI ``prompt_tokens_details.cached_tokens`` 与
   DeepSeek ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``；
   **显式缓存断点（``ModelRequest.cache_breakpoints``）本适配器不支持**——
   Chat Completions 协议里没有这个字段，DeepSeek 只做隐式前缀缓存。
   读到它时**静默忽略**（见 ``build_payload`` 的注释），不报错、不假装生效；
4. **全链路协作取消**：连接建立与逐行读取均与 ``CancelToken.wait()`` 竞争，
   取消后立即关闭 HTTP 流并抛出 ``CancelError``；
5. **回环绕过代理**：访问 ``127.0.0.1`` / ``localhost`` / ``::1`` 时自动 ``trust_env=False``，
   避免被系统代理劫持（原则 5）。
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
from collections.abc import AsyncIterator, Awaitable
from typing import Any, Literal, TypeVar
from urllib.parse import urlparse

import httpx

from meteor.cancel import CancelError, CancelToken
from meteor.model.base import (
    ModelConnectionError,
    ModelHTTPError,
    ModelStreamError,
    ModelTimeoutError,
)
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
    "ChatCompletionsProvider",
    "HarnessRoleMode",
    "build_payload",
    "is_loopback_url",
    "parse_usage",
]

HarnessRoleMode = Literal["user_prefix", "developer"]
_T = TypeVar("_T")


def is_loopback_url(url: str) -> bool:
    """判断 URL 主机是否为本机回环地址（localhost / 127.0.0.0/8 / ::1）。"""
    host = urlparse(url).hostname
    if not host:
        return False
    lowered = host.lower()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def parse_usage(raw: dict[str, Any] | None) -> Usage:
    """把 OpenAI / DeepSeek 风格的 usage 字典归一化为内部 ``Usage``。"""
    if not isinstance(raw, dict):
        return Usage()

    prompt_tokens = int(raw.get("prompt_tokens") or 0)
    completion_tokens = int(raw.get("completion_tokens") or 0)
    total_raw = raw.get("total_tokens")
    total_tokens = int(total_raw) if total_raw is not None else prompt_tokens + completion_tokens

    cached_tokens = 0
    details = raw.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        cached_tokens = int(details["cached_tokens"] or 0)
    elif raw.get("prompt_cache_hit_tokens") is not None:
        cached_tokens = int(raw["prompt_cache_hit_tokens"] or 0)

    # 口径核实（M5-5）：``cache_creation_input_tokens`` 才是"写入缓存"的 token
    # （Anthropic / 通用格式）。DeepSeek 的 ``prompt_cache_miss_tokens`` 是
    # **未命中缓存**的输入 token，不是"缓存创建"——它已经包含在
    # ``uncached_tokens = prompt_tokens - cached_tokens`` 里，绝不能映射到
    # ``cache_creation_tokens``（否则计价会重复计算，还把 miss 按 cache_creation 单价算）。
    cache_creation_tokens = 0
    if raw.get("cache_creation_input_tokens") is not None:
        cache_creation_tokens = int(raw["cache_creation_input_tokens"] or 0)

    return Usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
        cache_creation_tokens=cache_creation_tokens,
    )


def _serialize_message(
    message: Message, *, harness_role: HarnessRoleMode
) -> list[dict[str, Any]]:
    """把一条内部 ``Message`` 序列化为一条或多条 Chat Completions 消息。"""
    if message.role == "system":
        return [{"role": "system", "content": message.text}]

    if message.role == "user":
        return [{"role": "user", "content": message.text}]

    if message.role == "harness":
        text = message.text
        if harness_role == "developer":
            return [{"role": "developer", "content": text}]
        prefixed = text if text.startswith("[harness]") else f"[harness] {text}"
        return [{"role": "user", "content": prefixed}]

    if message.role == "assistant":
        item: dict[str, Any] = {"role": "assistant", "content": message.text}
        reasoning = message.reasoning
        if reasoning:
            item["reasoning_content"] = reasoning
        calls = message.tool_calls
        if calls:
            item["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_raw},
                }
                for call in calls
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

    raise ValueError(f"不支持的消息角色：{message.role!r}")


def build_payload(
    request: ModelRequest,
    *,
    default_model: str = "",
    harness_role: HarnessRoleMode = "user_prefix",
    include_usage: bool = True,
    cache_key_field: str | None = None,
) -> dict[str, Any]:
    """把标准 ``ModelRequest`` 确定性地序列化为 Chat Completions 请求体。"""
    model = request.model or default_model
    if not model:
        raise ValueError("ModelRequest 与提供者均未指定 model 名称")

    messages: list[dict[str, Any]] = []
    if request.system:
        system_text = "\n\n".join(
            section.content for section in request.system if section.content
        )
        if system_text:
            messages.append({"role": "system", "content": system_text})

    for msg in request.messages:
        messages.extend(_serialize_message(msg, harness_role=harness_role))

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if include_usage:
        payload["stream_options"] = {"include_usage": True}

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

    if cache_key_field and request.cache_key:
        payload[cache_key_field] = request.cache_key

    # M4-7：``ModelRequest.cache_breakpoints`` 由装配器在稳定前缀末尾填好，
    # 但**本适配器不支持显式断点**——Chat Completions 协议没有这个字段，
    # DeepSeek 只做隐式前缀缓存（前缀逐字不变即命中，由厂商自己判定）。
    #
    # 所以这里**显式读一次然后忽略**：读是为了让"有人填了断点"这件事在代码里可见，
    # 忽略是因为传过去也没有任何效果。**不报错**——上层填断点是为了将来接入
    # Anthropic 等支持显式断点的厂商，本适配器不该因为一个用不上的字段拒绝请求。
    #
    # 接入支持显式断点的厂商时，在**那个**适配器里把它映射成对方的字段即可；
    # 这里刻意不写"透传"，那会让请求带上一个对方不认识的字段。
    _ = request.cache_breakpoints

    return payload


async def _await_or_cancel(awaitable: Awaitable[_T], cancel: CancelToken) -> _T:
    """等待任意 awaitable 并与 ``CancelToken.wait()`` 竞争；取消时立即撤销并抛 ``CancelError``。"""
    if cancel.is_cancelled:
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        cancel.raise_if_cancelled()

    async def _run() -> _T:
        return await awaitable

    work_task: asyncio.Task[_T] = asyncio.create_task(_run())
    cancel_task: asyncio.Task[str] = asyncio.create_task(cancel.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and work_task not in done:
            work_task.cancel()
            try:
                await work_task
            except (asyncio.CancelledError, Exception):
                pass
            raise CancelError(cancel_task.result())
        cancel_task.cancel()
        try:
            await cancel_task
        except (asyncio.CancelledError, Exception):
            pass
        return work_task.result()
    except BaseException:
        for task in (work_task, cancel_task):
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        raise


def _parse_chunk_json(raw_data: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_data)
    except json.JSONDecodeError as exc:
        raise ModelStreamError(f"SSE 分片不是合法 JSON：{raw_data[:120]!r}") from exc
    if not isinstance(parsed, dict):
        raise ModelStreamError(f"SSE 分片必须是 JSON 对象，实际为 {type(parsed).__name__}")
    return parsed


def _decode_error_body(raw: bytes) -> Any:
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _response_headers(response: httpx.Response) -> dict[str, str]:
    """把响应头转成普通字典，保留服务端原始大小写（供 ``Retry-After`` 读取）。"""
    return {
        key.decode("latin-1"): value.decode("latin-1")
        for key, value in response.headers.raw
    }


class ChatCompletionsProvider:
    """基于 ``httpx.AsyncClient`` 的 Chat Completions 流式提供者。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        default_model: str = "deepseek-chat",
        timeout: float = 60.0,
        harness_role: HarnessRoleMode = "user_prefix",
        include_usage: bool = True,
        cache_key_field: str | None = None,
        trust_env: bool | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._default_model = default_model
        self._timeout = timeout
        self._harness_role: HarnessRoleMode = harness_role
        self._include_usage = include_usage
        self._cache_key_field = cache_key_field
        # 本机回环端点默认禁用环境代理，防止被系统代理劫持或超时。
        self._trust_env = (not is_loopback_url(self._base_url)) if trust_env is None else trust_env
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=self._timeout,
                trust_env=self._trust_env,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def __aenter__(self) -> ChatCompletionsProvider:
        self._get_client()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncIterator[ModelStreamEvent]:
        """向 ``/chat/completions`` 发起流式请求并逐块产出内部事件。"""
        cancel.raise_if_cancelled()

        payload = build_payload(
            request,
            default_model=self._default_model,
            harness_role=self._harness_role,
            include_usage=self._include_usage,
            cache_key_field=self._cache_key_field,
        )
        client = self._get_client()
        stream_cm = client.stream("POST", "/chat/completions", json=payload)

        try:
            response = await _await_or_cancel(stream_cm.__aenter__(), cancel)
        except httpx.TimeoutException as exc:
            raise ModelTimeoutError(f"连接或等待模型响应超时：{exc}") from exc
        except httpx.HTTPError as exc:
            raise ModelConnectionError(f"模型网络连接失败：{exc}") from exc

        lines: Any = None
        try:
            cancel.raise_if_cancelled()
            if response.status_code >= 400:
                error_headers = _response_headers(response)
                try:
                    raw_body = await _await_or_cancel(response.aread(), cancel)
                except httpx.TimeoutException as exc:
                    raise ModelHTTPError(
                        response.status_code,
                        "",
                        message=f"读取错误响应体超时：{exc}",
                        headers=error_headers,
                    ) from exc
                except httpx.HTTPError as exc:
                    raise ModelHTTPError(
                        response.status_code,
                        "",
                        message=f"读取错误响应体失败：{exc}",
                        headers=error_headers,
                    ) from exc
                raise ModelHTTPError(
                    response.status_code,
                    _decode_error_body(raw_body),
                    headers=error_headers,
                )

            finish_reason: str | None = None
            usage = Usage()
            saw_done = False
            saw_any_chunk = False
            lines = response.aiter_lines()

            while True:
                cancel.raise_if_cancelled()
                try:
                    line = await _await_or_cancel(anext(lines), cancel)
                except StopAsyncIteration:
                    break
                except httpx.TimeoutException as exc:
                    raise ModelTimeoutError(f"流式读取超时：{exc}") from exc
                except httpx.HTTPError as exc:
                    raise ModelConnectionError(f"流式读取连接中断：{exc}") from exc

                stripped = line.strip()
                if not stripped or stripped.startswith(":"):
                    continue
                if not stripped.startswith("data:"):
                    continue

                data = stripped[len("data:") :].strip()
                if data == "[DONE]":
                    saw_done = True
                    break

                chunk = _parse_chunk_json(data)
                saw_any_chunk = True

                stream_error = chunk.get("error")
                if stream_error:
                    detail = (
                        stream_error.get("message")
                        if isinstance(stream_error, dict) and isinstance(stream_error.get("message"), str)
                        else str(stream_error)
                    )
                    raise ModelStreamError(f"流式响应中返回错误：{detail}")

                raw_usage = chunk.get("usage")
                if isinstance(raw_usage, dict):
                    usage = parse_usage(raw_usage)

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if not isinstance(choice, dict):
                    continue

                delta = choice.get("delta") or {}
                if isinstance(delta, dict):
                    reasoning_piece = delta.get("reasoning_content")
                    if reasoning_piece is None:
                        reasoning_piece = delta.get("reasoning")
                    if isinstance(reasoning_piece, str) and reasoning_piece:
                        yield ReasoningDelta(text=reasoning_piece)

                    content_piece = delta.get("content")
                    if isinstance(content_piece, str) and content_piece:
                        yield TextDelta(text=content_piece)

                    tool_calls = delta.get("tool_calls") or []
                    if isinstance(tool_calls, list):
                        for tc in tool_calls:
                            if not isinstance(tc, dict):
                                continue
                            fn = tc.get("function") or {}
                            if not isinstance(fn, dict):
                                fn = {}
                            tc_index = int(tc.get("index", 0))
                            tc_id = tc.get("id") if isinstance(tc.get("id"), str) else None
                            tc_name = fn.get("name") if isinstance(fn.get("name"), str) else None
                            raw_args = fn.get("arguments")
                            tc_args: str = raw_args if isinstance(raw_args, str) else ""
                            if tc_id is not None or tc_name is not None or tc_args:
                                yield ToolCallDelta(
                                    index=tc_index,
                                    id=tc_id,
                                    name=tc_name,
                                    arguments_delta=tc_args,
                                )

                chunk_finish = choice.get("finish_reason")
                if isinstance(chunk_finish, str) and chunk_finish:
                    finish_reason = chunk_finish

            if not saw_done and finish_reason is None:
                if not saw_any_chunk:
                    raise ModelStreamError("模型流式响应为空，未收到任何有效分片")
                raise ModelStreamError("模型流式响应提前结束，未收到 finish_reason 或 [DONE]")

            yield MessageDone(finish_reason=finish_reason or "stop", usage=usage)
        finally:
            if lines is not None and hasattr(lines, "aclose"):
                await lines.aclose()
            await stream_cm.__aexit__(None, None, None)
