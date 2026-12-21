"""工具输出截断：超长时保留首尾、截断中间，并明确标出截断量。

工具结果会直接拼回发给模型的对话（原理 02 规律 5），不截断就会一次把上下文窗口塞爆。
保留头部（通常包含错误原因/命令头）和尾部（通常包含汇总/最终报错）比纯截头更有用。
"""

from __future__ import annotations

__all__ = ["DEFAULT_MAX_OUTPUT_CHARS", "truncate_output"]

#: 默认单次工具输出上限（字符数；待实测调整）。
DEFAULT_MAX_OUTPUT_CHARS = 20_000


def truncate_output(
    text: str,
    max_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    *,
    full_output_path: str | None = None,
) -> str:
    """超过 ``max_chars`` 时截断中间、保留首尾，并插入可读提示标记。"""
    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")
    if len(text) <= max_chars:
        return text

    total = len(text)
    path_hint = f"，完整输出见 {full_output_path}" if full_output_path else ""

    # 先用近似省略量构造标记，再精确计算首尾配额，确保最终长度不超过 max_chars。
    probe_marker = f"\n\n... [已截断中间 {total} 字符，原始共 {total} 字符{path_hint}] ...\n\n"
    if max_chars <= len(probe_marker) + 2:
        return text[:max_chars]

    budget = max_chars - len(probe_marker)
    head_len = (budget + 1) // 2
    tail_len = budget - head_len
    omitted = total - head_len - tail_len
    marker = f"\n\n... [已截断中间 {omitted} 字符，原始共 {total} 字符{path_hint}] ...\n\n"

    # 若真实标记比预估略短，把余量补给头部，避免浪费可见预算。
    extra = len(probe_marker) - len(marker)
    if extra > 0 and omitted > extra:
        head_len += extra
        omitted = total - head_len - tail_len
        marker = f"\n\n... [已截断中间 {omitted} 字符，原始共 {total} 字符{path_hint}] ...\n\n"

    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{text[:head_len]}{marker}{tail}"
