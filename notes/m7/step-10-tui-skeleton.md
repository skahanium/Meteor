# M7-10 · TUI 骨架与事件泵

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0025-tui-frontend.md`、`docs/20-design/decisions/0011-frontend-architecture.md`（修订）、`docs/20-design/decisions/0003-python-and-dependencies.md`（库表）、`docs/30-guide/development.md`（依赖与守卫条数）。

> **状态：** ✅ 已完成（2026-12-28）。落地：`src/meteor/app/tui/`（`pump.py` 事件泵 / `approver.py` 队列式审批器 / `app.py` `MeteorApp` / `entry.py` 入口与 TTY 检查 / `turn_runner.py` 轮次与信号）；`textual>=8.2` 进依赖；两条前端守卫按 glob 纳入 `app/tui/**`（条数仍 31）。新增测试：`tests/test_m7_tui_skeleton.py`（24 用例）。与施工单不同的地方：守卫条数不变（扩展既有两条守卫的文件范围，而不是新增规则）；TUI 未接 CLI 入口（默认入口切换属于 M7-12）。当时的局限（输入框 / 斜杠命令 / 待批准面板 / 预算仪表 / 审批事件与 `waiting_approval` 语义）已在 M7-11、M7-12 补齐。
>
> **对照检查补修（2026-12-28）**：跨线程 emit 的满批按序排队投递（就地投递会排到已排队批次之后）；队列式审批器收窄目标 fail-closed（与请求无交集按拒绝收尾）、跳过已取消的队头；TUI 只装 SIGTERM（SIGINT 是按键事件）；恒真断言改实断言、Ctrl-C 用例名与行为对齐。

## 一、目标

把 ADR-0011 的路线落到骨架上：**M7 上 Textual TUI**（不自研 TUI 库；
它基于 rich、不是 AI 框架，不违反 ADR-0003）。

三条硬约束（ADR-0011 决定 1、3、4）本步就要立住：

1. **核心只通过事件流对外说话**——TUI 只订阅事件 + 读快照，不读核心内部状态；
2. **事件自描述**（每条带 `agent_id` / `parent_id`）——TUI 靠事件归类，不靠猜；
3. **审批是异步的、非阻塞的**——待批准队列（下一个施工单做面板，这里做通道）。

**必须主动把 `app/tui/` 纳入两条前端守卫**：`test_app_renderers_*` 现在只枚举
`json_mode.py` + `repl.py`，新增目录会**自动逃过**（D14）。

## 二、依赖

M7-3（树级快照）+ **M7-1（Textual 事件泵探路）**——探路已跑完（`notes/m7/spike-surface.md`，10 条用例），
**TUI 按计划上**，下列约束按实测写死。

## 二·五、探路已定下的实测约束（照此实现，不要再试）

- **事件泵** = `EventStream.add_listener` → **攒批** → `app.post_message(EventBatch)` → `on_event_batch`
  （1000 条 `TextDelta`：逐条 14.0 ms vs 攒批 1.7 ms，8.4×——U2）；**不用 `subscribe()` 的 `asyncio.Queue`**
  （只在 loop 线程安全唤醒；`post_message` 是 Textual 文档声明线程安全的入口——U7）；
- **`ctrl+c` 默认绑定是 `help_quit`、`ctrl+q` 才是退出**——两态 Ctrl-C 必须自己覆盖
  `Binding("ctrl+c", "cancel_turn", priority=True)`（U0 / U8）；
- **`pilot.pause()` 不是确定性同步**（`process_time()` 启发式——U0）——测试自带计数 + `asyncio.Event`
  （原型 `SpikeApp.wait_handled`；U3 第一版踩过读到旧 widget 内容）；
- **无 TTY 时 `App().run()` 不报错也不降级**（U9）——CLI 入口自己检查 `sys.stdin.isatty()`；
- **退出时调 `approver.deny_all()`**（否则 `ask` 永远挂着——U6）；队列式审批器要 FIFO + 取消摘除（U4 / U5）；
- **依赖**：`textual>=8.2`（实测 8.2.8，要求 `rich>=14.2`，项目 15.0.0 兼容）。

## 三、交付物

- `pyproject.toml` 加 `textual>=8.2`（`pdm.lock` 同步）；`docs/20-design/decisions/0003` 的库表加一行；
- `src/meteor/app/tui/`（新建）：事件泵（`add_listener` → 攒批 → `post_message`）、
  启动时读**树级快照**重放、按 agent 分流的事件消费；
- `run_turn_with_sigint(agent, installer=…)`（`app/turn.py:110`）是**现成的按键 / 信号注入点**——
  TUI 用自己的 installer 把 Ctrl-C 映射成协作取消，而不是自己发信号；
- 架构守卫：把 `app/tui/**` 纳入"不访问核心私有属性""不直接引用 `FileSessionLog`"两条；
- 无 TTY 时的出路（`-p` 单次模式 / `--json`）；
- 测试：`tests/test_m7_tui_skeleton.py`。

## 四、验收标准

- TUI **只**通过事件流与树级快照工作（有一条用例断言它不读核心私有属性）；
- 启动时能从树级快照恢复全貌（不只靠增量事件）；
- 事件泵不丢事件、不阻塞循环（并发子智能体输出时仍有序）；
- 两条前端守卫**覆盖 `app/tui/`**（守卫条数同步 `development.md`，有元测试守）；
- 无 TTY 时明确报错并给出出路（不是卡住）；
- 2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 守卫形同虚设 | 主动扩守卫；`app/tui/` 不在枚举里就等于没守 |
| 事件泵与 Textual 版本耦合 | 记下实测版本；依赖约束按实测写 |
| TUI 直接读核心状态 | 守卫抓；前端一旦读私有属性，换前端就要动核心 |
| 测试难写 | 用 Textual 的 pilot / 注入输入 + 捕获输出的模式（照 `_ScriptedSession` 的思路） |
