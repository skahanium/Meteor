"""X 光渲染器：把抓包打印成"模型每一轮看到了什么"。

这个工具回答一个问题：**模型这一轮到底收到了什么？**

它做四件事：

1. **每个请求的概览**——顶层字段、消息和工具各有多少；
2. **逐条消息**——角色、长度、前若干字符；
3. **前缀对比**——请求 N 的每一项在请求 N-1 里出现过吗？
   标"旧"（前缀，没变，命中缓存）或"新"（本轮追加）。
   这是"只追加，不改写"原则的验证器；
4. **token 账本**——每次请求的 token 构成，以及各部分占比。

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
    """一次"请求-回复"对。与 fake_model 写进 JSONL 的结构一致。"""

    index: int
    ts: str
    path: str
    request: dict[str, Any]
    reply: dict[str, Any]
    usage: dict[str, Any]
    stream: bool
    latency_ms: int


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
    current: list[dict[str, Any]], previous: list[dict[str, Any]] | None
) -> list[str]:
    """判断 current 的每一项相对 previous 是"旧"还是"新"。

    规则：**一旦某一项变了，它之后的所有项都算"新"**——因为前缀缓存只对
    逐字不变的前缀有效，改写中段会让后面全部失效。这正是"只追加，不改写"
    要防的事。

    Args:
        current: 当前请求的消息列表。
        previous: 上一次请求的消息列表；第一次请求时为 None。

    Returns:
        与 current 等长的列表，每项是 "旧" 或 "新"。
    """
    if previous is None:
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


# --------------------------------------------------------------------------- #
# token 账本
# --------------------------------------------------------------------------- #


def estimate_tokens(value: Any) -> int:
    """粗略估算 token 数（约 4 字符一个 token）。

    只是估算——真实 token 数由模型的分词器决定。有 usage 报告时以它为准。
    """
    return max(1, len(json.dumps(value, ensure_ascii=False)) // CHARS_PER_TOKEN)


def token_ledger(capture: Capture) -> dict[str, int]:
    """一次请求的 token 构成。

    Returns:
        ``messages`` / ``tools``：估算值；
        ``total``：两者之和；
        ``reported_prompt``：抓包里记录的真实 prompt token 数（0 表示没有）。
    """
    request = capture.request
    messages = estimate_tokens(request.get("messages", []))
    tools = estimate_tokens(request.get("tools", [])) if request.get("tools") else 0
    return {
        "messages": messages,
        "tools": tools,
        "total": messages + tools,
        "reported_prompt": int(capture.usage.get("prompt_tokens", 0) or 0),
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
    lines: list[str] = []

    rule = "=" * 78
    lines.append(rule)
    mode = "流式" if capture.stream else "非流式"
    lines.append(f"请求 #{capture.index}　{mode}　{capture.latency_ms}ms　{capture.path}")
    lines.append(rule)

    # 顶层字段（不打印 messages / tools，它们单独渲染）
    other = {k: v for k, v in request.items() if k not in ("messages", "tools")}
    if other:
        lines.append("顶层字段：" + "，".join(f"{k}={_short(v)}" for k, v in other.items()))

    fault = capture.reply.get("fault")
    if fault:
        lines.append(f"** 这一请求的回复是故障：{fault} **")

    lines.append(f"[tools] {len(tools)} 个：{[t.get('function', {}).get('name', '?') for t in tools]}")
    lines.append(f"[messages] {len(messages)} 条：")

    previous_messages = previous.get("messages") if previous else None
    statuses = prefix_status(messages, previous_messages)
    for position, (message, status) in enumerate(zip(messages, statuses), 1):
        text = message_text(message)
        marker = "旧（前缀）" if status == "旧" else "新（本轮追加）"
        label = _pad(item_label(message), 10)
        lines.append(
            f"  {position:>3}. {label} {len(text):>6} 字符  {marker:<14} {_preview(text)}"
        )

    ledger = token_ledger(capture)
    reported = ledger["reported_prompt"]
    lines.append(
        f"[token] 估算 {ledger['total']}（消息 {ledger['messages']} + 工具 {ledger['tools']}）"
        + (f"；抓包记录的真实 prompt_tokens = {reported}" if reported else "")
    )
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

    # 汇总：token 的增长
    lines.append("=" * 78)
    lines.append("token 增长")
    lines.append("=" * 78)
    for capture in captures:
        ledger = token_ledger(capture)
        reported = ledger["reported_prompt"] or ledger["total"]
        lines.append(f"  请求 #{capture.index}: {len(capture.request.get('messages', []))} 条消息, {reported} tokens")
    return "\n".join(lines)


def main() -> None:
    if len(sys.argv) < 2:
        print("用法：python -m meteor.testing.capture <抓包.jsonl>", file=sys.stderr)
        raise SystemExit(2)
    print(render(load_captures(sys.argv[1])))


if __name__ == "__main__":
    main()
