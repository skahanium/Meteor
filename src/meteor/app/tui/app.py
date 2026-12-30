"""Textual TUI：四件套 + 命令行（M7-10 骨架 → M7-11 面板 → M7-12 命令）。

ADR-0011 的三条硬约束在这里立住：

1. **核心只通过事件流对外说话**——只用 ``EventStream.add_listener``（经 ``EventPump``）、
   ``tree_snapshot`` 与 ``agent/budget.py`` 的日志投影，不读核心的私有属性、不碰会话日志实现类；
2. **事件自描述**——每条事件带 ``agent_id`` / ``parent_id``，面板按 ``agent_id`` 归类；
3. **审批异步、非阻塞**——``QueueApprover`` 的 ``ask`` 等待期间事件泵照常工作，
   待批准队列由 ``approval_requested`` / ``approval_resolved`` 事件与审批器队列驱动。

四件套：

* **智能体树**（``#tree``）：从 ``tree_snapshot`` 渲染——谁在跑、父子关系、深度；
  挂载时重放全貌，之后只在树变化（派生 / 结束 / turn）时刷新；
* **可折叠的子智能体面板**（``#agents``）：根默认展开、子智能体默认折叠——折叠时不刷屏，
  展开才看细节（``Ctrl-O`` 切换全部子面板，或点标题单独切换）。折叠状态是前端状态，
  重连时从树级快照重建；
* **待批准队列**（``#approvals``）：``F1`` 批准队头、``F2`` 拒绝队头（输入框始终聚焦，
  可打印字符会进输入框，所以用功能键）；
* **预算仪表**（``#budget``）：树级总量 + 每节点用量，数字直接来自 ``project_tree_budget`` /
  ``project_budget``（与账本同一份投影，不另算一套）；只在事件到达时刷新，不轮询。

命令行（``#prompt``）承接 REPL 的全部命令（见 ``commands.py``）。两态 Ctrl-C：运行态第一次
协作取消、第二次强制中断（复用 ``app/turn.py`` 的 ``TurnSignals``）；输入态清空当前行，
退出靠 ``/exit`` / Ctrl-Q / Ctrl-D。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from meteor.agent.budget import project_budget, project_tree_budget, tree_budget_of
from meteor.agent.events import EventStream
from meteor.agent.handle import AgentHandle
from meteor.agent.tree import tree_snapshot
from meteor.app.tui.approver import QueueApprover
from meteor.app.tui.commands import (
    fork_branch,
    help_lines,
    parse_command,
    sessions_lines,
    snapshot_lines,
    undo_lines,
)
from meteor.app.tui.keys_commands import (
    KEYS_USAGE,
    KeysSetRequest,
    keys_list_lines,
    parse_keys_set,
)
from meteor.app.model_wiring import ModelStack, replace_model_stack
from meteor.config import Config, apply_profile
from meteor.credentials import CredentialsError, KeysStore, ProfileSettings
from meteor.app.tui.turn_runner import run_tui_turn
from meteor.app.tui.pump import EventBatch, EventPump
from meteor.app.turn import TurnSignals
from meteor.cancel import CancelToken
from meteor.model.base import ModelError
from meteor.session import SessionInfo
from meteor.types import (
    AgentEvent,
    AgentFinishedEvent,
    AgentSpawnedEvent,
    AgentStatus,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    AssistantMessageEvent,
    Budget,
    ErrorEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolCallStartedEvent,
    ToolResultEvent,
    TurnFinishedEvent,
    TurnStartedEvent,
    TreeNodeSnapshot,
)
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Collapsible, Footer, Header, Input, RichLog, Static

__all__ = [
    "ApprovalChanged",
    "MeteorApp",
    "render_approvals",
    "render_budget",
    "render_tree_snapshot",
]

_STATUS_TEXT: dict[str, str] = {
    "idle": "空闲",
    "running": "运行中",
    "waiting_approval": "等待批准",
    "completed": "已完成",
    "error": "出错",
    "cancelled": "已取消",
}



#: 前端最多保留多少条事件（``received`` / 每个智能体各一份上限）。
MAX_RETAINED_EVENTS = 20_000
#: 每个面板最多保留多少行历史（流式增量按行累积）。
MAX_PANEL_LINES = 2_000


class ApprovalChanged(Message):
    """待批准队列变了（入队 / 回答 / 清空）——只用于让界面刷新，没有载荷。

    必须是**顶层** ``Message`` 子类：Textual 按类名生成处理器名 ``on_approval_changed``，
    并会沿 MRO 分发——继承 ``EventBatch`` 会让它误入 ``on_event_batch``。
    """


class _PromptInput(Input):
    """在**按键事件当场**提交并清空输入框——真实终端里连续输入才不会串行。

    Textual 的 ``enter → submit`` 绑定不是输入框自己处理的：按键冒泡到屏幕之后才触发动作，
    所以手快、粘贴、连按回车时，动作跑在后续按键**之后**，那时输入框里已经是下一行的内容。
    实测（伪终端）``/snapshot`` 后紧跟 ``/exit`` 会被拼成未知命令 ``/snapshot/exit``、``/exit``
    失效；两句提问并成一条，第二句丢失。测试驱动逐键等待，所以只有真实终端暴露。

    这里在 ``_on_key`` 里当场提交（值取按键那一刻的内容）并拦住冒泡，绑定不会再触发第二次；
    多行粘贴整段插入（Textual 默认只取第一行，其余行直接丢弃）。
    """

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            await self.action_submit()
            return
        await super()._on_key(event)

    def _on_paste(self, event: events.Paste) -> None:
        event.stop()
        text = " ".join(event.text.splitlines())
        if not text:
            return
        selection = self.selection
        if selection.is_empty:
            self.insert_text_at_cursor(text)
        else:
            self.replace(text, *selection)

    async def action_submit(self) -> None:
        value = self.value
        self.value = ""
        validation_result = self.validate(value) if "submitted" in self.validate_on else None
        self.post_message(self.Submitted(self, value, validation_result))


@dataclass
class _Panel:
    """一个智能体的面板：可折叠容器 + 它的事件日志。

    内容先记进 ``history``（纯文本行）再刷到 ``log``：折叠时控件不可见、不渲染，
    但历史照常累积——展开就能看到全部细节，不会因为折叠而丢行。
    """

    collapsible: Collapsible
    log: Static
    parent_id: str | None
    history: list[str] = field(default_factory=list)
    #: 最后一行是否是流式文本（是则后续增量续写在同一行，不另起一行）。
    last_is_stream: bool = False
    #: 流式输出的缓冲（文本 / 推理增量攒着按批写入，不逐字刷屏）。
    stream: list[str] = field(default_factory=list)
    stream_kind: str = ""



def _trim_history(panel: _Panel) -> None:
    """面板历史只留最近 ``MAX_PANEL_LINES`` 行——折叠面板展开时看到的是最近输出，不是全部。"""
    if len(panel.history) > MAX_PANEL_LINES:
        del panel.history[: len(panel.history) - MAX_PANEL_LINES]

def _status_text(status: AgentStatus | str) -> str:
    return _STATUS_TEXT.get(status, status)


def render_tree_snapshot(
    nodes: tuple[TreeNodeSnapshot, ...], *, waiting: frozenset[str] | None = None
) -> str:
    """把树级快照渲染成缩进文本（根在前，子跟在各自父之后——先序）。"""
    waiting = waiting or frozenset()
    if not nodes:
        return "（没有智能体）"
    lines: list[str] = []
    for node in nodes:
        agent = node.agent
        indent = "    " * node.depth
        branch = "└─ " if node.depth else ""
        status = "waiting_approval" if agent.agent_id in waiting else agent.status
        lines.append(
            f"{indent}{branch}{agent.agent_id}（{agent.name} · 深度 {node.depth} · "
            + f"{_status_text(status)} · 第 {agent.step} 步）"
        )
    return "\n".join(lines)


def _find_node(root: AgentHandle, agent_id: str) -> AgentHandle | None:
    """在句柄树里按 id 找节点（只走公开的 ``children`` 指针）。"""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.id == agent_id:
            return node
        stack.extend(node.children)
    return None


def render_budget(root: AgentHandle, agent_ids: tuple[str, ...]) -> str:
    """预算仪表：树级总量一行 + 每个智能体一行，数字来自 ``agent/budget.py`` 的投影。"""
    tree = project_tree_budget(root.log, root.id, prices=root.prices)
    # 树级上限与判定（``check_stop``）同一口径：孤立句柄（父指针没接上的非根）不显示
    # 树级上限——显示一个实际不生效的上限比不显示更糟。
    limit = tree_budget_of(root)

    def used(steps: int, tokens: int, cost: float | None) -> str:
        parts = [f"步数 {steps}", f"tokens {tokens}"]
        if cost is not None:
            parts.append(f"成本 {cost:.4f}")
        return " · ".join(parts)

    def caps(tokens: int | None, cost: float | None) -> str:
        parts: list[str] = []
        if tokens is not None:
            parts.append(f"tokens≤{tokens}")
        if cost is not None:
            parts.append(f"成本≤{cost:g}")
        return f"（上限 {'、'.join(parts)}）" if parts else ""

    def limit_caps(budget: Budget | None) -> str:
        if budget is None:
            return ""
        return caps(budget.max_tokens, budget.max_cost)

    lines = [
        "预算 · 树级合计（根 = 会话累计账本）："
        + used(tree.steps, tree.tokens, tree.cost)
        + limit_caps(limit)
    ]
    for agent_id in agent_ids:
        ledger = project_budget(root.log, agent_id, prices=root.prices)
        node = _find_node(root, agent_id)
        lines.append(
            f"    {agent_id}：" + used(ledger.steps, ledger.tokens, ledger.cost)
            + limit_caps(node.spec.budget if node is not None else limit)
        )
    return "\n".join(lines)


def render_approvals(pending: tuple[object, ...]) -> str:
    """待批准队列：队头最先被 ``F1``（批准）/ ``F2``（拒绝）回答。"""
    if not pending:
        return "待批准：（无）"
    lines = ["待批准（F1 批准队头 / F2 拒绝队头）："]
    for index, item in enumerate(pending, start=1):
        request = getattr(item, "request", item)
        targets = "、".join(getattr(request, "targets", ()) or ())
        command = getattr(request, "command", None)
        detail = targets or (f"命令 {command}" if command else "（无具体值）")
        lines.append(
            f"    {index}. [{getattr(request, 'tool_name', '?')}] {getattr(request, 'action', '?')}"
            + f" {detail} —— {getattr(request, 'reason', '')}"
        )
    return "\n".join(lines)


class MeteorApp(App[None]):
    """Meteor 的终端界面：事件泵 + 四件套 + 命令行。"""

    CSS = """
    #body { height: 1fr; }
    #left { width: 1fr; min-width: 24; border-right: solid $secondary; padding: 0 1; }
    #tree { height: auto; }
    #budget { height: auto; color: $text-muted; }
    #approvals { height: auto; color: $warning; }
    #agents { width: 2fr; }
    .agent-panel { margin-bottom: 1; }
    #notices { height: 8; border: round $secondary; }
    #status { height: 1; color: $text-muted; }
    """

    BINDINGS = [
        # Textual 默认 ctrl+c → help_quit（只提示怎么退出），必须自己覆盖。
        Binding("ctrl+c", "cancel_turn", "取消 / 清空输入", priority=True),
        Binding("ctrl+q", "quit", "退出", priority=True),
        Binding("ctrl+d", "quit", "退出", priority=True),
        Binding("ctrl+o", "toggle_children", "展开 / 折叠子面板", priority=True),
        Binding("escape", "cancel_capture", "取消密钥输入", show=False, priority=True),
        # 输入框始终聚焦、可打印字符都会进输入框：批准 / 拒绝用功能键。
        Binding("f1", "approve", "批准队头"),
        Binding("f2", "deny", "拒绝队头"),
    ]

    def __init__(
        self,
        root: AgentHandle,
        *,
        stream: EventStream | None = None,
        approver: QueueApprover | None = None,
        session_info: SessionInfo | None = None,
        state_dir: Path | None = None,
        notices: tuple[str, ...] = (),
        config: Config | None = None,
        base_config: Config | None = None,
        keys_store: KeysStore | None = None,
    ) -> None:
        super().__init__()
        self.root = root
        self.stream = stream if stream is not None else root.events
        self.approver = approver
        self.session_info = session_info
        self.state_dir = state_dir
        #: 当前生效的配置（``/keys use`` 热切换后更新）。
        self.config = config
        #: 不含档案叠加的基础配置（热切换时以它为底重新叠加档案）。
        self.base_config = base_config if base_config is not None else config
        #: 密钥档案存储（``None`` = 未接线：``/keys`` 提示不可用）。
        self.keys_store = keys_store
        #: 正在等待用户输入 API Key 的 ``/keys set`` 请求（``None`` = 不在捕获态）。
        self._capture: KeysSetRequest | None = None
        #: 热切换创建、由本界面负责在退出时关闭的模型栈（不含调用方传入的初始栈）。
        self._owned_stacks: list[ModelStack] = []
        #: 启动时收到的通知（权限横幅、钩子横幅、恢复警告等），挂载时写进通知区。
        self.startup_notices = tuple(notices)
        self.pump = EventPump(self.stream, post=self._post_batch)
        #: 收到的全部事件（按到达顺序）。
        self.received: list[AgentEvent] = []
        #: 按 agent_id 归类的事件（事件自描述：靠 agent_id 分流，不猜）。
        self.by_agent: dict[str, list[AgentEvent]] = {}
        #: 各智能体当前打开的 turn（agent_id → turn_id），由 turn 事件推出。
        self.open_turns: dict[str, str] = {}
        #: 正在等批准的智能体（approval_requested 未被 approval_resolved 配对）。
        self.waiting: set[str] = set()
        self.batches = 0
        self.handled = 0
        self.cancel_requests = 0
        self.forced = 0
        self.snapshot_text = ""
        self._panels: dict[str, _Panel] = {}
        self._panel_order: list[str] = []
        #: 面板 id 的单调计数器（切分支后不复用旧 id，避免与尚未移除的控件撞 id）。
        self._panel_seq = 0
        #: 分支代数：``/fork`` 切分支时 +1；旧泵已入队但尚未处理的批次按代数丢弃。
        self._epoch = 0
        self._handled = asyncio.Event()
        self._turn_controller: TurnSignals | None = None
        #: 命令任务的引用（不留引用的话，异常只在事件循环关闭时以
        #: "Task exception was never retrieved" 出现，界面上什么都看不到）。
        self._tasks: set[asyncio.Task[None]] = set()
        # 只管理 TUI 内部通过 /fork 新打开的会话；调用方传入的初始句柄仍由调用方关闭。
        self._owned_fork: object | None = None
        #: 通知区的全部文本行（命令输出 / 横幅 / 提示），测试与审计可直接读。
        self.notices_history: list[str] = []

    # -- 同步原语（测试与上层用；pilot.pause() 不是确定性同步） -------------- #

    async def wait_handled(self, count: int) -> None:
        """等到累计处理的事件数达到 ``count``（计数 + ``asyncio.Event``，确定性）。"""
        while self.handled < count:
            self._handled.clear()
            await self._handled.wait()

    async def wait_for_event_type(self, event_type: str) -> AgentEvent:
        """等到第一条 ``event_type`` 类型的事件被处理并返回它。"""
        while True:
            for event in self.received:
                if event.event_type == event_type:
                    return event
            self._handled.clear()
            await self._handled.wait()

    def notice(self, line: str) -> None:
        """写一行通知（命令输出、横幅、提示）。"""
        self.notices_history.append(line)
        self.query_one("#notices", RichLog).write(line)

    def notice_lines(self, lines: list[str]) -> None:
        for line in lines:
            self.notice(line)

    @property
    def turn_running(self) -> bool:
        return self._turn_controller is not None

    def _busy(self) -> bool:
        """有轮次在跑：本界面发起的（有控制器），或调用方自己跑的（按事件推出的打开 turn）。"""
        return self._turn_controller is not None or bool(self.open_turns)

    # -- 生命周期 ------------------------------------------------------------ #

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield Static("", id="tree")
                yield Static("", id="budget")
                yield Static("", id="approvals")
            yield VerticalScroll(id="agents")
        yield RichLog(id="notices", markup=False, highlight=False, wrap=True)
        yield Static("", id="status")
        yield _PromptInput(placeholder="输入任务，或 /help 查看命令", id="prompt")
        yield Footer()

    def on_mount(self) -> None:
        # 启动时从树级快照恢复全貌（不只靠增量事件）。
        self.snapshot_text = render_tree_snapshot(tree_snapshot(self.root).nodes)
        self.query_one("#tree", Static).update(self.snapshot_text)
        self.refresh_budget()
        self.refresh_approvals()
        self.notice_lines(list(self.startup_notices))
        if self.approver is not None:
            self.approver.set_listener(self._on_approval_change)
        self.pump.start()
        self.query_one("#prompt", Input).focus()

    def on_unmount(self) -> None:
        # 退出：摘掉监听、投递干净尾巴；等待中的审批一律拒绝（否则 ask 永远挂着）。
        self.pump.stop()
        if self.approver is not None:
            self.approver.deny_all()
        if self._owned_fork is not None:
            close = getattr(self._owned_fork, "close", None)
            if callable(close):
                close()
            self._owned_fork = None
        self._capture = None

    # -- 事件泵的落点 -------------------------------------------------------- #

    def _on_approval_change(self) -> None:
        # 可能在任意线程被调 → post_message 是线程安全的入口。
        self.post_message(ApprovalChanged())

    async def on_event_batch(self, message: EventBatch) -> None:
        if not self.is_running:
            return  # 退出后残余的批次不再碰界面
        if message.epoch != self._epoch:
            return  # 切分支前旧泵投递的残余批次：不属于当前分支，丢弃
        self.batches += 1
        tree_changed = False
        for event in message.events:
            self.received.append(event)
            if len(self.received) > MAX_RETAINED_EVENTS:
                # 只保留最近一段：面板显示的是当前状态，不是全部历史；长会话（几万条
                # 流式增量）不该让内存与每次刷新的耗时随会话长度线性增长。
                del self.received[: len(self.received) - MAX_RETAINED_EVENTS]
            per_agent = self.by_agent.setdefault(event.agent_id, [])
            per_agent.append(event)
            if len(per_agent) > MAX_RETAINED_EVENTS:
                del per_agent[: len(per_agent) - MAX_RETAINED_EVENTS]
            if isinstance(event, TurnStartedEvent):
                self.open_turns[event.agent_id] = event.turn_id
                tree_changed = True
            elif isinstance(event, TurnFinishedEvent):
                self.open_turns.pop(event.agent_id, None)
                tree_changed = True
            elif isinstance(event, (AgentSpawnedEvent, AgentFinishedEvent)):
                tree_changed = True
            elif isinstance(event, ApprovalRequestedEvent):
                self.waiting.add(event.agent_id)
                tree_changed = True  # "等待批准"标记按审批事件刷新，不等下一次树事件顺带重渲
            elif isinstance(event, ApprovalResolvedEvent):
                self.waiting.discard(event.agent_id)
                tree_changed = True
        self.handled += len(message.events)
        # 账本只在"会改变投影"的事件到达时重算：流式增量一批 16 条，每批都重算整份日志
        # 投影（树级一次 + 每节点一次）在长会话里代价很高（实测 10k 事件 / 5 智能体约 15ms/次）。
        ledger_changed = any(
            isinstance(event, (AssistantMessageEvent, AgentSpawnedEvent, AgentFinishedEvent))
            for event in message.events
        )
        await self._render_agents(message.events)
        for agent_id in {event.agent_id for event in message.events}:
            self._flush_stream(agent_id)
        if tree_changed:
            self.snapshot_text = render_tree_snapshot(
                tree_snapshot(self.root).nodes, waiting=frozenset(self.waiting)
            )
            self.query_one("#tree", Static).update(self.snapshot_text)
        if ledger_changed:
            self.refresh_budget()
        self.refresh_approvals()
        self._update_status()
        # 渲染完成才算"处理完"：等待方（测试 / 上层）醒来时面板内容已是最新。
        self._handled.set()

    def on_approval_changed(self, message: ApprovalChanged) -> None:
        self.refresh_approvals()
        self._update_status()

    # -- 四件套 -------------------------------------------------------------- #

    async def _render_agents(self, events: tuple[AgentEvent, ...]) -> None:
        container = self.query_one("#agents", VerticalScroll)
        for event in events:
            panel = self._panels.get(event.agent_id)
            if panel is None:
                panel = await self._mount_panel(container, event.agent_id, event.parent_id)
            self._append(panel, event)

    async def _mount_panel(
        self, container: VerticalScroll, agent_id: str, parent_id: str | None
    ) -> _Panel:
        collapsible = Collapsible(
            title=f"{agent_id}" + (f" ← {parent_id}" if parent_id else "（根）"),
            collapsed=agent_id != self.root.id,
            classes="agent-panel",
            id=f"agent-panel-{self._panel_seq}",
        )
        self._panel_seq += 1
        log = Static("", classes="agent-log")
        await container.mount(collapsible)
        await collapsible.mount(log)
        panel = _Panel(collapsible=collapsible, log=log, parent_id=parent_id)
        self._panels[agent_id] = panel
        self._panel_order.append(agent_id)
        return panel

    def _append(self, panel: _Panel, event: AgentEvent) -> None:
        """把一条事件写进该智能体的日志：流式增量攒着，其余事件一行一条。"""
        if isinstance(event, TextDeltaEvent):
            self._buffer_stream(panel, event.text, "text")
        elif isinstance(event, ReasoningDeltaEvent):
            self._buffer_stream(panel, f"[思考] {event.text}", "reasoning")
        elif isinstance(event, ToolCallStartedEvent):
            self._flush_stream_panel(panel)
            self._write(panel, f"▶ {event.name} {event.arguments_raw[:90]}")
        elif isinstance(event, ToolResultEvent):
            self._flush_stream_panel(panel)
            mark = "✗" if event.result.is_error else "✓"
            self._write(panel, f"  {mark} {event.name}（{event.duration_ms}ms）：{event.result.content[:100]}")
        elif isinstance(event, TurnStartedEvent):
            self._flush_stream_panel(panel)
            self._write(panel, f"── turn {event.turn_id} 开始")
        elif isinstance(event, TurnFinishedEvent):
            self._flush_stream_panel(panel)
            self._write(panel, f"── turn {event.turn_id} 结束（{event.finish_reason}）")
        elif isinstance(event, ErrorEvent):
            self._flush_stream_panel(panel)
            self._write(panel, f"[错误] {event.code}: {event.message}")
        elif isinstance(event, ApprovalRequestedEvent):
            self._write(panel, f"… 等待批准：{event.tool_name} {'、'.join(event.targets)}")
        elif isinstance(event, ApprovalResolvedEvent):
            self._write(panel, f"… 批准{'通过' if event.approved else '被拒绝'}（{event.approver or '未知'}）")

    def _write(self, panel: _Panel, line: str) -> None:
        """追加一行到面板历史并刷新显示（折叠时也记，展开即可见）。"""
        panel.history.append(line)
        _trim_history(panel)
        panel.last_is_stream = False
        panel.log.update("\n".join(panel.history))

    def _write_stream(self, panel: _Panel, text: str) -> None:
        """流式增量：续写在最后一行（同一句话不被事件批切成多行）。"""
        if panel.history and panel.last_is_stream:
            panel.history[-1] += text
        else:
            panel.history.append(text)
            panel.last_is_stream = True
        _trim_history(panel)
        panel.log.update("\n".join(panel.history))

    def _buffer_stream(self, panel: _Panel, text: str, kind: str) -> None:
        if panel.stream_kind != kind:
            self._flush_stream_panel(panel)
            panel.stream_kind = kind
        panel.stream.append(text)

    def _flush_stream_panel(self, panel: _Panel) -> None:
        if panel.stream:
            self._write_stream(panel, "".join(panel.stream))
            panel.stream.clear()
        panel.stream_kind = ""

    def _flush_stream(self, agent_id: str) -> None:
        panel = self._panels.get(agent_id)
        if panel is not None:
            self._flush_stream_panel(panel)

    def refresh_budget(self) -> None:
        ids = tuple(node.agent.agent_id for node in tree_snapshot(self.root).nodes)
        self.query_one("#budget", Static).update(render_budget(self.root, ids))

    def refresh_approvals(self) -> None:
        pending = self.approver.pending if self.approver is not None else ()
        self.query_one("#approvals", Static).update(render_approvals(pending))

    def _update_status(self) -> None:
        self.query_one("#status", Static).update(
            f"已处理 {self.handled} 条事件（{self.batches} 批） · "
            + f"进行中的 turn {len(self.open_turns)} · 等待批准 {len(self.waiting)} · "
            + "Ctrl-C 取消 / 清空输入 · Ctrl-O 折叠子面板 · F1 批准 / F2 拒绝"
        )

    # -- 按键 ---------------------------------------------------------------- #

    def action_cancel_turn(self) -> None:
        """两态 Ctrl-C：运行态 → 协作取消 / 强制中断；输入态 → 清空当前行（不退出）。"""
        controller = self._turn_controller
        if controller is not None:
            already = controller.agent.cancel.is_cancelled
            controller.sigint()
            self.cancel_requests += 1
            if already:
                self.forced += 1
                self.notice("已请求强制中断。")
            else:
                self.notice("已请求取消当前轮（再按一次 Ctrl-C 强制中断）。")
            return
        if self.open_turns:
            # 有 turn 在跑但不是本界面发起的（调用方自己 await 了 run_tui_turn）：
            # 没有控制器可升级为强制中断，只能对根做协作取消（父取消沿树级联）。
            self.cancel_requests += 1
            self.root.cancel.cancel("用户按下 Ctrl-C")
            self.notice("已请求取消当前轮。")
            return
        if self._capture is not None:
            self.action_cancel_capture()
            return
        self.query_one("#prompt", Input).value = ""
        self.notice("（已清空当前输入；/exit 或 Ctrl-Q 退出）")

    def action_approve(self) -> None:
        if self.approver is not None and self.approver.resolve(approved=True):
            self.notice("已批准队头请求。")

    def action_deny(self) -> None:
        if self.approver is not None and self.approver.resolve(approved=False):
            self.notice("已拒绝队头请求。")

    def action_toggle_children(self) -> None:
        children = [panel for aid, panel in self._panels.items() if aid != self.root.id]
        if not children:
            return
        expand = any(panel.collapsible.collapsed for panel in children)
        for panel in children:
            panel.collapsible.collapsed = not expand

    async def action_quit(self) -> None:
        if self._turn_controller is not None:
            # 退出时还有一轮在跑：直接强制中断——循环的取消收尾会补齐配对事件
            # （不留悬空 tool_call_id），而界面不必等一个可能不响应协作取消的模型。
            self._turn_controller.force()
        self.pump.stop()
        if self.approver is not None:
            self.approver.deny_all()
        await self.aclose_owned_stacks()
        self.exit()

    # -- 命令行 -------------------------------------------------------------- #

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # 输入框已在提交瞬间清空（``_PromptInput.action_submit``）；这里不能再清，
        # 否则会抹掉用户紧接着敲进来的下一行。
        if self._capture is not None:
            # 密钥捕获态：输入内容只用于保存，绝不进 submit_text / 通知区 / 命令历史。
            task = asyncio.create_task(self._finish_secret_capture(event.value))
        else:
            task = asyncio.create_task(self.submit_text(event.value))
        self._tasks.add(task)
        task.add_done_callback(self._on_submit_done)

    def _on_submit_done(self, task: asyncio.Task[None]) -> None:
        """命令任务出错时写进通知区（否则用户什么都看不到）。"""
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.notice(f"[错误] 命令执行失败：{type(error).__name__}: {error}")

    async def submit_text(self, text: str) -> None:
        """处理一行输入：斜杠命令立即执行；否则作为用户消息跑一轮。"""
        stripped = text.strip()
        if not stripped:
            return
        name, argument = parse_command(stripped)
        if not name:
            await self._run_turn(stripped)
        elif name in ("/exit", "/quit"):
            await self.action_quit()
        elif name == "/help":
            self.notice_lines(help_lines())
        elif name == "/sessions":
            self.notice_lines(
                sessions_lines(state_dir=self.state_dir, workspace=self.root.spec.boundary.workspace)
            )
        elif name == "/snapshot":
            self.notice_lines(snapshot_lines(self.root))
        elif name == "/undo":
            if self._busy():
                self.notice("当前轮还在运行：等它结束（或按 Ctrl-C 取消）再用 /undo。")
                return
            self.notice_lines(undo_lines(self.root, argument))
        elif name == "/fork":
            if self._busy():
                self.notice("当前轮还在运行：等它结束（或按 Ctrl-C 取消）再用 /fork。")
                return
            await self._fork(argument)
        elif name == "/keys":
            await self._keys_command(argument)
        else:
            self.notice(f"未知命令：{name}（/help 查看全部命令）")

    # -- /keys：密钥配置档案 -------------------------------------------------- #

    async def _keys_command(self, argument: str) -> None:
        """``/keys``：列出 / 设置 / 切换 / 删除 API Key 配置档案（密钥不回显、不进通知区）。"""
        if self.keys_store is None:
            self.notice("/keys 不可用：本界面没有接线密钥存储。")
            return
        parts = argument.split(maxsplit=1)
        action = parts[0].lower() if parts else "list"
        rest = parts[1].strip() if len(parts) == 2 else ""
        if action == "list":
            try:
                lines = keys_list_lines(self.keys_store)
            except CredentialsError as exc:
                self.notice(f"读取配置档案失败：{exc}")
                return
            self.notice_lines(lines)
            return
        if action == "use":
            if self._busy():
                self.notice("当前轮还在运行：等它结束（或按 Ctrl-C 取消）再用 /keys use。")
                return
            if not rest:
                self.notice_lines(list(KEYS_USAGE))
                return
            await self._keys_use(rest.split()[0])
            return
        if action == "set":
            if self._busy():
                self.notice("当前轮还在运行：等它结束（或按 Ctrl-C 取消）再用 /keys set。")
                return
            request, errors = parse_keys_set(rest)
            if request is None:
                self.notice_lines(errors)
                return
            self._begin_secret_capture(request)
            return
        if action == "remove":
            if self._busy():
                self.notice("当前轮还在运行：等它结束（或按 Ctrl-C 取消）再用 /keys remove。")
                return
            tokens = rest.split()
            if len(tokens) != 2 or tokens[1] != "--yes":
                self.notice_lines(list(KEYS_USAGE))
                return
            self._keys_remove(tokens[0])
            return
        self.notice_lines(list(KEYS_USAGE))

    def _begin_secret_capture(self, request: KeysSetRequest) -> None:
        """进入密钥捕获态：输入框切到密码模式（不回显），提交后只用于保存、不进通知区。"""
        self._capture = request
        prompt = self.query_one("#prompt", Input)
        prompt.password = True
        prompt.value = ""
        prompt.placeholder = f"输入 {request.name} 的 API Key（不回显；Esc 取消）"
        prompt.focus()
        self.notice(f"请输入配置档案 {request.name} 的 API Key（不回显；Esc 取消）：")

    def _end_secret_capture(self) -> None:
        self._capture = None
        prompt = self.query_one("#prompt", Input)
        prompt.password = False
        prompt.value = ""
        prompt.placeholder = "输入任务，或 /help 查看命令"

    def action_cancel_capture(self) -> None:
        """Esc（或捕获态下的 Ctrl-C）：取消密钥输入，恢复普通输入框。"""
        if self._capture is None:
            return
        name = self._capture.name
        self._end_secret_capture()
        self.notice(f"已取消配置档案 {name} 的密钥输入。")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "cancel_capture":
            return self._capture is not None
        return True

    async def _finish_secret_capture(self, secret: str) -> None:
        request = self._capture
        if request is None:
            return
        self._end_secret_capture()
        store = self.keys_store
        if store is None:
            return
        try:
            result = store.set_profile(
                request.name,
                secret,
                base_url=request.base_url,
                model=request.model,
                storage=request.storage,
                activate=request.activate,
            )
        except CredentialsError as exc:
            self.notice(f"保存配置档案 {request.name} 失败：{exc}")
            return
        finally:
            # 密钥只在局部变量里用一次：尽早丢掉引用。
            secret = ""
        profile = result.profile
        self.notice(
            f"已保存配置档案 {profile.name}（storage={profile.storage}，"
            + f"fingerprint={profile.fingerprint}）。"
        )
        if result.fallback_reason:
            self.notice(
                "注意：系统钥匙串不可用，已回退到 0600 文件（明文存储，不是加密）："
                + result.fallback_reason
            )
        for warning in result.warnings:
            self.notice(f"注意：{warning}")
        if store.active == profile.name:
            await self._keys_use(profile.name)

    async def _keys_use(self, name: str) -> None:
        """切换到指定配置档案并热替换整棵树的模型栈（空闲时；下一条消息生效）。"""
        store = self.keys_store
        if store is None or self.config is None or self.base_config is None:
            self.notice("/keys use 不可用：本界面没有接线配置。")
            return
        try:
            meta = store.get_profile(name)
            secret = store.get_secret(name)
        except CredentialsError as exc:
            self.notice(f"切换配置档案失败：{exc}")
            return
        settings = ProfileSettings(
            name=meta.name,
            api_key=secret,
            base_url=meta.base_url,
            model=meta.model,
        )
        new_config = apply_profile(self.base_config, settings)
        try:
            stack = await replace_model_stack(
                self.root, new_config, model_override=new_config.model
            )
        except Exception as exc:  # noqa: BLE001 —— 切换失败保持旧栈与旧配置
            self.notice(f"切换配置档案失败（已保持原配置）：{type(exc).__name__}: {exc}")
            return
        self._owned_stacks.append(stack)
        self.config = new_config
        self.notice(
            f"已切换到配置档案 {meta.name}（base_url={new_config.base_url}，"
            + f"model={new_config.model}），下一条消息生效。"
        )

    def _keys_remove(self, name: str) -> None:
        store = self.keys_store
        if store is None:
            return
        if name == store.active:
            self.notice(
                f"配置档案 {name} 是当前 active：请先用 /keys use <其他档案> 切换后再删除。"
            )
            return
        try:
            result = store.remove_profile(name)
        except CredentialsError as exc:
            self.notice(f"删除配置档案失败：{exc}")
            return
        self.notice(f"已删除配置档案 {result.name}。")
        for warning in result.warnings:
            self.notice(f"注意：{warning}")

    async def aclose_owned_stacks(self) -> None:
        """关闭热切换创建、由本界面拥有的模型栈（``run_tui`` 退出时调用）。"""
        stacks = list(self._owned_stacks)
        self._owned_stacks.clear()
        for stack in stacks:
            await stack.aclose()

    async def _fork(self, argument: str) -> None:
        forked, lines = fork_branch(self.root, self.session_info, argument, state_dir=self.state_dir)
        self.notice_lines(lines)
        if forked is not None:
            await self.switch_branch(forked)

    async def switch_branch(self, forked: object) -> None:
        """``/fork`` 之后切换活动分支：换事件流、换句柄、重建面板与事件泵。"""
        self.pump.stop()
        # 旧泵 stop() 会把尾巴投递进消息队列；它们属于旧分支——代数 +1 之后按代数丢弃，
        # 不会在清空之后才被处理（否则旧分支的事件会被画进新分支的面板）。
        self._epoch += 1
        if self._owned_fork is not None:
            close = getattr(self._owned_fork, "close", None)
            if callable(close):
                close()
        self._owned_fork = forked
        self.root = getattr(forked, "agent")
        self.stream = self.root.events
        if isinstance(self.root.approver, QueueApprover):
            self.approver = self.root.approver
        self.session_info = getattr(forked, "info")
        self.pump = EventPump(self.stream, post=self._post_batch)
        self._panels.clear()
        self._panel_order.clear()
        self.by_agent.clear()
        self.received.clear()
        self.open_turns.clear()
        self.waiting.clear()
        self.handled = 0
        await self.query_one("#agents", VerticalScroll).remove_children()
        self.snapshot_text = render_tree_snapshot(tree_snapshot(self.root).nodes)
        self.query_one("#tree", Static).update(self.snapshot_text)
        # 预算仪表与待批准队列也要按新分支重画：它们不是树的派生物，要各自刷新一次，
        # 否则切分支后到下一条事件之前显示的都是旧分支的数字与队列。
        self.refresh_budget()
        self.refresh_approvals()
        self.pump.start()

    async def _run_turn(self, text: str) -> None:
        if self._turn_controller is not None:
            self.notice("当前轮还在运行：等它结束，或按 Ctrl-C 取消。")
            return
        self.root.replace_cancel(CancelToken())
        self.root.add_user_message(text)
        controller = TurnSignals(self.root)
        self._turn_controller = controller
        try:
            await run_tui_turn(self.root, controller=controller)
        except ModelError:
            # ErrorEvent 已由面板显示；留在会话里继续。
            self.notice("[错误] 模型调用失败，详见面板。")
        finally:
            self._turn_controller = None

    def _post_batch(self, batch: EventBatch) -> None:
        """事件泵的投递落点：``post_message`` 是 Textual 声明线程安全的入口。

        投递时盖上当前分支代数；切分支后旧泵已入队的批次据此丢弃。
        """
        self.post_message(EventBatch(batch.events, self._epoch))
