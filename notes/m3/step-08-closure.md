# M3-8 · 收尾：故障注入全矩阵、记账四项、文档回写与清理

> 生命周期：M3 阶段结束时删除（本文件与整个 `notes/m3/` 一起）。

## 一、目标

按路线图三问结项 M3，并把 M3 特有的两条硬要求做完：
**故障注入矩阵**与**记账四项**。

## 二、依赖

M3-1 ~ M3-7 全部完成。

## 三、交付物

### 1. 故障注入全矩阵（每格一个独立用例）

| 注入点 | 断言 |
|---|---|
| 判定器抛异常 | 工具未执行 / 会话继续 / 有 `verdict="error"` |
| 判定器返回 `None` / `dict` / 未知 verdict | 同上 |
| 判定器挂起超 5 秒 | 同上（用短超时参数，不真睡） |
| 规则文件损坏 / 不可读 | 构造时报错，**不静默降级为"全放行"** |
| 规则文件落在工作区内 | 构造时报错（宪法层） |
| 审批器抛异常 / 返回垃圾 | 拒绝 / 会话继续 |
| 审批器不存在（无 TTY） | 拒绝 / 会话继续 |
| 审批等待中取消 | 拒绝 / `tool_call_id` 零悬空 |
| 一批工具里一个失效、一个被拒、一个正常 | 三个结果按原序记账，批不中断 |
| 判定通过后路径被换成符号链接（TOCTOU） | 记录为**已知局限**（第 1 级拦不住），有测试说明现状而不是假装拦住了 |

### 2. 记账四项（ADR-0006 要求）

写一个**审计投影**（不是上下文投影）：从日志算出
①判定调用次数 ②各结论计数 ③会话是否完成（`TurnFinishedEvent` 是否配对）
④是否有实际副作用（`SideEffectEvent` 计数）。
只报"拦了多少"会误导——四项一起报。

**已定放 `src/meteor/context/audit.py`**（D5）：形状是
`project_audit(log: EventLog) -> AuditSummary`，与 `DefaultContextAssembler` 同族——
解耦地图 #5 列的投影家族里本来就有"审计视图"这一项。它只依赖 `types.py` 与 `EventLog`，
**不导入 `permission/`**——审计不该知道规则怎么写，改规则不该牵动审计。
架构守卫加一条：`context/` 不得导入 `permission`。

### 3. 回写长期文档

- 新建 `docs/10-concepts/05-permissions.md`（原理篇，与 03/04 同构）：
  拦截与恢复各管什么、第 1 级为什么可靠、它做不到什么、失效即拒绝；
- 新建 `docs/20-design/decisions/0018-permission-and-approval.md`：
  判定请求形状、规则优先级、两个超时、批准具体值、记账事件、临时目录位置，
  以及 D1–D7 七条决定的结论与代价；
- `docs/20-design/boundary.md`：把"② 判定 + 审批"一节从设计变成现状，补"当前处于第 1 级"的诚实说明；
- `docs/20-design/overview.md`：模块表加 `permission/`，目录结构同步；
- `docs/20-design/decoupling.md`：#4、#7 两条接缝补上真实实现位置；
- `docs/20-design/decisions/README.md`：ADR 索引加 0018；
- `docs/40-reference/`：M3 结束时补事件类型字典（含两个新事件）——参考区目前是空的，
  路线图写明"各模块的参考文档在对应阶段结束时补齐"，M2 的事件字典也还欠着，
  M3 收尾时一并补上；
- `docs/30-guide/debugging.md`：补"怎么查权限问题"（看判定事件、看拒绝文案、看记账四项）；
- `docs/30-guide/development.md`：架构守卫现在是 7 条，加了 `permission/` / `context/audit.py`
  规则后要更新这个数字；
- `docs/00-why/glossary.md`：补 `ask` / 一次性批准 / 判定超时 / 审批超时 / 审计投影等词条
  （术语表是"永远不参与精简"的三份之一，新概念必须登记）；
- **不启用 `AgentStatus.waiting_approval`**（D6）：判定事件已足够让前端知道"在等审批"；
  快照里的 `status` 在并行批里语义本就含糊（一个工具等审批、另一个在跑，算什么状态？）。
  原则 9：真到需要那天再加，成本比现在加空壳小。M7 做 TUI 待批准队列时再定形状；
- `docs/90-roadmap.md`：标 M3 完成并记录交付清单；
- 若改了架构图，跑 `pdm run python docs/30-guide/check_svg.py`（已核实脚本在此路径，
  校验 `docs/20-design/*.svg`）。

### 4. 清理

删除 `notes/m3-plan.md` 与整个 `notes/m3/`，更新 `notes/README.md`。

## 四、验收标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯，`basedpyright` 0 error / 0 warning，`loop.py` ≤ 300 行，
   架构守卫含 `permission/` 新规则；
2. **它讲得清吗？** 原理 05 + ADR-0018 + 调试指南齐全，Markdown 0 断链
   （新建 `05-permissions.md` 后要检查 `docs/README.md` 的"初学者阅读顺序"是否要加第 9 篇）；
3. **它验证了吗？** 真实跑一次"边界内零打扰 → 越界 ask → 批准 → 判定崩溃 → 会话继续"，
   用 M0 的 X 光片看过被拒绝的那一轮请求确实带着可读的拒绝说明，
   并确认审计事件**没有**进模型上下文。
