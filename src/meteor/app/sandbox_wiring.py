"""沙箱接线：解析状态、装到句柄、降级时记一条事件（M6-2 / M7-14）。

与 ``wire_permissions`` 同款"构造后装配"：句柄造好之后调一次 ``wire_sandbox()``，
不给每个构造点加参数。

**降级不是错误**——会话照常进行。但必须留痕：ADR-0007 的代价第三条点名的失败模式
是"以为有沙箱其实没有"，所以只要**生效级别低于要求的级别**（第 1 级，或要求第 3 级
隔离环境而拿不到），就往日志里记一条 ``SandboxDegradedEvent``（原因写清楚），
横幅也如实说明。

默认会话**不要求**第 3 级（隔离环境本阶段未实装），所以"第 3 级未实装"本身不记降级
事件——记了就是谎报；横幅仍然如实说明第 3 级没有实装。
"""

from __future__ import annotations

from dataclasses import replace

from meteor.agent.handle import AgentHandle
from meteor.sandbox import SandboxStatus, resolve_sandbox
from meteor.types import SandboxDegradedEvent

__all__ = ["wire_sandbox"]


def wire_sandbox(
    agent: AgentHandle,
    status: SandboxStatus | None = None,
    *,
    require_isolation: bool = False,
) -> SandboxStatus:
    """给句柄装上沙箱状态；发生降级时记一条事件。

    Args:
        agent: 刚构造好的句柄（新建 / 恢复 / 分叉 / 内存入口都要调）。
        status: 注入已解析的状态（测试用）；``None`` 时真的探测一次。
        require_isolation: 本次会话是否**要求**第 3 级隔离环境（M7-14）。
            要求而拿不到会记一条降级事件；默认不要求，行为与 M6 完全一致。

    Returns:
        实际生效的 ``SandboxStatus``——调用方可以据此渲染横幅。
    """
    if status is not None:
        # 显式要求不能被注入的状态**静默吃掉**：按要求重建一份（否则调用方以为
        # "我要求了隔离环境"，实际既不生效也不留痕）。
        resolved = (
            replace(status, require_isolation=True)
            if require_isolation and not status.require_isolation
            else status
        )
    elif require_isolation:
        resolved = resolve_sandbox(require_isolation=True)
    else:
        # 默认路径**不传任何参数**：既有装配处与测试的 monkeypatch 都按无参调用。
        resolved = resolve_sandbox()
    agent.sandbox = resolved
    if resolved.degraded:
        agent.record(
            SandboxDegradedEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                platform=resolved.probe.platform,
                reason=resolved.degradation_reason,
                level=resolved.level,
            )
        )
    return resolved
