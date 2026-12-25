# M5 施工计划：可靠性

> 生命周期：M5 阶段结束时删除。结论回写 `docs/10-concepts/06-reliability.md`、
> `docs/20-design/decisions/0019-retry-fallback-budget.md`、
> `docs/20-design/decisions/0020-snapshot-and-undo.md`、
> `docs/20-design/decisions/0018-permission-and-approval.md`（修订）、
> `docs/30-guide/debugging.md`、`docs/40-reference/events.md` 与 `docs/90-roadmap.md`。

## 一、目标

**让 Meteor 在真实世界中「不崩、不烧、不乱、可回退」**：
模型调用会超时/429/断流 → 重试、退避、换端点；token/成本/轮数会失控 → 预算三维度；
中断会留下半截资源与悬空事件 → 清理；模型输出会截断 → 整批保护 + 熔断；
写坏了文件 → 写前快照 + 可撤销。

**学到**：为什么"99% 的代码在循环之外"——重试、预算、清理、快照/undo 都挂在
循环外面，`loop.py` 只保持编排（原则 1）。

### 最高验收标准（三条）

1. **不会因一次故障就死**：可重试故障（超时 / 连接 / 429 / 5xx / 流中断）在重试预算内
   自动恢复；重试耗尽按配置降级到备用模型/端点；不可重试错误（401/403/404）立刻失败、
   不浪费重试；**取消绝不重试**（`CancelError` 不在 `ModelError` 之下）。
2. **预算一定收得住**：轮数、token、成本任一触顶都在**循环外面**算出明确停止原因，
   日志里记 `budget_exhausted`，已产出的文本不丢；单步超出 token 上限也不再被
   下一轮才发现的滞后掩盖。
3. **中断与撤销不撒谎**：任何异常/取消都补齐 `TurnFinishedEvent`、清掉 `active_tool_calls`、
   会话关闭时清掉 spill 目录；`write_file`/`edit_file` 有写前快照才有 `reversible=True`，
   `undo` 只追加 `UndoEvent`、**绝不改写/删除事件**、原日志一字不动，缺失快照如实报告。

## 二、开工前的现状（已逐项核对代码）

| 位置 | 现状 | M5 要做什么 |
|---|---|---|
| `model/base.py` | 异常家族 4 类已就位；`CancelError` 刻意不在 `ModelError` 下（注释已写 M5） | 加 `headers` 保留 `Retry-After`；加 `ModelAttemptEvent` 等记账事件 |
| `model/chat_completions.py` | 超时/HTTP/SSE/连接各抛对应异常；**无任何重试/退避/降级** | 同层装饰器 `model/retry.py`、`model/fallback.py` |
| `agent/loop.py` | **291 行**（红线 300，守卫 `test_loop_file_stays_within_300_lines`）、**无 `finally`**、预算只在轮首 | 只加 `try/finally`；预算/熔断/清理外提 |
| `types.py` | `Budget` 只有 `max_steps`/`max_tokens`；`Usage` 已有缓存拆分；`SideEffectEvent.reversible` 恒 `False` | `Budget` 加 `max_cost`；新事件；`SideEffectEvent` 加 `snapshot_ref` |
| `config.py` / `app/cli.py` | `max_steps` 接线；`max_tokens`/成本**未接线** | 价目表、`max_tokens`、`max_cost`、`fallback_models`、`retry_*` |
| `tools/pipeline.py` | 截断三档 + spill 落盘；**失败操作不记副作用**；`kind` 靠工具名推断 | 写前快照挂钩；`reversible` 有快照才 True |
| `tools/write_file.py` / `edit_file.py` | 原子替换；metadata 有 `bytes_before/after`；**无前像** | 替换前调用 `SnapshotStore.capture` |
| `session.py` | `temp_dir` 在会话目录内（**与 ADR-0018 漂移**）；无快照目录 | 按 ADR-0018 迁 spill、加 `snapshots/` |
| `app/permissions.py` | `constitutional_extra` **未接线** | 会话日志目录 + 快照目录进宪法层 |
| `cancel.py` | `on_cancel` 生产零使用；无 SIGTERM/二次 Ctrl-C | 资源登记簿 + `app/turn.py` 信号升级 |
| `testing/script.py` / `fake_model.py` | 五种故障；缺流中断/空流/断连/429+`Retry-After`/连续 N 次 | 新故障 + `times` + `headers`；`malformed_stream` 遵守 `stream` |
| 测试基线 | 1082 passed / 2 skipped（M5 开工时）；M5-1/2 后 1141；M5-3/4 后 1230；M5-5/6 后 1299；M5-7/8 后 1379；M5-9 后 1416；M5-10 后 **1476 passed / 2 skipped** | 每步零回归，收尾按 M4 校准 |

**M4 的教训（必须遵守）**：实现前把相关 ADR 的约束列成检查项——M4 审查发现
"分档截断没接进真实循环"，就是**产品路径缺失**：单测全绿、默认路径却没走通。
M5 每一步的验收标准必须包含**真实 `run_agent` 的端到端用例**。

## 三、明确不做什么

| 不做 | 理由 |
|---|---|
| 操作系统级沙箱（第 2 级） | M6 才做（ADR-0007） |
| 日志轮转 / 跨进程并发写 | M2 已明确不做（ADR-0017） |
| `bash` 写文件的可逆性 | 命令文本没有路径，结构上无法单文件快照（ADR-0016 已诚实界定） |
| git worktree / 整目录快照 | M7 两档写隔离；M5 只做单文件写前快照 |
| 硬编码真实厂商价目表 | ADR-0014 立场：可配置 + 标注"估算/拍的" |
| 自动降级到更弱模型 / 自动改工具表 | 只换**显式配置**的备用端点并记账 |
| 改写或删除日志事件的"撤销" | 违反原则 4 / ADR-0008；undo 只追加 `UndoEvent` |
| 自动重试已产出流式增量的请求 | 会让前端看到重复文本；只在零事件时重试 |
| 把重试/预算/清理/快照写进 `loop.py` | 原则 1：循环只做编排 |

## 四、开工前要拍板的决定（写进 ADR-0019 / 0020）

| # | 问题 | 决定 | 代价 |
|---|---|---|---|
| D1 | 范围 | 五项全部纳入，拆 11 步；快照/undo 放最后三步 | 阶段变长 |
| D2 | 成本怎么算 | 可配置价目表（`config.toml`）；缺省不启用成本上限；按 `Usage` 缓存拆分分别计价 | 无价目表时不算成本 |
| D3 | 降级语义 | 重试耗尽后换**显式配置**的备用模型/端点，记 `model_degraded` 事件 | 需要用户配置备用端点 |
| D4 | undo 机制 | 写前文件快照 + 只追加 `UndoEvent` | 只有 `write_file`/`edit_file` 可逆 |
| Q5 | 重试包装放哪 | `model/` 同层装饰器（`overview.md:43` 已规划）；记账靠注入回调 | `model/` 不能直接写日志 |
| Q6 | 重试边界 | **仅在尚未产出任何 `ModelStreamEvent` 时重试** | 已流出的 delta 失败后不重试 |
| Q7 | 预算语义 | `max_steps` 保持**每轮**（既有契约）；`max_tokens`/`max_cost` 改**会话累计**、从日志投影 | 既有 `max_tokens` 用例语义更新 |
| Q8 | 超限收尾 | 记 `BudgetExhaustedEvent`；保留已产出文本 | 多一个事件类型 |
| Q9 | 快照/临时目录 | spill 按 ADR-0018 迁到 `tmp/<session>/`；快照放 `snapshots/<session>/`（**模型不可读写**） | 迁移 M4 刚落的目录 |
| Q10 | 快照可读性 | 模型**不可读**（undo 是 harness 行为，可读即可被篡改） | 模型无法自查前像 |
| Q11 | undo 粒度 | 按副作用条数 + 按 `seq`；对话维度复用 `ForkPoint` + `fork_agent` | 不做"抽掉事件"式撤销 |
| Q12 | 连续截断熔断 | 连续 3 次（**拍的，待实测调整**） | 阈值错则早停或白烧步数 |
| Q13 | 二次 Ctrl-C | 强制取消但仍补齐配对事件 | 极短窗口仍可能丢尾部 |
| Q14 | 失败操作的副作用 | 仍不记（bash 部分成功无法快照），局限里写明 | 审计与 undo 都漏这类 |

## 五、分步施工单

| 步骤 | 内容 | 施工单 | 依赖 | 预估规模 |
|---|---|---|---|---|
| M5-0 | 开工准备：总计划 + 11 份施工单 + 原理 06 + 两份 ADR 草稿 | 本文件 | — | 文档 |
| M5-1 | 可靠性测试基座：假模型新故障 + 错误契约（headers / 流中断） | [step-01-test-harness.md](m5/step-01-test-harness.md) | M5-0 | 400–600 行（**已完成**） |
| M5-2 | 记账事件：重试/降级/预算/快照/撤销五类事件 + `SideEffectEvent` 字段 | [step-02-events.md](m5/step-02-events.md) | M5-0（与 M5-1 并行） | 500–700 行（**已完成**） |
| M5-3 | 重试与退避：`model/retry.py` 装饰器 | [step-03-retry.md](m5/step-03-retry.md) | M5-1、M5-2 | 500–700 行（**已完成**） |
| M5-4 | 降级：备用模型/端点 + 配置接线 | [step-04-fallback.md](m5/step-04-fallback.md) | M5-3 | 300–450 行（**已完成**） |
| M5-5 | 预算账本与价目表：`agent/budget.py` 纯函数 + `Budget` 扩展 + usage 口径 | [step-05-budget-ledger.md](m5/step-05-budget-ledger.md) | M5-2 | 500–700 行（**已完成**） |
| M5-6 | 预算接线与超限收尾：config/CLI/会话 + 循环外提 + 连续截断熔断 | [step-06-budget-wiring.md](m5/step-06-budget-wiring.md) | **M5-5** | 400–600 行（**已完成**） |
| M5-7 | 中断清理：循环 `finally` + 资源登记簿 + spill 清理 + SIGTERM/二次 Ctrl-C | [step-07-interrupt-cleanup.md](m5/step-07-interrupt-cleanup.md) | M5-6 | 400–600 行（**已完成**） |
| M5-8 | 目录与宪法层修正：spill 迁到 ADR-0018 位置 + snapshots 目录 + `constitutional_extra` | [step-08-dirs-and-constitution.md](m5/step-08-dirs-and-constitution.md) | M5-2（可与重试线并行） | 300–450 行（**已完成**） |
| M5-9 | 写前快照：`tools/snapshot.py` + `write_file`/`edit_file` 接入 | [step-09-snapshot.md](m5/step-09-snapshot.md) | M5-2、M5-8 | 500–700 行（**已完成**） |
| M5-10 | undo：逆序还原 + CLI/REPL + 对话维度复用分叉 | [step-10-undo.md](m5/step-10-undo.md) | M5-9 | 600–800 行（**已完成**） |
| M5-11 | 收尾：ADR 定稿、故障注入矩阵、文档回写、清理 | [step-11-closure.md](m5/step-11-closure.md) | 全部 | 文档 + 审计 |

**依赖不是全线性**：重试线（M5-1→3→4）与可逆线（M5-8→9→10）可并行；
预算线（M5-5→6→7）居中。**M5-6 依赖 M5-5 是反常依赖**（加粗）：
要把 `_check_budget` 外提到 `agent/budget.py` 才能给 M5-7 的 `try/finally` 腾出
`loop.py` 行数（当时 291/300；M5-6 后 288，M5-7 外提工具结果落账后 270）——与 M4"实验依赖清扫"的修正同款，
顺序被推翻时在总计划、施工单与状态块三处留痕。

规模按 M4 实际提交校准（M4 各步 300–2200 行含测试，中位约 900 行含文档），
M5 每步控制在一个模块 + 它的测试 + 必要的接线内。

## 六、施工中已知的坑

1. **重试与流式增量**：已产出 `TextDelta`/`ReasoningDelta` 后重试会让前端看到重复文本 →
   只在**零事件**时重试；有一个"已产出 delta 后失败不重试"的反向用例。
2. **取消不能被重试**：`CancelError` 不在 `ModelError` 下，包装器仍要显式排除
   `asyncio.CancelledError`——否则 Ctrl-C 会被当成一次可重试失败。
3. **`loop.py` 300 行红线（M5-6 后 288、M5-7 后 270、M5-9 后 271）**：预算、熔断、清理、快照一律外提；守卫测试会抓。
4. **日志只追加 + `LOG_FORMAT_VERSION` 保持 1**：新事件/新字段必须有默认值 +
   严格 `event_from_dict` 分支；undo 绝不改写/删除事件。
5. **原日志一字不动**：undo/快照读源日志只能走 `read_events_readonly`
   （`FileSessionLog` 打开会 `_repair_tail` 改文件）。
6. **目录漂移与宪法层缺口（M5-8 已修）**：`tmp/` 曾漂到 `<session>/tmp`、`constitutional_extra`
   曾未接线；现 `tmp/<id>` 与 `snapshots/<id>` 按 ADR-0018 独立于日志目录，两者（日志 + 快照）
   都在宪法层；旧 `<session>/tmp` 恢复时迁移并写 warnings。
7. **成本口径（已核实并修正）**：`parse_usage` 曾把 DeepSeek 的
   `prompt_cache_miss_tokens` 当 `cache_creation_tokens`——miss 是未命中不是缓存写入，
   现已不映射（未命中已含在 `uncached_tokens`）；`cost_of` 四档计价把
   `cache_creation_tokens` 从 `uncached_tokens` 中扣出，避免重复计费。
8. **投影确定性**：预算/熔断/undo 判定只依赖日志内容，不看时间与随机数（与 M4 租金同源）。
9. **恢复/分叉必须带上 M5 新配置**：价目表、预算、快照目录；M4 教训是恢复/分叉
   曾丢压缩——两处都要有回归用例。
10. **假模型不加新故障就测不了重试/流中断**；`malformed_stream` 要先修成遵守 `stream` 标志。
11. **失败操作不记副作用、`kind` 靠工具名推断**：undo 与审计要如实说明边界。
12. **数字纪律**：阈值、价目、延迟一律标"拍的/估算/待实测调整"；没有优势就写"无显著差异"。

## 七、阶段完成的判断标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯、`basedpyright` 0 error / 0 warning、`loop.py` ≤ 300 行、
   架构守卫（含 M5 新规则）全过；
2. **它讲得清吗？** 原理 06 写完、ADR-0019 / 0020 定稿（ADR-0018 修订留痕）、
   事件字典/调试指南/术语表/路线图回写、Markdown 0 断链；
3. **它验证了吗？** 用假模型 + X 光片看过一次真实重试/降级/预算超限/undo 的行为；
   故障注入矩阵每格一个独立用例；连续截断熔断与活锁一样有端到端用例。
