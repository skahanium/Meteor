"""沙箱接线：解析状态、装到句柄、降级时记一条事件（M6-2）。

与 ``wire_permissions`` 同款"构造后装配"：句柄造好之后调一次 ``wire_sandbox()``，
不给每个构造点加参数。

**降级不是错误**——会话照常进行。但必须留痕：ADR-0007 的代价第三条点名的失败模式
是"以为有沙箱其实没有"，所以只要生效级别是第 1 级，就往日志里记一条
``SandboxDegradedEvent``（原因写清楚），横幅也如实说明。
"""

from __future__ import annotations

from meteor.agent.handle import AgentHandle
from meteor.sandbox import SandboxStatus, resolve_sandbox
from meteor.types import SandboxDegradedEvent

__all__ = ["wire_sandbox"]


def wire_sandbox(agent: AgentHandle, status: SandboxStatus | None = None) -> SandboxStatus:
    """给句柄装上沙箱状态；生效级别是第 1 级时记一条降级事件。

    Args:
        agent: 刚构造好的句柄（新建 / 恢复 / 分叉 / 内存入口都要调）。
        status: 注入已解析的状态（测试用）；``None`` 时真的探测一次。

    Returns:
        实际生效的 ``SandboxStatus``——调用方可以据此渲染横幅。
    """
    resolved = resolve_sandbox() if status is None else status
    agent.sandbox = resolved
    if resolved.level == 1:
        agent.record(
            SandboxDegradedEvent(
                agent_id=agent.id,
                parent_id=agent.parent_id,
                platform=resolved.probe.platform,
                reason=resolved.reason,
                level=resolved.level,
            )
        )
    return resolved
