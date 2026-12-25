# M5-10 · undo：逆序还原与对话维度复用分叉

> 生命周期：M5 阶段结束时删除。结论回写 `docs/20-design/decisions/0020-snapshot-and-undo.md` 与
> `docs/30-guide/debugging.md`。

> **状态：已完成**（2026-12-26）。落地：`agent/undo.py` 的 `plan_undo`（纯函数、确定性；
> 逆序配对副作用与其之前的最近 `SnapshotEvent`；`until_seq`/`last_n` 二选一；已有
> `UndoEvent` 记过的序号不重复处理）与 `apply_undo`（逐项还原，`existed=False` 删除新建
> 文件，缺失快照/路径不一致/无存储逐项进 `skipped` 带原因、不中断其余项）、
> `AgentHandle.undo()` 只追加 `UndoEvent`；`session_wiring.undo_session()` 离线撤销
> （只走 `read_events_readonly`，尾部半行/校验问题拒绝且不改文件，只追加一行 `UndoEvent`）；
> CLI `--undo-last N` / `--undo-to <seq>`（离线、不调模型、`--json` 输出 UndoEvent、与
> `--resume`/`--fork-at`/`-p` 互斥）；REPL `/undo [N]`；`FileSessionLog` 对 `UndoEvent`
> `fsync`；不动 loop（271 行）。专项测试 60 个（`tests/test_undo.py` 38 +
> `tests/test_undo_end_to_end.py` 22）；全套 **1476 passed / 2 skipped**，
> `basedpyright` 0 error / 0 warning。

## 一、目标

让用户能撤销已经发生的写副作用：按**逆序**用写前快照还原文件（新文件删除、旧文件写回前像），
不可逆项（`bash` 的 `process_spawn`、无快照的写）**跳过并如实报告**；
撤销**只追加 `UndoEvent`**，原日志前缀逐字不变。对话维度（"回到第 N 步重新开始"）
复用 `ForkPoint.at_seq` + `fork_agent`，不新造机制。

## 二、依赖

M5-9（`SnapshotStore` 与 `snapshot_ref`）。**不依赖**重试线。

## 三、交付物

- `src/meteor/agent/undo.py`（或 `context/undo.py`——按分层定；读日志只走纯函数）：
  - `plan_undo(events, *, until_seq: int | None = None, last_n: int | None = None)
    -> UndoPlan`：从日志里的 `SideEffectEvent`（与 `SnapshotEvent`）算出**逆序**
    要还原的目标：`restorable: tuple[Target, ...]`（有 `snapshot_ref`）、
    `skipped: tuple[Target, ...]`（`process_spawn` / 无快照）、`paths`；
    纯函数、确定性、只看日志内容；
  - `apply_undo(store, plan, *, ran_by: str) -> UndoOutcome`：逐项 `store.restore(ref)`；
    `existed=False` → 删除该文件；返回成功/失败清单（失败不中断其余项，如实报告）；
  - **读源日志只用 `read_events_readonly`**（`FileSessionLog` 打开会 `_repair_tail` 改文件）；
- `AgentHandle.undo(*, until_seq=None, last_n=None) -> UndoOutcome`：调 `plan_undo` +
  `apply_undo`，然后 `record(UndoEvent(...))`（只追加）；
- CLI：`--undo-last N` / `--undo-to <seq>`（作用于指定会话，session 参数复用现有）；
  REPL：`/undo <N>`（最近 N 条可逆副作用）；
- 测试：`tests/test_undo.py`、`tests/test_undo_end_to_end.py`。

## 四、验收标准

- **多步写后 undo 逐字节还原**：create → edit → overwrite 三步后 undo，目标文件哈希回到起点；
  `created` 的文件被删除；
- **不可逆项跳过**：`bash` 副作用与无快照的写被跳过，`UndoEvent.skipped` 如实列出；
- **日志只追加**：undo 前后原前缀逐字不变（快照断言），`UndoEvent` 追加；
  `validate_log()` 干净；
- **原日志一字不动**：undo 不改源日志文件（文件哈希断言，走 `read_events_readonly`）；
- **幂等**：重复 undo 同一批不重复还原（或明确第二次无可撤销项）；
- 对话维度：`--fork-at` / `ForkPoint.at_seq` 回归仍过（复用，不新造）；
- 1082+ 零回归；`basedpyright` 0 error / 0 warning。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| undo 覆盖掉用户在这期间的新改动 | 文档写明 undo 是"按副作用逆序还原"，不是并发安全的事务回滚；提示里有目标路径 |
| 快照缺失（被清理/手工删） | 跳过该目标并写进 `UndoEvent.skipped`，不崩 |
| 只读源日志却误用 `FileSessionLog` | 强制走 `read_events_readonly`；文件哈希断言守住 |
| `bash` 写的文件不可撤销 | 如实跳过并报告；局限写进文档与 ADR |
