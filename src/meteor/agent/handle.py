"""智能体运行期句柄（AgentHandle）与单轮执行结果（RunResult）。

``AgentSpec``（在 ``types.py``）是静态声明；``AgentHandle``（在这里）把规格与运行期
协作对象（模型、工具表、事件日志、上下文装配器、事件流、取消令牌）绑定在一起，
作为 ``run_agent(agent)`` 的唯一核心参数（原则 6 / ADR-0004）。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from meteor.agent.cleanup import CleanupRegistry
from meteor.agent.events import EventStream, build_snapshot
from meteor.agent.undo import (
    UndoOutcome,
    apply_undo,
    plan_undo,
    undo_notice,
)
from meteor.cancel import CancelToken
from meteor.context.assembler import (
    CompactingAssembler,
    ContextAssembler,
    DefaultContextAssembler,
)
from meteor.context.log import EventLog, InMemoryLog
from meteor.hooks.base import HookRegistry
from meteor.model.base import ModelProvider
from meteor.tools.base import ToolRegistry
from meteor.tools.snapshot import SnapshotStore
from meteor.types import (
    AgentSnapshot,
    AgentSpec,
    AgentStatus,
    HarnessMessageEvent,
    InboxMessage,
    LogEvent,
    Message,
    PriceTable,
    ToolResultEvent,
    UndoEvent,
    Usage,
    UserMessageEvent,
)

__all__ = ["AgentHandle", "RunResult"]

_E = TypeVar("_E", bound=LogEvent)


def _default_assembler() -> ContextAssembler:
    """默认投影器：带压缩（标记 → 活锁检测 → 清扫）。

    包一层函数而不是直接 ``default_factory=CompactingAssembler``：
    ``CompactingAssembler`` 有必填字段 ``inner``，不能当无参工厂用。
    """
    return CompactingAssembler(inner=DefaultContextAssembler())


@dataclass(frozen=True)
class RunResult:
    """一次 ``run_agent`` 调用的最终结果摘要。"""

    turn_id: str
    text: str
    finish_reason: str
    steps: int
    usage: Usage
    cancelled: bool = False


@dataclass
class AgentHandle:
    """运行中的单个智能体（单智能体 = 树里只有一个节点）。"""

    id: str
    spec: AgentSpec
    model: ModelProvider
    tools: ToolRegistry
    parent_id: str | None = None
    log: EventLog = field(default_factory=InMemoryLog)
    #: 上下文投影器。**默认带压缩**（``CompactingAssembler``，M4-4/M4-5）：
    #: 标记、活锁检测与清扫都在 ``assemble()`` 里触发，循环不感知（原则 1）。
    #: 要"只投影不压缩"就显式传 ``DefaultContextAssembler()``。
    assembler: ContextAssembler = field(default_factory=_default_assembler)
    events: EventStream = field(default_factory=EventStream)
    cancel: CancelToken = field(default_factory=CancelToken)
    #: 工具输出总上限。``None``（默认）= 按输出类型自动分档（M4-6）；
    #: 显式正整数会覆盖分档，统一所有输出的上限。
    max_output_chars: int | None = None
    #: 截断时完整输出的落盘目录（会话私有临时目录）；``None`` = 不落盘，
    #: 截断提示里不给"完整内容在哪"。文件会话由 session_wiring 接到
    #: ``<state_dir>/tmp/<session_id>``（M5-8 按 ADR-0018 迁移）。
    full_output_dir: Path | None = None
    #: 权限判定器（M3）。``None`` 表示判定未接线——管道会跳过判定。
    #: 由装配处（CLI / session_wiring）构造，循环只负责传下去。
    engine: Any | None = None
    #: 审批回答者（M3-4）。``None`` 等价于没有回答者：``ask`` 一律拒绝。
    approver: Any | None = None
    #: 价目表（M5-5/M5-6）：提供时 ``max_cost`` 才生效；``None`` = 只记 token 不算钱。
    prices: PriceTable | None = None
    #: 写前快照存储（M5-9）：由会话接线注入 ``<state_dir>/snapshots/<session_id>/``；
    #: ``None`` 时写原语不拍快照，行为与 M4 一致。
    snapshot_store: SnapshotStore | None = None
    #: 沙箱状态（M6-2）：探测结论 + 实际生效的提供者，由装配处注入；
    #: ``None`` = 沙箱未接线——横幅必须按"未知"处理，**不能**声称第 2 级。
    #: 声明为 ``Any`` 与 ``engine`` / ``approver`` 同款：句柄不反向依赖 ``sandbox/``。
    sandbox: Any | None = None
    #: 钩子注册表（M6-6）。默认空表——``fire`` 直接返回空元组，循环与管道不必判空。
    #: 与 ``engine`` / ``approver`` 不同，这里**直接依赖** ``hooks/``：``agent/`` 允许依赖它。
    hooks: HookRegistry = field(default_factory=HookRegistry)
    #: MCP 运行时（M6-12）：启动起来的服务器客户端集合；由装配处注入，会话结束时关掉。
    #: 声明为 ``Any`` 与 ``sandbox`` 同款：句柄不反向依赖 ``mcp/``。
    mcp: Any | None = None
    #: 资源清理登记簿（M5-7）：会话关闭与协作取消时执行已登记的清理回调。
    cleanup: CleanupRegistry = field(default_factory=CleanupRegistry)
    #: 父句柄（M7-3，**树结构**）：由 ``agent/tree.py`` 的 ``spawn_child`` 接上。
    #: 只存引用、不参与比较与 ``repr``（父子互指会让 ``repr`` 无限递归）。
    #: ``None`` = 根节点（或树尚未接上）。
    parent: Any | None = field(default=None, repr=False, compare=False)
    #: 直接子句柄（M7-3）：按派生顺序。存句柄而不是 id——树没有全局注册表，
    #: 父子指针本身就能遍历（见 ``agent/tree.py``）。
    children: list[Any] = field(default_factory=list, repr=False, compare=False)
    #: 在树里的深度（M7-3）：根为 0，子 = 父 + 1。由 ``spawn_child`` 维护。
    depth: int = 0
    #: 本轮由父链托管的 turn 边界（M7-9）：``(祖先 id, 祖先的 parent_id, host turn_id)``，
    #: 按开启顺序记；轮次结束时由 ``agent/cleanup.py`` 按相反顺序收尾。只有非根智能体在
    #: 没有祖先 turn 开着时续写（恢复 / 分叉出的子智能体直接对话）才会用到。
    host_turns: list[tuple[str, str | None, str]] = field(
        default_factory=list, repr=False, compare=False
    )
    #: 树级预算（M7-4）：整棵子树（根 + 全部后代）共用的累计上限（``max_tokens`` /
    #: ``max_cost``；``max_steps`` 不参与树级判定——它是每节点每轮的）。``None`` = 未设置：
    #: 此时**根**用自己 spec 的预算当树级总量（根 = 树的会话累计账本），子的树级上限
    #: 由 ``spawn_child`` 从父继承。
    tree_budget: Any | None = None
    #: 收件箱（M7-6）：用户的转向与子智能体的返回。非持久运行期队列——
    #: 循环在下一次装配前由 ``agent/steering.py::drain_steering`` 取出并落成日志事件。
    inbox: deque[InboxMessage] = field(default_factory=deque, repr=False, compare=False)
    #: 本会话创建的私有写目录（M7-7，仅根句柄使用）：子智能体结束时目录保留
    #: 供父智能体审查 / 合并，会话关闭时由 ``cleanup_private_dirs`` 统一清理。
    private_dirs: list[Path] = field(default_factory=list, repr=False, compare=False)
    #: 本会话创建的工程档 worktree（M7-8，仅根句柄使用）：父智能体合并 / 放弃或
    #: 会话关闭时清理；异常中断后的孤儿在会话启动与下次创建前回收。
    worktrees: list[Path] = field(default_factory=list, repr=False, compare=False)
    #: 审批锁（M7-11，仅根句柄使用）：整棵树共用一把，并行子智能体的 ``ask`` 也必须串行
    #: （否则提示叠在一起，人不知道自己批的是哪一次）。由 ``agent.tree.shared_approval_lock``
    #: 惰性创建；``None`` = 还没有智能体请求过审批。
    approval_lock: Any | None = field(default=None, repr=False, compare=False)
    #: 自造工具 L2 的会话级账本（M7-13，仅根句柄使用）：注册了哪些工具、谁造的、
    #: 上次被调用是哪一轮。由 ``agent/self_built.py`` 惰性创建；``None`` = 本会话还没有
    #: 注册过任何自造工具。**不进日志、不随恢复 / 分叉重建**——恢复出来的会话要重新注册。
    self_built: Any | None = field(default=None, repr=False, compare=False)
    #: 已被父回收、但自己的 turn 还没结束时要补记的 ``AgentFinishedEvent`` 原因
    #: （M7 审查：取消一个正在跑的子智能体时，结束事件必须排在它自己的收尾事件**之后**，
    #: 不能先宣告"结束了"再冒出三条它的事件）。turn 收尾时由 ``agent/cleanup.py`` 补记。
    pending_finish_reason: str | None = field(default=None, repr=False, compare=False)
    #: 恢复时被接回树上、但上次会话没跑完的子节点（``agent/recovery.py``）：
    #: 根的下一轮正常结束时由 ``agent/cleanup.py`` 按"父结束则子必须结束"收尾。
    recovered_incomplete: bool = field(default=False, repr=False, compare=False)

    status: AgentStatus = field(default="idle", init=False)
    step: int = field(default=0, init=False)
    active_tool_calls: tuple[str, ...] = field(default=(), init=False)
    _cleanup_unsubscribe: Callable[[], None] | None = field(
        default=None, init=False, repr=False, compare=False
    )
    #: 回收子节点的实现（M7-3）：``spawn_child`` 在接上父子引用时挂上
    #: （实现是 ``agent/tree.py`` 的 ``discard_children``；句柄自己不导入 tree，
    #: 免得与 ``tree.py`` 的 ``spawn_child`` 形成导入环）。
    reap_hook: Callable[[str], None] | None = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self.attach_cleanup()

    def attach_cleanup(self) -> None:
        """把资源清理登记簿挂到当前取消令牌上（M5-7：生产使用 ``on_cancel``）。"""
        if self._cleanup_unsubscribe is not None:
            self._cleanup_unsubscribe()
        self._cleanup_unsubscribe = self.cleanup.attach(self.cancel)

    def replace_cancel(self, token: CancelToken | None = None) -> CancelToken:
        """换一个新的取消令牌（下一轮对话用），并重新挂接清理回调。

        直接给 ``agent.cancel`` 赋新令牌会丢失 ``on_cancel`` 挂载；前端每轮重置令牌时
        走这里，保证取消时资源清理依旧生效。
        """
        self.cancel = token if token is not None else CancelToken()
        self.attach_cleanup()
        if self.reap_hook is not None:
            # 换令牌后父取消仍要回收子树（与 attach_cleanup 同一条纪律）。
            self.cancel.on_cancel(
                lambda _reason, _agent=self: _agent.reap_children("cancelled")
            )
        return self.cancel

    def reap_children(self, reason: str = "cancelled") -> None:
        """回收仍在树上的子节点（M7-3：父结束则子必须结束）。

        具体实现由 ``agent/tree.py`` 的 ``spawn_child`` 接到 ``reap_hook`` 上
        （取消令牌、摘掉父子引用、记 ``AgentFinishedEvent``）；没有子节点的单节点
        句柄是空操作。
        """
        hook = self.reap_hook
        if hook is not None and self.children:
            hook(reason)

    def record(self, event: _E) -> _E:
        """先记日志再发事件，保证日志序号与对外事件严格一致。"""
        stamped = self.log.append(event)
        self.events.emit(stamped)
        return stamped

    @property
    def sandbox_provider(self) -> Any | None:
        """实际生效的沙箱提供者（未接线时为 ``None``）。

        循环把它传给 ``ToolContext.sandbox``——``bash`` 据此决定要不要包一层。
        用 ``getattr`` 取 ``provider``：句柄不反向依赖 ``sandbox/`` 的类型
        （与 ``engine`` / ``approver`` 字段同款）。
        """
        return getattr(self.sandbox, "provider", None)

    def resolve_result_seq(self, tool_call_id: str) -> int | None:
        """只读：某个 ``tool_call_id`` 的工具结果在日志里的序号（找不到返回 ``None``）。

        模型只知道自己的 ``tool_call_id``；上下文控制原语靠这个方法把它翻译成
        日志序号。**只读、纯查表**——不改日志、不缓存，每次扫一遍本智能体的事件。
        """
        for event in self.log.events_for(self.id):
            if isinstance(event, ToolResultEvent) and event.result.tool_call_id == tool_call_id:
                return event.seq
        return None

    def add_user_message(self, text: str) -> UserMessageEvent:
        """向会话日志写入一条用户输入事件并广播给前端。"""
        return self.record(
            UserMessageEvent(
                agent_id=self.id,
                parent_id=self.parent_id,
                message=Message.user(text),
            )
        )

    def steer(self, text: str) -> InboxMessage:
        """把一条用户转向消息放进收件箱（M7-6）。

        转向消息不会立刻落账：由循环在下一次装配前调用 ``drain_steering`` 插入
        **当前这一轮**（不打断工具调用及其 ``tool_call_id`` 配对）。
        """
        if not text.strip():
            raise ValueError("转向消息不能为空")
        message = InboxMessage(kind="steering", text=text)
        self.inbox.append(message)
        return message

    def deliver_child_return(self, child_id: str, text: str) -> InboxMessage:
        """把子智能体的返回放进父的收件箱（M7-6）。

        返回进入**父**的上下文（由 ``drain_steering`` 落成父日志上的
        ``HarnessMessageEvent``），**不会**进入子智能体自己的上下文。
        """
        message = InboxMessage(kind="child_return", text=text, source_id=child_id)
        self.inbox.append(message)
        return message

    def snapshot(self) -> AgentSnapshot:
        """生成当前智能体状态快照（ADR-0011 要求 3）。"""
        return build_snapshot(
            agent_id=self.id,
            parent_id=self.parent_id,
            name=self.spec.name,
            log=self.log,
            status=self.status,
            step=self.step,
            active_tool_calls=self.active_tool_calls,
        )

    def undo(
        self,
        *,
        until_seq: int | None = None,
        last_n: int | None = None,
        reason: str | None = None,
    ) -> UndoOutcome:
        """逆序撤销已发生的写副作用，**只追加**一条 ``UndoEvent``（M5-10）。

        规划只读本智能体的事件流（纯函数、确定性）；还原用 ``snapshot_store``
        （``None`` 时所有可还原项记为失败）。历史前缀一条不改。确有文件被还原时，
        再追加一条 ``HarnessMessageEvent`` 告诉模型磁盘内容变了——它上下文里的
        "已写入"工具结果不再成立。
        """
        events = self.log.events_for(self.id)
        plan = plan_undo(events, until_seq=until_seq, last_n=last_n)
        outcome = apply_undo(
            self.snapshot_store,
            plan,
            ran_by=self.id,
        )
        why = reason if reason is not None else outcome.reason
        stamped = self.record(
            UndoEvent(
                agent_id=self.id,
                parent_id=self.parent_id,
                restored=outcome.restored_seqs,
                skipped=outcome.skipped_seqs,
                paths=outcome.paths,
                skip_reasons=outcome.skip_reasons,
                reason=why,
            )
        )
        notice = undo_notice(outcome)
        if notice is not None:
            self.record(
                HarnessMessageEvent(
                    agent_id=self.id,
                    parent_id=self.parent_id,
                    message=Message.harness(notice),
                )
            )
        return UndoOutcome(
            plan=outcome.plan,
            restored=outcome.restored,
            skipped=outcome.skipped,
            failed=outcome.failed,
            conflicted=outcome.conflicted,
            paths=outcome.paths,
            ran_by=outcome.ran_by,
            reason=why,
            event=stamped,
        )
