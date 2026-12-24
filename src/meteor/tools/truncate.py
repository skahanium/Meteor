"""工具输出截断策略：按输出类型分档（M4-6 / 原理 02 规律 5）。

工具结果会直接拼回发给模型的对话，不截断就会一次把上下文窗口塞爆。
**为什么按类型分档**：三类输出的信息密度差别很大——

* **文件内容**要完整（模型要读懂代码结构），上限最大；
* **命令输出**（构建日志、测试结果）首尾最有用：头部是命令与开始，
  尾部是汇总与最终报错——中间可以丢；
* **错误信息**上限最小——模型需要的是**错误原因**，不是整段堆栈。
  堆栈再长，原因通常在首尾几行。

截断时保留首尾、截断中间，并明确标出**省了多少**、**完整内容在哪**
（``full_output_path``）——让模型知道"还有内容我没看到，在哪里能读到"。

**不改说明书文本**：当前六个工具的说明书估算 842 token，占首轮输入九成以上，
改说明书等于打掉前缀缓存。这里只改运行时行为。
"""

from __future__ import annotations

from typing import Literal

__all__ = [
    "DEFAULT_MAX_OUTPUT_CHARS",
    "MAX_FILE_CHARS",
    "MAX_COMMAND_CHARS",
    "MAX_ERROR_CHARS",
    "OutputKind",
    "max_chars_for",
    "estimate_tokens",
    "truncate_output",
]

#: M1 遗留的单一上限常量（向后兼容；等价于文件档上限）。
#: 主循环默认不再用它做统一截断，而是按输出类型自动分档（``max_chars_for``）。
DEFAULT_MAX_OUTPUT_CHARS = 20_000

#: 文件内容上限——要完整，模型要读懂代码结构。
MAX_FILE_CHARS = 20_000
#: 命令输出上限——首尾最有用，中间可丢。
MAX_COMMAND_CHARS = 12_000
#: **错误信息上限最小**：模型需要的是原因，不是整段堆栈。
MAX_ERROR_CHARS = 4_000

#: 输出类型（决定用哪一档上限）。
OutputKind = Literal["file", "command", "error"]

_LIMITS: dict[str, int] = {
    "file": MAX_FILE_CHARS,
    "command": MAX_COMMAND_CHARS,
    "error": MAX_ERROR_CHARS,
}


def max_chars_for(kind: OutputKind) -> int:
    """按输出类型返回上限（字符数）。

    未知类型回落 ``command`` 档——它是"居中"的那一档，既不最宽也不最窄。
    """
    return _LIMITS.get(kind, MAX_COMMAND_CHARS)


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数（约 4 字符 1 token）。

    **只是估算**——真实 token 数由厂商的分词器决定。有 ``Usage`` 报告时以它为准。
    这里用它让模型知道"省了多少"，不用于任何计费决策。
    """
    return max(1, len(text) // 4)


def truncate_output(
    text: str,
    max_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    *,
    full_output_path: str | None = None,
) -> str:
    """超过 ``max_chars`` 时截断中间、保留首尾，并插入可读提示标记。

    标记里写明三件事：**省了多少字符 / 估算省了多少 token / 完整内容在哪**。
    第三项让模型能自己决定要不要去读完整内容——这比单纯截断更有用。
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")
    if len(text) <= max_chars:
        return text

    total = len(text)
    token_hint = f"，约 {estimate_tokens(text)} token"
    path_hint = f"，完整输出见 {full_output_path}" if full_output_path else ""

    # 先用近似省略量构造标记，再精确计算首尾配额，确保最终长度不超过 max_chars。
    probe_marker = (
        f"\n\n... [已截断中间 {total} 字符，原始共 {total} 字符{token_hint}{path_hint}] ...\n\n"
    )
    if max_chars <= len(probe_marker) + 2:
        return text[:max_chars]

    budget = max_chars - len(probe_marker)
    head_len = (budget + 1) // 2
    tail_len = budget - head_len
    omitted = total - head_len - tail_len
    marker = (
        f"\n\n... [已截断中间 {omitted} 字符，原始共 {total} 字符{token_hint}{path_hint}] ...\n\n"
    )

    # 若真实标记比预估略短，把余量补给头部，避免浪费可见预算。
    extra = len(probe_marker) - len(marker)
    if extra > 0 and omitted > extra:
        head_len += extra
        omitted = total - head_len - tail_len
        marker = (
            f"\n\n... [已截断中间 {omitted} 字符，原始共 {total} 字符"
            f"{token_hint}{path_hint}] ...\n\n"
        )

    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{text[:head_len]}{marker}{tail}"
