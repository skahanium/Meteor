"""恢复：从落盘日志重建一个可继续对话的智能体句柄（M2-4）。

**恢复 = 重新读日志 + 一次不变量校验 + 换回句柄**，没有别的动作。
不"修好"日志、不重建消息数组、不猜测缺失的部分——日志是唯一事实来源
（ADR-0008），恢复只是把它读回来再投影。

为什么放在 ``agent/`` 而不是 ``context/``：``restore_agent`` 要构造
``AgentHandle``，而 ``context/`` 按分层纪律不得导入 ``agent/``（架构守卫会拦）。
校验函数 ``validate_log`` 留在 ``context/recovery.py``，那里它只依赖日志层。

**恢复后投影等价**是 M2 的最高验收标准：多轮多工具会话落盘后由新进程读回，
投影出的 ``ModelRequest`` 与原进程逐字段相同。这条成立，"日志是唯一事实来源"
才不是一句口号——本模块的测试用逐字段相等来断言它。

返回值 ``RestoredAgent`` 显式持有打开的 ``FileSessionLog``（供 ``with`` 或
``.close()`` 关闭），同时附带恢复时的 ``problems`` 与 ``warnings`` 便于上层展示。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.context.assembler import (
    CompactingAssembler,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.log import FileSessionLog
from meteor.context.recovery import validate_log
from meteor.model.base import ModelProvider
from meteor.session import (
    SessionInfo,
    ensure_session_temp_dir,
    ensure_snapshot_dir,
    migrate_legacy_temp_dir,
    session_temp_dir,
)
from meteor.tools.base import ToolRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import AgentSpec, AssistantMessageEvent, Boundary, PriceTable

__all__ = ["RecoveryError", "RestoredAgent", "restore_agent"]


class RecoveryError(Exception):
    """恢复失败：日志文件缺失、指定的智能体不在日志里，或严格模式下校验发现问题。

    携带 ``problems``：校验器报告的全部问题，便于调用方一次性展示，
    而不是只看到第一条。
    """

    def __init__(self, message: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems


@dataclass(frozen=True)
class RestoredAgent:
    """恢复出的句柄与它打开的日志文件。

    ``restore_agent`` 打开的是一个**真实的文件句柄**，必须有明确的关闭途径；
    而 ``AgentHandle.log`` 声明为 ``EventLog`` 协议（只有 append / 读两侧），
    刻意不暴露 ``close``——日志的所有权属于创建它的人。

    把关闭动作放在这里而不是往 ``EventLog`` 协议上加 ``close``：
    协议是"只追加可读"的最小接缝，``InMemoryLog`` 根本没有可关的东西。
    恢复方要的是"我开的文件我关"，用 ``with`` 表达最直接。
    """

    agent: AgentHandle
    log: FileSessionLog
    #: 会话身份（来自 ``session.json``）——**不是** ``agent.id``。
    #: 多智能体日志里一个会话含多个智能体，两者不能混用。
    session_id: str
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def agent_id(self) -> str:
        """恢复出的智能体 id（``AgentHandle.id`` 的简写）。"""
        return self.agent.id

    def close(self) -> None:
        """刷盘并关闭日志文件（重复调用安全）。"""
        self.log.close()

    def __enter__(self) -> AgentHandle:
        return self.agent

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def restore_agent(
    info: SessionInfo,
    *,
    model: ModelProvider,
    tools: ToolRegistry,
    spec: AgentSpec | None = None,
    agent_id: str = "root",
    events: EventStream | None = None,
    assembler: ContextAssembler | None = None,
    max_output_chars: int | None = None,
    full_output_dir: Path | None = None,
    prices: PriceTable | None = None,
    strict: bool = True,
    allow_truncated_tail: bool = True,
) -> RestoredAgent:
    """读会话日志 → 校验不变量 → 返回可直接继续对话的 ``AgentHandle``。

    恢复出的句柄用 ``FileSessionLog`` 打开**同一个**日志文件，因此新事件的
    ``seq`` 自动接在已有最大序号之后（``FileSessionLog`` 打开时续接）。

    Args:
        info: 会话身份（``meteor.session.load_session`` 的结果）。
        model: 模型提供者（恢复不关心它是哪个实现）。
        tools: 工具注册表。
        spec: 智能体规格；缺省时用 ``session.json`` 记录的 model / workspace 重建，
            保证恢复后的配置与建会话时一致。
        agent_id: 要恢复哪个智能体的对话（多智能体日志里按 id 取子树）。
        events: 事件流；缺省新建一个空流（前端随后订阅它）。
        assembler: 上下文投影器；缺省用**带压缩的** ``CompactingAssembler``
            （与 ``AgentHandle`` 默认一致）——必须与原进程用同一个配置，
            否则恢复后的压缩行为会漂移。要"只投影不压缩"显式传
            ``DefaultContextAssembler()``。
        max_output_chars: 工具输出总上限；``None`` 按类型自动分档（M4-6）。
        full_output_dir: 完整输出落盘目录；缺省用会话私有临时目录
            ``<state_dir>/tmp/<session_id>``（M5-8 按 ADR-0018 迁移；旧会话的
            ``<session>/tmp`` 会在恢复时迁移并写入 ``warnings``）。
        prices: 估算价目表（M5-6）；恢复会话时显式传入，否则 ``max_cost`` 不生效。
        strict: 为真时校验发现问题就拒绝恢复并抛 ``RecoveryError``；
            为假时照常恢复，把问题留给调用方自己看。
        allow_truncated_tail: 为真（默认）时接受"尾部半行被丢弃"——
            半行是崩溃的正常产物，ADR-0017 明确它不算数据损坏；
            为假时只要打开日志产生了 ``warnings`` 就拒绝恢复，
            适合"我要一份完整历史，缺一条都不行"的场景。

    Returns:
        ``RestoredAgent``：``.agent`` 是可继续对话的句柄（``add_user_message()``
        之后直接 ``run_agent()``），``.close()`` 或 ``with`` 关闭日志文件，
        ``.problems`` / ``.warnings`` 是恢复时看到的诊断信息。

    Raises:
        RecoveryError: 日志文件缺失；或日志里没有 ``agent_id`` 的任何事件
            （多半是 id 写错，静默恢复出一个空会话更难查）；
            或 ``strict`` 且校验发现问题。
        meteor.context.log.SessionLogError: 日志格式版本不匹配或中间行损坏
            ——这两类是真损坏，**不**受 ``strict`` 影响，一律拒绝。
    """
    events_path = Path(info.events_path)
    if not events_path.is_file():
        raise RecoveryError(f"会话 {info.session_id!r} 没有事件日志文件：{events_path}")

    # 打开即修复尾部半行并读入内存镜像；格式不匹配与中间行损坏在这里直接抛，
    # 不受 strict 影响——真损坏没有"带病继续"的选项。
    log = FileSessionLog(events_path, create=False)

    try:
        if log.warnings and not allow_truncated_tail:
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志不完整，拒绝恢复"
                + "（传 allow_truncated_tail=True 可接受丢弃尾部半行）：\n"
                + "\n".join(f"  - {item}" for item in log.warnings)
            )
        problems = validate_log(log.all_events())
        if problems and strict:
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志校验发现 {len(problems)} 个问题，拒绝恢复"
                + "（传 strict=False 可忽略并继续）：\n"
                + "\n".join(f"  - {item}" for item in problems),
                problems=tuple(problems),
            )
        if len(log.all_events()) > 0 and not log.events_for(agent_id):
            raise RecoveryError(
                f"会话 {info.session_id!r} 的日志里没有智能体 {agent_id!r} 的任何事件"
                + f"（日志里有：{'、'.join(sorted({e.agent_id for e in log.all_events()}))}）"
            )
    except BaseException:
        # 校验失败时不能把打开的日志句柄泄漏给调用方。
        log.close()
        raise

    try:
        migration_warnings = migrate_legacy_temp_dir(info)
        # 旧会话（M5-8 之前）可能还没有新的 tmp/ 与 snapshots/ 目录：按需创建、0o700。
        ensure_session_temp_dir(info)
        ensure_snapshot_dir(info)
    except BaseException:
        # 迁移/建目录失败也不能泄漏刚打开的日志句柄。
        log.close()
        raise

    handle = AgentHandle(
        id=agent_id,
        spec=spec if spec is not None else _spec_from_session(info, agent_id),
        model=model,
        tools=tools,
        log=log,
        events=events if events is not None else EventStream(),
        assembler=(
            assembler
            if assembler is not None
            else CompactingAssembler(inner=DefaultContextAssembler())
        ),
        max_output_chars=max_output_chars,
        full_output_dir=full_output_dir if full_output_dir is not None else session_temp_dir(info),
        prices=prices,
        snapshot_store=SnapshotStore(info.snapshot_dir),
    )
    # 恢复累计步数：让 snapshot().step 与兜底 tool_call_id 接续历史，而不是归零。
    handle.step = sum(
        1 for event in log.events_for(agent_id) if isinstance(event, AssistantMessageEvent)
    )
    return RestoredAgent(
        agent=handle,
        log=log,
        session_id=info.session_id,
        problems=tuple(problems),
        warnings=tuple(log.warnings) + migration_warnings,
    )


def _spec_from_session(info: SessionInfo, agent_id: str) -> AgentSpec:
    """按 ``session.json`` 记录的 model / workspace 重建智能体规格。

    恢复时调用方常常只带了模型与工具，没有原进程的 ``AgentSpec``；
    用会话元信息重建，配置才不会悄悄变样（model 与工作区都是恢复的依据）。
    预算等运行期参数不在元信息里，取 ``AgentSpec`` 的默认值。
    """
    return AgentSpec(
        name=agent_id,
        model=info.model,
        boundary=Boundary(workspace=info.workspace),
    )
