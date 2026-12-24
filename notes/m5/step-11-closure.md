# M5-11 · 收尾：ADR 定稿、故障注入矩阵、文档回写与清理

> 生命周期：M5 阶段结束时删除（本文件与整个 `notes/m5/` 一起）。

## 一、目标

按路线图三问结项 M5：两份 ADR 定稿、故障注入矩阵补齐、文档回写、短期文档清理。

## 二、依赖

M5-1 ~ M5-10 全部完成。

## 三、交付物

### 1. ADR 定稿

- `docs/20-design/decisions/0019-retry-fallback-budget.md`：重试边界（零事件才重试）、
  不可重试分类、退避参数（**拍的，待实测调整**）、降级语义（显式配置备用端点）、
  预算三维度与 `max_steps` 每轮 / `max_tokens`/`max_cost` 会话累计的语义、代价与推翻条件；
- `docs/20-design/decisions/0020-snapshot-and-undo.md`：只做单文件写前快照、
  快照在宪法层不可读写、快照失败拒绝写、`bash` 不可逆的诚实边界、只追加 `UndoEvent`、
  代价与推翻条件；
- `docs/20-design/decisions/0018-permission-and-approval.md`：修订留痕
  （临时目录迁移 + 快照目录 + `constitutional_extra` 接线）；ADR 索引更新状态。

### 2. 故障注入矩阵（每格一个独立用例）

| 注入点 | 断言 |
|---|---|
| 重试耗尽（连续 5xx / 超时） | 抛出最后一个 `ModelError`；尝试次数与 `model_attempt` 数一致 |
| 已产出 delta 后失败 | 不重试、直接抛（不出现重复文本） |
| 取消与重试竞争 | 不重试、不降级、`CancelError` 透传 |
| 降级全失败 | 尝试次数如实；`model_degraded` 记录；不静默成功 |
| 预算超限（三种） | `budget_exhausted` 写入；`RunResult.text` 保留；状态收尾正确 |
| 连续截断 | 达到阈值熔断；中间成功一次清零 |
| 快照写失败 | 拒绝写、目标不变、无半截快照 |
| undo 遇缺失快照 | 跳过并进 `skipped`，不崩 |
| 恢复/分叉后配置漂移 | 预算/价目表/快照目录保持一致（回归） |
| 确定性守卫（元测试） | 预算/熔断/undo 决策不依赖时间（注入时间依赖 → 守卫变红） |

### 3. 文档回写

- `docs/10-concepts/06-reliability.md`（写完整，不是占位）；
- `docs/10-concepts/README.md`（"计划中"移到"已写"）；
- `docs/20-design/overview.md`（模块表：`model/retry.py`、`model/fallback.py`、
  `agent/budget.py`、`agent/undo.py`、`tools/snapshot.py`；目录树；`Budget` 扩展）；
- `docs/20-design/boundary.md`（③ 恢复一节写快照/undo 现状；会话临时目录/快照目录位置）；
- `docs/40-reference/events.md`（5 个新事件 + `SideEffectEvent.snapshot_ref`；
  `reversible` 从"一律 false"改为"有快照才 true"）；
- `docs/30-guide/debugging.md`（查重试/降级/预算/undo 问题一节）；
- `docs/30-guide/testing.md`（五种故障的"哪个阶段用"改为已落地；新故障说明；
  `development.md` 的架构守卫条数若变要同步）；
- `docs/00-why/glossary.md`（重试/退避/降级/预算/快照/undo 词条）；
- `docs/90-roadmap.md`：M5 标完成、交付清单、**M5 复盘修复表**、必须说清的局限；
- `docs/20-design/decisions/README.md`：0019/0020 入表。

### 4. 清理

删除 `notes/m5-plan.md` 与整个 `notes/m5/`，更新 `notes/README.md`；
`git status` 干净；提交用 Conventional Commits。

## 四、验收标准（路线图三问）

1. **它能跑吗？** 全套测试绿灯、`basedpyright` 0 error / 0 warning、
   `loop.py` ≤ 300 行、架构守卫（含 M5 新规则）全过、故障注入矩阵每格独立用例通过；
2. **它讲得清吗？** 原理 06 写完、ADR-0019/0020 定稿（0018 修订）、长期文档回写齐全、
   Markdown 0 断链；
3. **它验证了吗？** 用假模型 + X 光片看过一次真实重试/降级/预算超限/undo 的行为；
   连续截断熔断与活锁一样有端到端用例。
