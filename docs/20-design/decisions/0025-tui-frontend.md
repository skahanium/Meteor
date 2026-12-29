# ADR-0025：TUI 前端、事件泵与待批准队列

> 状态：已定稿（M7-16 收尾定稿）
> 日期：2026-12-26（2026-12-29 定稿：M7-10～M7-12 的落地与两轮对照检查补修已并入正文；
> 探路记录与 REPL 用例对照表随 `notes/m7/` 删除，结论保留在本 ADR）

## 背景

[ADR-0011](0011-frontend-architecture.md) 已经定了路线：**REPL 先行 → TUI 后补（M7）→ Web 暂不做**，
并且明确"不自研 TUI 库，用 Textual"。它还定了事件流的三条硬要求（每条事件带
`agent_id` / `parent_id`、事件自描述、有当前状态快照）与"审批异步非阻塞"。

M7 要补的是它没定的三件事：

1. **REPL 的去留**——路线图写"前端**换** Textual TUI"，ADR-0011 的表把 M7 写成 Textual TUI，
   但没说 REPL 是退役还是并存；
2. **待批准队列的事件通道**——ADR-0011 要求"发请求 → 等回答"的异步模型，
   而现状审批走 `Approver.ask` 协议、**没有事件**，`AgentStatus.waiting_approval` 无人用；
3. **TUI 的护栏**——`tests/test_architecture_guard.py` 的两条前端守卫**只枚举**
   `json_mode.py` + `repl.py`，新增 `app/tui/` 会**自动逃过**。

## 考虑过的方案

1. **REPL 与 TUI 并存**（`--tui` / `--plain`）。问题：两套前端要同时维护事件契约与斜杠命令；
   ADR-0011 明确"事件契约一旦有多个消费者，改起来要同时改所有前端"。
2. **TUI 替换 REPL**（本 ADR 的选择）：`repl.py` 退役、`prompt-toolkit` 依赖移除、
   只留 TUI + JSON 两个消费者。
3. **自研 TUI 库**：ADR-0011 已否决（终端渲染本身是另一个完整项目，学不到 agent 知识）。
4. **审批继续阻塞式**（`TerminalApprover` 读一行）。问题：ADR-0011 的第三个难题——
   一个智能体在等批准时，别的智能体还在输出，界面就卡住了。
5. **队列式审批**（本 ADR 的选择）：新增 `approval_requested` / `approval_resolved` 事件 +
   队列式 `Approver` 实现；`Approver.ask` 协议不变。

## 决定

选 2 + 5。

**探路结论（M7-1 实测，10 条用例；探路脚本与原始记录随 `notes/m7/` 删除，结论如下）**

- **事件泵** = `EventStream.add_listener` → **攒批** → `app.post_message(EventBatch)`
  → `on_event_batch`（1000 条 `TextDelta`：逐条 post 14.0 ms vs 攒批 1.7 ms，**差 8.4×**——
  流式增量必须攒批）。**不用 `EventStream.subscribe()` 的 `asyncio.Queue`**：
  它只在事件循环线程里被安全唤醒，跨线程实测没丢但没有文档保证——`post_message` 才是
  Textual 声明线程安全的入口（U1 / U2 / U7）；
- **`ctrl+c` 的默认绑定是 `help_quit`（只提示怎么退出），不是退出**；`ctrl+q` 才是退出
  （U0 / U8）。两态 Ctrl-C 必须**自己覆盖** `Binding("ctrl+c", "cancel_turn", priority=True)`；
- **`pilot.pause()` 不是确定性同步**——它按 `process_time()` 与墙钟比对判空闲（U0 读源码），
  TUI 测试必须自带计数 + `asyncio.Event` 的同步原语（U3 第一版踩过：队列一变就读 widget 内容，
  读到旧的）；
- **无 TTY 时 `App().run()` 不报错也不降级**（退出码 0、把终端控制序列吐到 stderr——U9）：
  CLI 入口必须自己检查 `sys.stdin.isatty()`，无 TTY 走 `-p` / `--json`；
- **队列式审批器**必须三件事：**FIFO 排队**（并发 `ask` 时队头先答、第二条仍在等——U4）、
  **等待者被取消时从队列摘掉**（U5）、**退出时 `deny_all()`**（否则 `ask` 永远挂着——U6）；
  `ask` 等着的时候事件泵照常工作（U3）；
- **依赖**：`textual>=8.2`（实测 8.2.8，要求 `rich>=14.2`，项目 15.0.0 兼容）。

**前端**

- `src/meteor/app/tui/`（Textual）：**只**订阅事件流 + 读树级快照，按 `agent_id` 分流渲染；
- 四件套：智能体树、可折叠的子智能体面板、待批准队列、预算仪表；
- **REPL 退役**：`app/repl.py` 删除、`prompt-toolkit` 依赖移除、`meteor` 无 `-p` 时默认 TUI；
  斜杠命令（`/snapshot` `/sessions` `/fork` `/undo` `/help`）与两态 Ctrl-C 迁到 TUI；
- **JSON 模式保留**（第二个消费者，事件契约的验证者）；
- **无 TTY 时有出路**：`-p` 单次模式 / `--json`（不是卡住或崩溃）。

**审批**

- 新增 `approval_requested` / `approval_resolved` 事件；队列式 `Approver` 是**第三个实现**
  （`DenyAllApprover` / `TerminalApprover` 之外），`Approver.ask` 协议不变；
- **跨智能体共享一把审批锁**（现在每批工具一把，并行子智能体的 `ask` 会叠在一起）；
- `AgentStatus.waiting_approval` 定形：智能体在等批准时的状态，前端据此显示。

**护栏**

- **主动把 `app/tui/**` 纳入两条前端守卫**（不访问核心私有属性、不直接引用 `FileSessionLog`）；
- 守卫条数同步 `docs/30-guide/development.md`（有元测试守这条）。

**M7-10 落地（2026-12-28）**：TUI 骨架与事件泵落地；REPL 退役当时留给 M7-12（落地记录见下文）——

- **`src/meteor/app/tui/`**（新建）：`pump.py` 事件泵 = `EventStream.add_listener` → 攒批
  （16 条一批；不满一批的在事件循环下一拍投递）→ `app.post_message(EventBatch)`，缓冲区
  取放都在锁内、调度用 `call_soon_threadsafe`——任意线程 emit 都不丢、不乱序；
  `approver.py` 队列式审批器 `QueueApprover`（第三个实现，不依赖 Textual）：FIFO、等待者被
  取消时从队列摘除、退出时 `deny_all()`；`app.py` `MeteorApp`：挂载时先从 **树级快照**
  （`tree_snapshot`）重放全貌，再把增量事件按 `agent_id` 分流到各智能体的面板；两态 Ctrl-C
  自己覆盖 `Binding("ctrl+c", "cancel_turn", priority=True)`（Textual 默认是 `help_quit`）：
  有 turn 在跑 → `agent.cancel.cancel()` 协作取消（沿树级联），没有 → 清空当前输入行
  （退出靠 `/exit` / Ctrl-Q / Ctrl-D）；
  `turn_runner.py` 的 `run_tui_turn` 用 `tui_signal_installer` 让 `run_turn_with_sigint`
  **不装 SIGINT** 处理器（Ctrl-C 是按键事件，不是 SIGINT），SIGTERM 照常装（外部终止仍走
  协作取消），`require_tty` 在无 TTY 时抛 `NoTtyError` 并指向 `-p` / `--json`；
- **守卫**：两条前端守卫改为按 glob 纳入 `app/tui/**`（`_frontend_renderer_files()`），
  条数不变（31）；守卫按源码文本查 `FileSessionLog`，连 TUI 文档字符串里的提法都会被抓到——
  TUI 源码里不能出现这个字面量；
- **测试**：`tests/test_m7_tui_skeleton.py`（24 用例）：1000 条增量不丢不乱序且按批投递、
  跨线程 emit、审批 FIFO / 取消摘除 / 退出拒绝、审批等待期间泵照常、挂载时快照重放、
  按 `agent_id` 分流、真实 `run_agent` 的 Ctrl-C 协作取消与两态退出、无 TTY 出路、守卫覆盖。
  测试同步原语用计数 + `asyncio.Event`（`MeteorApp.wait_handled` / `wait_for_event_type`），
  不用 `pilot.pause()`；
- **依赖**：`textual>=8.2`（实测 8.2.8）进 `pyproject.toml` 与 `pdm.lock`，ADR-0003 库表加一行。
- **对照检查补修（2026-12-28）**：
  - 事件泵的**顺序纪律**：跨线程 emit 的满批不能就地 `post_message`（循环线程外的投递是延迟
    入队，会排到先前已排队批次的后面）——排进有序队列，由 `_flush` 在循环线程按序送出；只有
    在循环线程里且队列为空时才就地投递；
  - 队列式审批器 **fail-closed**：`resolve(targets=…)` 传入的目标与请求毫无交集时按拒绝收尾
    （绝不产出"批准了空集"）；队头已被取消时跳到下一条；`pending` 不再列出已取消的请求。

**M7-10 局限（已在 M7-11 / M7-12 补齐）**：本步只是骨架——输入框、斜杠命令、待批准面板与
预算仪表见下面「M7-11 落地」；CLI 入口接入与 REPL 退役见「M7-12 落地」。

**M7-11 落地（2026-12-28）**：四件套 + 审批事件 + 共享审批锁——

- **`approval_requested` / `approval_resolved` 事件**（`tools/pipeline.py` 在 `ask` 前后落账，
  `LOG_FORMAT_VERSION` 仍为 1）：前端在人还没回答时就能把请求放进待批准队列；等待被打断时
  `approval_resolved.approver="cancelled"`，审计上与人拒绝分得清（字段见事件字典）；
- **`AgentStatus.waiting_approval` 定形**：管道在 `ask` 期间把智能体状态置为 `waiting_approval`、
  回答后恢复 `running`（ADR-0018 决定六的搁置到此结束）；
- **跨智能体共享一把审批锁**：`agent/tree.py::shared_approval_lock` 把锁挂在根句柄上，
  `loop.py` 换用它（+1 行导入，289 → 290）——并行子智能体的 `ask` 串行，待批准队列任何
  时刻最多一条在等；
- **四件套**（`app/tui/app.py`）：
  - 智能体树面板——从 `tree_snapshot` 渲染父子与深度，派生 / 结束 / turn 时刷新，并按
    `approval_requested` / `approval_resolved` 标出"等待批准"；
  - 可折叠子智能体面板——根展开、子默认折叠；折叠期间内容照常记进面板历史（Textual 的
    `RichLog` 隐藏时不渲染，所以面板自带 `history` + `Static`），展开即可见；`Ctrl-O` 切换全部子面板；
  - 待批准队列——`F1` 批准队头、`F2` 拒绝队头。输入框始终聚焦，可打印字符都会进输入框，
    所以不用 `y` / `n` 而用功能键；队列显示工具名、动作、目标与 opaque 工具的命令；
  - 预算仪表——数字直接来自 `project_tree_budget` / `project_budget`（与账本同一份投影），
    树级合计 = 根的会话累计账本，并显示树级上限；只在事件到达时刷新，不轮询。
- **测试**：`tests/test_m7_tui_panels.py`（10 用例）：并发输出按 agent 归类不混、折叠不刷屏 /
  展开可见、等批准时另一个智能体照常推进、拒绝记账、共享锁串行化（队列峰值为 1）、
  预算仪表与 `budget.py` 投影逐项对账。
- **对照检查补修（2026-12-28）**：
  - 审批事件的成对边界：等锁期间被取消**不记任何事件**（请求还没发出）；审批器自身抛异常记
    `approval_resolved(approved=False, approver="error")`；等锁与等回答一样能被协作取消打断；
  - 树面板的"等待批准"按审批事件自身的批次刷新（不再依赖别的批次顺带触发）；
  - 预算仪表只在账本会变的事件（助手消息 / 派生 / 结束）到达时重算；
  - 树级上限与判定同口径（`tree_budget_of`：孤儿句柄没有树级上限，不显示）。

**M7-12 落地（2026-12-28）**：REPL 退役——

- `src/meteor/app/repl.py` 删除、`prompt-toolkit` 依赖移除（`pyproject.toml` / `pdm.lock` / ADR-0003）；
  `meteor` 无 `-p` 时默认 TUI，无 TTY 时退出码 2 并指向 `-p` / `--json`；
- 斜杠命令迁到 `app/tui/commands.py`（`/snapshot` `/sessions` `/fork <N>` `/undo [N]` `/help` `/exit`），
  命令实现只返回要显示的行；`/fork` 沿用"新分支要重装什么"模板（沙箱 → 钩子 → MCP → 判定 → 审批器），
  切分支后重接事件泵；
- 两态 Ctrl-C：运行态经 `run_turn_with_sigint(..., controller=)` 注入的同一个 `TurnSignals` 处理
  （第一次协作取消、第二次强制中断）；输入态清空当前行；退出靠 `/exit` / Ctrl-Q / Ctrl-D，
  退出时若还有一轮在跑直接强制中断（循环补齐配对事件，不留悬空 `tool_call_id`）；
- `ReplRenderer` 搬到 `app/stream_render.py`（`StreamRenderer`），`-p` 单次非 JSON 模式仍用它；
  `TerminalApprover` 保留（`-p` 模式用）；前端守卫的文件列表 = `json_mode` + `stream_render` + `app/tui/**`；
- 测试：`tests/test_m7_tui_commands.py`（26 用例，含真实 HTTP 假模型端到端）；REPL 侧被删用例与
  REPL 侧被删用例的对照表随 `notes/m7/` 删除——TUI 侧等价用例在
  `tests/test_m7_tui_commands.py` 与 `tests/test_m7_tui_pty.py`。
- **对照检查补修（2026-12-28）**：
  - **提交时机**：`enter` 绑定在按键冒泡到屏幕之后才触发，一次读入的多行会被拼成一行
    （`/snapshot/exit`）——输入框自己拦下回车并在 `_on_key` 里提交（先清空再发 `Submitted`），
    连续两行逐行提交，`/exit` 不再被并掉；多行粘贴保留每一行（拼成一行文本，不再只取首行）；
  - 轮次运行中拒绝 `/undo` / `/fork`（等它结束或 Ctrl-C 取消后再用）；命令执行抛异常时把错误
    写进通知区（不再静默失败）；
  - **分支代数**：切分支后旧分支在途的批次按 `epoch` 丢弃（不会画到新分支的面板上），面板 id
    用单调序号（同一智能体在不同分支各有一个面板）；
  - TUI 只装 SIGTERM（见上）；成本上限不生效的提示进通知区（TUI 接管终端后 stderr 会被
    备用屏幕盖住）；
  - 真实伪终端冒烟：`tests/test_m7_tui_pty.py`（默认跳过，`METEOR_PTY_SMOKE=1` 显式执行）覆盖
    连发两行、连发含 `/exit`、真实一轮 + 输入态 Ctrl-C、运行态 Ctrl-C 取消、无 TTY 出路。

## 理由

- 换前端不该动核心——只要核心只发事件（ADR-0011 决定 1），换前端就是阶段选择；
- 并存会让事件契约与斜杠命令的维护面翻倍，而 REPL 在多智能体下本来就"只能靠标签区分"
  （ADR-0011 的代价第一条）；
- 队列式审批让"批准"变成一个可以随时回答的队列项，而不是一个阻塞的弹窗——
  这是多智能体下唯一可行的形态；
- 守卫必须主动扩：新增目录不在枚举里，守卫就形同虚设。

## 代价

- REPL 的现成测试要迁 / 删（删之前必须确认覆盖已在 TUI 侧）；
- 无 TTY 时 TUI 不可用——非交互环境只剩 `-p` / `--json` 两条路；
- Textual 是一个新依赖（`pyproject.toml` + `pdm.lock` + ADR-0003 的库表）；
- TUI 的测试要用 Textual 的 pilot / 注入输入模式（照 `_ScriptedSession` 的思路重写）。
- **`pilot.pause()` 不能当同步原语**——测试要自带计数 + `asyncio.Event`；
- **无 TTY 时 Textual 不自己降级**——CLI 入口必须自己检查 `isatty()`。

## 局限

- TUI 是终端界面，显示能力受限（这是"先把终端做好"的自觉取舍，Web 暂不做）；
- 折叠状态是前端状态：断线重连时从树级快照恢复，不靠增量事件；
- 预算仪表只在事件到达时刷新，不轮询——极端情况下可能慢一拍；
- 队列式审批依赖人及时回答；无人回答时与 `DenyAllApprover` 一样失败即关闭。

## 推翻条件

- TUI 稳定后仍有真实用户需要 REPL（无 TTY 的嵌入式场景）→ 把"替换"改成"并存"
  （`--plain`），并把事件契约的维护面写进代价；
- Textual 的异步模型与事件泵冲突到无法解决 → 换 TUI 库（ADR-0011 的"不自研"仍然成立）；
- 审批队列在真实使用中经常堆积 → 说明"默认 opaque + 每次点头"过严，
  应该回到权限规则去放行，而不是给队列加自动批准。


## 结项后复审修正（2026-12-30）

- **共享审批锁不再泄漏**：锁刚交接、等锁者却被强制取消（第二次 Ctrl-C / 退出）时，锁会被释放——
  此前它会永远没有主人，之后整棵树的每个 `ask` 都挂在取锁上。
- **没有僵尸请求**：外部强制取消时审批器里等待回答的任务一并收掉，待批准队列不再留下一条
  "面板还在显示、F1 还会批准"的死请求。
- **`meteor -p` 在审批提示上按 Ctrl-C 立刻退出**：读输入的线程改为守护线程，不再拖住 `asyncio.run` 的退出。
- **审批事件带 `tool_call_id`**（此前为空，无法与工具调用对应）；审批器"批准了却一个具体值都没批"
  按拒绝处理（空集不是批准）。
- **无 TTY 在建会话之前就报错**（走 stderr），不再先在磁盘上留下一个空会话。
- **长会话**：前端最多保留 2 万条事件（总数与每个智能体各一份上限）、每个面板 2 000 行历史；
  切分支后预算仪表与待批准队列立即按新分支重画。

仍然存在的局限：待批准面板不标明是哪个智能体在请求；轮次运行中输入的消息被丢弃（没有接到 `steer`）；
SIGTERM 只在轮次运行期间被接管，空闲时按默认行为结束进程。

回归用例：`tests/test_m7_deep_review.py`。

## 相关

- [原理 09 · 多智能体](../../10-concepts/09-multi-agent.md)
- [ADR-0011 · 前端架构](0011-frontend-architecture.md)
- [ADR-0003 · Python 与依赖](0003-python-and-dependencies.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
- [ADR-0023 · 智能体树与委派](0023-agent-tree-and-delegation.md)
