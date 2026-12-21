"""X 光渲染器：把抓包打印成"模型每一轮看到了什么"。

这个工具回答一个问题：**模型这一轮到底收到了什么？**

它做四件事：

1. **每个请求的概览**——顶层字段、消息和工具各有多少；
2. **逐条消息**——角色、长度、前若干字符；
3. **前缀对比**——请求 N 的 tools / model 与每一条消息，在请求 N-1 里是否逐字不变？
   标"旧"（前缀，没变，命中缓存）或"新"（本轮追加 / 前缀已失效）。
   这是"只追加，不改写"原则的验证器；
4. **token 账本**——每次请求的估算构成、真实 prompt_tokens 与缓存命中率。

命令行::

    python -m meteor.testing.capture <抓包.jsonl>

设计要点：**忠实**。打印出来的内容必须和模型收到的一模一样，
超长时截断显示但明确标出被截断。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 单条消息最多显示多少字符。超出部分截断并标明。
PREVIEW_CHARS = 90

#: 一条消息估算多少 token 用的除数（约 4 字符一个 token）。
CHARS_PER_TOKEN = 4


@dataclass
class Capture:
    """一次"请求-回复"对。与 fake_model 写进 JSONL 的结构一致。

    ``request`` 是收到的原始请求体，一个字节都没改——X 光片的全部价值在于忠实。
    """

    index: int
    ts: str
    path: str
    request: dict[str, Any]
    reply: dict[str, Any]
    usage: dict[str, Any]
    stream: bool
    latency_ms: int

    def to_json(self) -> str:
        return json.dumps(
            {
                "index": self.index,
                "ts": self.ts,
                "path": self.path,
                "stream": self.stream,
                "latency_ms": self.latency_ms,
                "request": self.request,
                "reply": self.reply,
                "usage": self.usage,
            },
            ensure_ascii=False,
        )


@dataclass(frozen=True)
class PrefixMatch:
    """相邻两次请求的前缀比对结果。

    在真实模型 API 中，``model`` 与 ``tools`` 位于 ``messages`` 之前构成缓存前缀；
    一旦它们变化，即使消息列表前半段没变，整条前缀缓存也会失效。
    """

    is_first: bool
    tools_changed: bool
    model_changed: bool
    matched_messages: int
    message_statuses: tuple[str, ...]

    @property
    def invalidated(self) -> bool:
        return self.tools_changed or self.model_changed


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #


def load_captures(path: str | Path) -> list[Capture]:
    """读抓包文件（JSONL，一行一条）。空行跳过。"""
    captures: list[Capture] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        captures.append(
            Capture(
                index=row.get("index", len(captures) + 1),
                ts=row.get("ts", ""),
                path=row.get("path", ""),
                request=row.get("request", {}),
                reply=row.get("reply", {}),
                usage=row.get("usage", {}),
                stream=bool(row.get("stream")),
                latency_ms=int(row.get("latency_ms", 0)),
            )
        )
    return captures


# --------------------------------------------------------------------------- #
# 消息的识别与比较
# --------------------------------------------------------------------------- #


def item_label(message: dict[str, Any]) -> str:
    """一条消息是什么角色。"""
    role = message.get("role", "?")
    if role == "tool":
        return "tool 结果"
    if role == "assistant" and message.get("tool_calls"):
        return "工具调用"
    return role


def _canonical(value: Any) -> str:
    """把一个值规范化成字符串，用于比较两项是否相同。

    键的顺序不影响结果——同一内容换个键序不算改写。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def prefix_status(
    current: list[dict[str, Any]],
    previous: list[dict[str, Any]] | None,
    *,
    invalidated: bool = False,
) -> list[str]:
    """判断 current 的每一项相对 previous 是"旧"还是"新"。

    规则：**一旦某一项变了（或前置的 tools / model 变了），它之后的所有项都算"新"**——
    因为前缀缓存只对逐字不变的前缀有效，改写中段会让后面全部失效。
    这正是"只追加，不改写"要防的事。

    Args:
        current: 当前请求的消息列表。
        previous: 上一次请求的消息列表；第一次请求时为 None。
        invalidated: 前置段（如 tools 或 model）是否已变更导致整段前缀失效。

    Returns:
        与 current 等长的列表，每项是 "旧" 或 "新"。
    """
    if previous is None or invalidated:
        return ["新"] * len(current)

    status: list[str] = []
    still_prefix = True
    for position, message in enumerate(current):
        if still_prefix:
            # 超出 previous 长度的部分一定是新增的，不能算进前缀。
            if position >= len(previous):
                still_prefix = False
            else:
                still_prefix = _canonical(message) == _canonical(previous[position])
        status.append("旧" if still_prefix else "新")
    return status


def compute_prefix_match(
    current: dict[str, Any], previous: dict[str, Any] | None
) -> PrefixMatch:
    """比对相邻两次完整请求（model + tools + messages）的前缀一致性。"""
    current_messages = current.get("messages") or []
    if previous is None:
        return PrefixMatch(
            is_first=True,
            tools_changed=False,
            model_changed=False,
            matched_messages=0,
            message_statuses=tuple(["新"] * len(current_messages)),
        )

    tools_changed = _canonical(current.get("tools") or []) != _canonical(previous.get("tools") or [])
    model_changed = current.get("model") != previous.get("model")
    invalidated = tools_changed or model_changed
    statuses = prefix_status(
        current_messages,
        previous.get("messages") or [],
        invalidated=invalidated,
    )
    matched = sum(1 for s in statuses if s == "旧")
    return PrefixMatch(
        is_first=False,
        tools_changed=tools_changed,
        model_changed=model_changed,
        matched_messages=matched,
        message_statuses=tuple(statuses),
    )


# --------------------------------------------------------------------------- #
# token 账本
# --------------------------------------------------------------------------- #


def estimate_tokens(value: Any) -> int:
    """粗略估算 token 数（约 4 字符一个 token）。

    只是估算——真实 token 数由模型的分词器决定。有 usage 报告时以它为准。
    """
    return max(1, len(json.dumps(value, ensure_ascii=False)) // CHARS_PER_TOKEN)


def _extract_cached_tokens(usage: dict[str, Any]) -> int:
    """兼容 OpenAI（prompt_tokens_details.cached_tokens）与 DeepSeek（prompt_cache_hit_tokens）。"""
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return int(details["cached_tokens"] or 0)
    if usage.get("prompt_cache_hit_tokens") is not None:
        return int(usage["prompt_cache_hit_tokens"] or 0)
    return 0


def _extract_cache_creation_tokens(usage: dict[str, Any]) -> int:
    """兼容 Anthropic/通用（cache_creation_input_tokens）与 DeepSeek（prompt_cache_miss_tokens）。"""
    if usage.get("cache_creation_input_tokens") is not None:
        return int(usage["cache_creation_input_tokens"] or 0)
    if usage.get("prompt_cache_miss_tokens") is not None:
        return int(usage["prompt_cache_miss_tokens"] or 0)
    return 0


def token_ledger(capture: Capture) -> dict[str, Any]:
    """一次请求的 token 构成与缓存拆分。

    Returns:
        ``messages`` / ``tools``：估算值；
        ``total``：两者之和；
        ``reported_prompt``：抓包里记录的真实 prompt token 数（0 表示没有）；
        ``cached_tokens`` / ``cache_creation_tokens`` / ``uncached_tokens``：缓存拆分；
        ``cache_hit_rate``：缓存命中率（0.0–1.0）。
    """
    request = capture.request
    messages = estimate_tokens(request.get("messages", []))
    tools = estimate_tokens(request.get("tools", [])) if request.get("tools") else 0
    reported = int(capture.usage.get("prompt_tokens", 0) or 0)
    cached = _extract_cached_tokens(capture.usage)
    cache_creation = _extract_cache_creation_tokens(capture.usage)
    uncached = max(0, reported - cached) if reported else 0
    hit_rate = (cached / reported) if reported > 0 else 0.0
    return {
        "messages": messages,
        "tools": tools,
        "total": messages + tools,
        "reported_prompt": reported,
        "cached_tokens": cached,
        "cache_creation_tokens": cache_creation,
        "uncached_tokens": uncached,
        "cache_hit_rate": hit_rate,
    }


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #


def _preview(text: str) -> str:
    """截取预览；被截断时标明。"""
    if len(text) <= PREVIEW_CHARS:
        return repr(text)
    return repr(text[:PREVIEW_CHARS]) + f"…（截断，共 {len(text)} 字符）"


def message_text(message: dict[str, Any]) -> str:
    """把一条消息的内容变成能显示的文本。

    公开函数：X 光片渲染和测试都用它。

    content 可能是字符串、内容块数组（多模态），也可能为空——
    assistant 请求工具调用时 content 常常是空字符串，信息全在 tool_calls 里。
    """
    parts: list[str] = []

    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        parts.append(f"[思考] {reasoning}")

    content = message.get("content")
    if isinstance(content, str) and content:
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                kind = block.get("type", "?")
                parts.append(f"[{kind}] {block.get('text', '')}".strip())

    for call in message.get("tool_calls") or []:
        fn = call.get("function", {})
        parts.append(f"{fn.get('name', '?')}({fn.get('arguments', '')})")

    return " ".join(parts)


def _render_request(capture: Capture, previous: dict[str, Any] | None) -> list[str]:
    """渲染单个请求。"""
    request = capture.request
    messages = request.get("messages", [])
    tools = request.get("tools", []) or []
    match = compute_prefix_match(request, previous)
    lines: list[str] = []

    rule = "=" * 78
    lines.append(rule)
    mode = "流式" if capture.stream else "非流式"
    lines.append(f"请求 #{capture.index}　{mode}　{capture.latency_ms}ms　{capture.path}")
    lines.append(rule)

    # 顶层字段（不打印 messages / tools，它们单独渲染）
    other = {k: v for k, v in request.items() if k not in ("messages", "tools")}
    if other:
        model_note = "　** model 变更（前缀缓存失效） **" if match.model_changed else ""
        lines.append(
            "顶层字段："
            + "，".join(f"{k}={_short(v)}" for k, v in other.items())
            + model_note
        )

    fault = capture.reply.get("fault")
    if fault:
        lines.append(f"** 这一请求的回复是故障：{fault} **")

    tool_names = [t.get("function", {}).get("name", "?") for t in tools]
    if match.tools_changed:
        tools_tag = "　** 变更（前缀缓存失效） **"
    elif not match.is_first and tools:
        tools_tag = "　旧（前缀）"
    else:
        tools_tag = ""
    lines.append(f"[tools] {len(tools)} 个：{tool_names}{tools_tag}")
    lines.append(f"[messages] {len(messages)} 条：")

    new_marker = "新（前缀已失效）" if match.invalidated else "新（本轮追加）"
    for position, (message, status) in enumerate(zip(messages, match.message_statuses), 1):
        text = message_text(message)
        marker = "旧（前缀）" if status == "旧" else new_marker
        label = _pad(item_label(message), 10)
        lines.append(
            f"  {position:>3}. {label} {len(text):>6} 字符  {marker:<14} {_preview(text)}"
        )

    ledger = token_ledger(capture)
    reported = ledger["reported_prompt"]
    token_line = f"[token] 估算 {ledger['total']}（消息 {ledger['messages']} + 工具 {ledger['tools']}）"
    if reported:
        cached = ledger["cached_tokens"]
        rate = ledger["cache_hit_rate"] * 100
        token_line += f"；真实 prompt_tokens = {reported}，缓存命中 {cached}（{rate:.1f}%）"
    lines.append(token_line)
    return lines


def _pad(text: str, width: int) -> str:
    """按显示宽度补齐空格：中日韩字符占两格，其余占一格。"""
    display = sum(2 if ord(c) > 0x2E80 else 1 for c in text)
    return text + " " * max(0, width - display)


def _short(value: Any, limit: int = 40) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def render(captures: list[Capture]) -> str:
    """把一组抓包渲染成 X 光片。"""
    if not captures:
        return "没有抓包。"

    lines: list[str] = []
    previous: dict[str, Any] | None = None
    for capture in captures:
        lines.extend(_render_request(capture, previous))
        previous = capture.request
        lines.append("")

    # 汇总：token 的增长与缓存命中
    lines.append("=" * 78)
    lines.append("token 增长与缓存命中")
    lines.append("=" * 78)
    for capture in captures:
        ledger = token_ledger(capture)
        reported = ledger["reported_prompt"]
        count = reported or ledger["total"]
        cache_note = (
            f"（缓存命中 {ledger['cached_tokens']}，{ledger['cache_hit_rate'] * 100:.1f}%）"
            if reported
            else ""
        )
        lines.append(
            f"  请求 #{capture.index}: {len(capture.request.get('messages', []))} 条消息, "
            + f"{count} tokens{cache_note}"
        )
    return "\n".join(lines)


def main() -> None:
    if len(sys.argv) < 2:
        print("用法：python -m meteor.testing.capture <抓包.jsonl>", file=sys.stderr)
        raise SystemExit(2)
    print(render(load_captures(sys.argv[1])))


if __name__ == "__main__":
    main()
