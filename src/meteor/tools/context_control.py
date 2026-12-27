"""上下文控制原语：``mark_context`` 与 ``sweep_context``（M4-4 / ADR-0014 的"模型自管"）。

[ADR-0014](0014-context-edit-scheduling.md) 的 2×2 实验要对比两个变量，**两个都必须真实存在**：

| | 规则标记 | 模型显式标记 |
|---|---|---|
| LazySweep 清扫 | A | B |
| 模型自管 | C | D |

本模块提供后两格需要的能力：**模型自己决定标记什么、什么时候清**。
按 ADR-0014 定稿，两个原语**默认注册**、默认触发方式是 ``model_self``；
传 ``create_builtin_registry(context_control=False)`` 才关掉它们——那等于明确
选择"不让模型管"。

五条纪律：

* **零打扰**：两个工具都不碰文件系统、不起子进程，声明为边界内的 ``read`` 动作，
  判定器直接放行——压缩能力不该让人点头（M3 的教训：实现超出 ADR 范围会破坏
  "边界内零打扰"）；
* **只追加，不改写**：两个工具都只往日志追加一条事件，原始事件一条不丢；
* **清扫仍要过账**：``sweep_context`` 只是**请求**——它写一条"模型请求清扫"的事件，
  真正跳过哪几条由装配器的 ``sweep_context()`` 判定（暂停期间不扫、不存在的序号不扫）。
  工具不能绕过暂停标记直接清，否则活锁防护形同虚设；
  **不要求先标记**：模型自己点名就是它的判断，框架不再替它加一道"必须先标记"的门
  （那等于框架替模型管，违背 ``model_self`` 的定义）；
* **按 ``tool_call_id`` 寻址，不按日志序号**：模型只知道自己的 ``tool_call_id``，
  不知道日志 ``seq``（序号是日志的位置属性，模型无从得知）。
  M4-3 实验实测过按 ``seq`` 寻址的后果——模型自管两格**永远空转**，
  因为模型根本没法填出一个正确的序号。工具用注入的
  ``ToolContext.resolve_result_seq``（只读）把调用标识翻译成序号；
* **不导入 ``context/``**：工具层按分层纪律不得依赖上下文层（架构守卫守着）。
  记账走 ``ToolContext.record``，解析走注入的只读函数，本模块不读日志、不算租金。
"""

from __future__ import annotations

from typing import Any

from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.types import ContextMarkedEvent, SweepRequestedEvent

__all__ = [
    "MARK_CONTEXT_SCHEMA",
    "SWEEP_CONTEXT_SCHEMA",
    "make_mark_context_tool",
    "make_sweep_context_tool",
]

MARK_CONTEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool_call_id": {
            "type": "string",
            "minLength": 1,
            "description": (
                "要标记的那次工具调用的 id——就是你发起那次调用时用的 id"
                "（对话里那条工具调用消息上的 tool_call_id）"
            ),
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "description": "为什么它不再需要（写清楚，压缩摘要里会带上）",
        },
    },
    "required": ["tool_call_id", "reason"],
    "additionalProperties": False,
}

SWEEP_CONTEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool_call_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "description": "要清扫的那几次工具调用的 id（你发起调用时用的 id）",
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "description": "为什么现在清扫",
        },
    },
    "required": ["tool_call_ids", "reason"],
    "additionalProperties": False,
}


def _record(ctx: ToolContext, event: Any) -> Any | None:
    """记账出口；管道单测没有句柄时返回 ``None``（静默跳过）。"""
    if ctx.record is None:
        return None
    return ctx.record(event)


def _resolve(ctx: ToolContext, tool_call_id: str) -> tuple[int | None, str | None]:
    """把 ``tool_call_id`` 翻译成日志序号。

    Returns:
        ``(序号, 错误说明)``；成功时错误为 ``None``。

    **没接线时不猜**：解析器缺省（管道单测、上下文工具未注册）就明说，
    而不是随便编一个序号——写进日志的标记一旦指向错的事件，清扫就会清错东西。
    """
    resolver = ctx.resolve_result_seq
    if resolver is None:
        return None, "上下文工具未接线：没有 tool_call_id → 日志序号的解析器。"
    seq = resolver(tool_call_id)
    if seq is None:
        return None, (
            f"找不到 tool_call_id={tool_call_id!r} 对应的工具结果。"
            "请用你发起那次工具调用时的 id（对话里那条工具调用消息上的 tool_call_id）。"
        )
    return seq, None


def make_mark_context_tool() -> Tool:
    """构造 ``mark_context``：模型显式标记一条历史不再需要。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        call_id = str(args["tool_call_id"])
        reason = str(args["reason"])
        seq, error = _resolve(ctx, call_id)
        if error is not None or seq is None:
            return ToolResult(content=f"标记未记录：{error}", is_error=True)
        stamped = _record(
            ctx,
            ContextMarkedEvent(
                agent_id=ctx.agent_id,
                parent_id=ctx.parent_id,
                target_seq=seq,
                kind="explicit",
                reason=f"模型显式标记（{call_id}）：{reason}",
                paths=(),
                source="model",
            ),
        )
        if stamped is None:
            return ToolResult(
                content="标记未记录：当前没有日志记账出口（上下文工具未接线）。",
                is_error=True,
            )
        return ToolResult(
            content=(
                f"已标记 {call_id}（seq={seq}）为不再需要（{reason}）。"
                "标记只是记账，不会立刻删内容——真正跳过发生在清扫时。"
            ),
            metadata={"marked_seq": seq, "tool_call_id": call_id},
        )

    return Tool(
        name="mark_context",
        description=(
            "标记一次历史工具调用的结果不再需要（只记账，不删除）。"
            "适用于你已经读过、并且确认后面不会再用到的工具输出。"
            "用你发起那次调用时的 tool_call_id 指认它。"
            "标记后内容仍在日志里；真正从请求里跳过发生在清扫时。"
        ),
        parameters=MARK_CONTEXT_SCHEMA,
        execute=execute,
        # 声明事实：纯记账，不碰文件系统也不起进程——边界内零打扰。
        access=ToolAccess(action="read"),
    )


def make_sweep_context_tool() -> Tool:
    """构造 ``sweep_context``：模型请求清扫已标记的条目。"""

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        raw_ids = args["tool_call_ids"]
        reason = str(args["reason"])
        if not isinstance(raw_ids, list) or not raw_ids:
            return ToolResult(content="错误：tool_call_ids 不能为空。", is_error=True)

        resolved: list[int] = []
        unknown: list[str] = []
        for raw in raw_ids:
            call_id = str(raw)
            seq, error = _resolve(ctx, call_id)
            if error is not None or seq is None:
                unknown.append(call_id)
            else:
                resolved.append(seq)
        if unknown:
            # 一个都不请求：模型可能把 id 记混了，猜着扫一半比不扫更糟。
            return ToolResult(
                content=(
                    "清扫请求未记录：找不到这些 tool_call_id 对应的工具结果——"
                    + "、".join(unknown)
                    + "。请用你发起那次工具调用时的 id；一个都没扫。"
                ),
                is_error=True,
            )

        seqs = tuple(sorted(set(resolved)))
        stamped = _record(
            ctx,
            SweepRequestedEvent(
                agent_id=ctx.agent_id,
                parent_id=ctx.parent_id,
                requested_seqs=seqs,
                reason=reason,
            ),
        )
        if stamped is None:
            return ToolResult(
                content="清扫请求未记录：当前没有日志记账出口（上下文工具未接线）。",
                is_error=True,
            )
        return ToolResult(
            content=(
                f"已请求清扫 {len(seqs)} 条（{'、'.join(str(s) for s in seqs)}）。"
                "清扫请求会在下一次装配时兑现：暂停期间不扫。"
                "原始事件仍在日志里。"
            ),
            metadata={"requested_seqs": seqs},
        )

    return Tool(
        name="sweep_context",
        description=(
            "请求清扫指定的工具结果，让之后的请求不再带上它们（原始日志不删，可回溯）。"
            "用你发起那次调用时的 tool_call_id 指认；只点名你确认不再需要的条目——"
            "拿不准就先别清，压缩是不可逆的信息损失。"
        ),
        parameters=SWEEP_CONTEXT_SCHEMA,
        execute=execute,
        access=ToolAccess(action="read"),
    )
