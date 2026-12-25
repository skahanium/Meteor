# ADR-0020：写前快照与撤销

> 状态：草稿（M5 开工时写；M5-9 已落地快照、M5-10 已落地撤销，M5 收尾定稿）
> 日期：2026-12-25（2026-12-26 修订：补 undo 落地细节与 CLI/REPL 入口）

## 背景

判定与沙箱管得住越界，管不住**边界内做错事**（[能力边界](../boundary.md) 的 ③ 恢复）。
M3 起 `SideEffectEvent.reversible` 一直如实记 `False`（"还没有快照/undo"）。
M5 要实现可逆性，但有一个硬约束：**日志只追加、不改写**（ADR-0008），且**撤销不能撒谎**。

## 考虑过的方案

1. **日志重放重建内容**：日志里只有 `bytes_before/bytes_after` 长度，没有前像，做不到。
2. **git worktree / 整目录快照**：覆盖广但依赖 git，且属于 M7 两档写隔离，范围过大。
3. **写前文件快照 + 只追加 `UndoEvent`**：
   只对结构化写原语（`write_file` / `edit_file`）在原子替换前存前像；
   快照目录放宪法层（模型不可读写）；undo 逆序还原并追加一条事件。

## 决定

选方案 3。

- **只做单文件写前快照**：`SnapshotStore.capture(target, tool_call_id)` 在原子替换前
  逐字节复制目标文件；目标不存在记 `existed=False`（无需前像）；文件名按
  `tool_call_id + 路径哈希` 生成，带 `manifest.jsonl` 记录 ref → 原路径映射；
  `restore(ref)` 原子写回，`discard(ref)` 在写入失败/取消时回滚（M5-9 已落地）；
- **快照目录在宪法层**：`$XDG_STATE_HOME/meteor/snapshots/<session_id>/`，
  `0o700`、工作区外、**模型不可读写**（`constitutional_extra` 接线）；spill 目录同时
  迁回 ADR-0018 约定的 `tmp/<session_id>/`（仍边界内、模型可读）；
- **快照失败拒绝写**：宁可报错也不写一份不可逆的改动；快照成功才记
  `reversible=True` + `snapshot_ref`；
- **`bash` 不可逆**：`process_spawn` 只有命令文本没有路径，**跳过并如实报告**；
  无快照的写同理；
- **undo 只追加**：`plan_undo`（纯函数、确定性、只看日志）按副作用顺序配对各自
  之前的最近 `SnapshotEvent`，算出逆序目标（`restorable` / `skipped` / `paths`）；
  `until_seq`（撤销 `seq <= N`）与 `last_n`（最近 N 条可逆副作用）二选一，
  已被既有 `UndoEvent` 记录的副作用不再重复处理（重复 undo 幂等）；
  `apply_undo` 用快照还原（新建的删掉、改过的写回前像；快照缺失/路径不一致/无存储
  逐项失败并跳过，不中断其余项）；追加一条 `UndoEvent`
  （`restored` / `skipped` / `paths` / `reason`）；**原日志前缀逐字不变**，
  读源日志只走 `read_events_readonly`，日志尾部不完整或有校验问题时拒绝执行；
  入口：`AgentHandle.undo()`、CLI `--undo-last N` / `--undo-to <seq>`
  （离线模式，缺省最近会话）、REPL `/undo [N]`；
- **对话维度复用分叉**：`ForkPoint.at_seq` + `fork_agent`，不新造机制。
  分叉只读源日志（`read_events_readonly`），undo 追加的 `UndoEvent` 只在源会话尾部，
  不进入更早的前缀。

## 理由

- 只对结构化写原语做快照，路径是参数不是猜出来的（ADR-0016）；
- 快照在宪法层使撤销不可被模型篡改；模型不可读是安全的必要条件；
- 只追加 `UndoEvent` 守住原则 4 与 ADR-0008；
- 快照失败拒绝写避免"静默不可逆"；
- 不可逆项跳过并报告，不在日志里撒谎。

## 代价

- 只覆盖 `write_file` / `edit_file`；`bash` 写文件不可撤销（诚实局限）；
- 大文件快照有复制开销（单文件上限 `MAX_WRITE_BYTES` 2MB）；
- undo 不是并发安全的事务回滚——按副作用逆序还原，期间的新改动会被覆盖；
- 快照目录需要清理策略（M5 只做按会话目录归属，不做自动轮转）。

## 相关

- [原理 06 · 可靠性](../../10-concepts/06-reliability.md)
- [能力边界](../boundary.md)（③ 恢复）
- [ADR-0008 · 日志是唯一事实来源](0008-log-is-source-of-truth.md)
- [ADR-0016 · 核心工具面](0016-core-tool-surface.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
