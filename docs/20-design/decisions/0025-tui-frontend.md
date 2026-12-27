# ADR-0025：TUI 前端、事件泵与待批准队列

> 状态：草稿（M7 开工时写，M7 收尾定稿）
> 日期：2026-12-26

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

**探路结论（M7-1 实测，10 条用例，结论见 `notes/m7/spike-surface.md`）**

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

## 相关

- [原理 09 · 多智能体](../../10-concepts/09-multi-agent.md)
- [ADR-0011 · 前端架构](0011-frontend-architecture.md)
- [ADR-0003 · Python 与依赖](0003-python-and-dependencies.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
- [ADR-0023 · 智能体树与委派](0023-agent-tree-and-delegation.md)
