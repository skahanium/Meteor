# 06 · 可靠性：99% 的代码在处理什么

> 状态：已写完（M5 开工时起草，2026-12-26 收尾审视后定稿）

## 先讲问题

一个能跑通"模型回一句话"的循环只有几十行。但真实世界里，模型会超时、会限流、
会断流；对话会越长越贵；用户会按 Ctrl-C；模型会把输出截断在工具参数中间；
文件写完才发现写错了。

**这些麻烦里，几乎没有一件发生在"循环"本身**——它们全在循环外面。
M5 要做的，就是把这几类麻烦各给一个明确的处理位置，并且坚持一条纪律：
**循环只做编排**（原则 1）。

## 一、模型调用会失败：重试、退避、降级

最小做法是"失败了再调一次"。真实世界的麻烦在于：

- **不是所有失败都该重试**：401/403/404 是配置或权限问题，重试只是浪费；
  429/5xx/超时/连接失败才值得；
- **退避要有上限**：立刻重试会打爆限流；指数退避 + 抖动是标准做法，
  `Retry-After` 响应头应优先——但**同样要有上限**：服务端说"等一小时"，
  真睡一小时会让整个循环看起来卡死，所以它也被夹到 `max_delay`；
- **已经流出的内容不能重来**：流式回复已经开始产出文本，再重试会让用户看到重复内容；
- **取消不是失败**：用户按 Ctrl-C 不能被当成一次"可重试的网络错误"。

所以 Meteor 的重试边界很窄：

> **只在"还没产出任何流式事件"时重试**；取消（`CancelError`）绝不重试；
> 重试耗尽后，按**显式配置**的备用模型/端点降级一次，并记一条降级事件。

**为什么是显式配置的备用端点、而不是自动换个更弱的模型**：
自动降级会改变"模型行为"这个用户最在意的东西，而用户并没有同意；
显式配置的端点则完全由用户决定。

**为什么重试放在 `model/` 的同层装饰器里**：`ModelProvider` 是唯一模型接缝，
包装它不改循环（`loop.py` 一行不动），这也正是 `overview.md` 早已写的位置。

每次尝试都记一条 `ModelAttemptEvent`，带**这次实际请求的模型名**：降级之后备用模型的
"第 1 次尝试"与主模型的"第 1 次尝试"序号相同，不带模型名就分不清"重试了几次"与
"换模型后又试了几次"。

## 二、预算：轮数、token、成本

"限制轮数"是最容易做的（`max_steps`）。真实世界的麻烦是：

- **token 与成本是两种东西**：同一个 `prompt_tokens`，缓存命中部分与未命中部分
  价格差一个量级；不按缓存拆分算钱，成本结论的符号都可能反转（ADR-0014 引过）；
- **单位**：厂商按"每百万 token"报价，配置里必须写清楚；
- **没有价目表时不要硬算钱**：缺省不启用成本上限，只做 token 记账；
- **预算状态要能从日志重算**：恢复会话后，已用 token/成本必须还在（原则 2）。

所以 Meteor 的预算是三维度的，而且**从日志投影**：

| 维度 | 范围 | 说明 |
|---|---|---|
| `max_steps` | 每轮 | 一次 `run_agent` 最多走几步（既有契约） |
| `max_tokens` | 会话累计 | 从日志里的 `Usage` 重算 |
| `max_cost` | 会话累计 | 按可配置价目表（每百万 token）与缓存拆分计价；缺省不启用 |

超限时**记一条 `BudgetExhaustedEvent`**，并且保留已经产出的文本——
"因为预算停下来了"与"模型自己说完了"必须在日志里分得清。

**三个维度的"停"不一样**（M5 收尾时用矩阵测试核实）：`max_steps` 是"步"的上限，
超限那一步的**工具会执行完**，然后在下一次模型调用之前停下；`max_tokens` /
`max_cost` 是**单步跨线即停**——这一步的用量落账后已经超限，候选工具调用不执行，
按原序配对"预算耗尽"的错误结果。另外两点要知道：**命令行显式给过的上限跟着会话走**——
重启不能把累计上限清零，所以 `--max-tokens` / `--max-cost` 会记进 `session.json`，恢复或分叉
会话时不带参数也沿用；显式传入新上限则覆盖并更新记录（`config.toml` 里的值仍是每次启动的
默认值）。成本上限依赖 `[pricing]` 价目表，缺价目表时启动会提示"不会生效"。

**成本口径**（M5-5 核实）：`Usage.uncached_tokens` 是 `prompt_tokens - cached_tokens`，
包含 `cache_creation_tokens`；四档分别计价时要把缓存创建从 `uncached_tokens` 里扣出，
否则同一批 token 会被算两遍（普通输入 + 缓存创建）。DeepSeek 的
`prompt_cache_miss_tokens` 是"未命中缓存"而不是"缓存创建"，不再映射到
`cache_creation_tokens`。缺任一价项时 `cost_of` 返回 `None`、`max_cost` 不生效。

**在哪里判定**：预算判定在 `agent/budget.py`（`check_stop_detail` / `finish_budget_stop`），
循环只在"每步开始前"与"每步落账后"各调一次——单步跨过上限**当场停止**，
不再等下一轮才发现的滞后；超限时未执行的工具按原序配对错误结果（零悬空
`tool_call_id`），`RunResult.text` 保留本轮已产出文本。

## 三、中断清理：任何出口都要收尾

真实世界的麻烦是：异常/取消会从任意位置冒出来——装配器抛错、记账抛错、
工具执行到一半注册表坏了。如果循环没有兜底，日志里会留下**没有配对
`TurnFinishedEvent` 的半轮**，`status` 卡在 `running`，`active_tool_calls` 残留。

所以：

- 循环用 `try/finally` 保证**无论怎么退出**都有配对的生命周期事件，
  `status` 与 `active_tool_calls` 复位；兜底由 `agent/cleanup.py` 的
  `abort_unfinished_turn()` 完成（只补一次、幂等、不吞原始异常），
  当前轮已落账的助手工具调用也会在兜底时补配对错误结果；
- 清理动作注册在**循环外面**：`agent.cleanup`（`CleanupRegistry`）挂到
  `CancelToken.on_cancel` 上，取消时按 LIFO 执行、失败隔离、可反注册
  （`AgentHandle.replace_cancel()` 换令牌时会重新挂接）；
- **会话关闭时清掉 spill 目录**（`SessionStartup.close()`：执行登记簿 → 清空
  `full_output_dir` 里的文件 → 关日志）；**中途取消不清理 spill**——下一轮还能读到
  "完整输出在哪"；只删文件不递归、不删目录本身；spill 位于
  `<state_dir>/tmp/<session_id>/`（边界内、模型可读，M5-8 按 ADR-0018 迁移）；
- **二次 Ctrl-C 强制中断**：第一次 SIGINT 走协作取消；第二次升级为
  `"强制中断"` 并取消当前轮任务，即使工具忽略协作取消也会被打断，循环的
  `CancelledError` 分支照常补齐配对结果并正常返回 `RunResult`；
- **SIGTERM 也映射为协作取消**（`"SIGTERM"`）；信号处理用完即卸载；
- 会话日志目录与写前快照目录进入**宪法层**（`constitutional_extra`）：
  `danger-full-access` 与规则 `allow` 都救不回"改/删会话日志或快照"。

> 诚实边界：极短窗口内（例如进程被 SIGKILL）仍可能丢当前轮尾部——
> 恢复语义本来就允许丢"未完成的一轮"（ADR-0017）。二次 Ctrl-C 强制中断仍走
> 协作收尾，极短窗口（任务取消到收尾完成之间被再次打断）可能丢当前轮尾部。

## 四、截断保护：不是"重试"，而是"整批不执行"

模型输出被长度上限截断时（`finish_reason == "length"`），工具参数可能是**残缺 JSON**。
如果照常执行，会拿半截参数去写文件、跑命令。

所以：

- **整批工具不执行**，并为每个 `tool_call_id` 补一条可读的错误结果
  （零悬空配对）；模型下一轮能自己改；
- **纯文本被截断**（没有工具调用）也一样要保护，不能当正常结束：循环不会把它当作
  `finish_reason="stop"` 导出，而是进入下一步（由连续截断熔断兜底），
  `RunResult.finish_reason` 最终是续写结果或 `consecutive_truncations`；
- **连续截断**要有熔断：连续 3 次（**拍的，待实测调整**）就停下来，
  否则只会无限烧步数。计数**从日志算**（不存内存），与 M4 的租金同源；
  按**本轮**计（最后一条 `TurnStartedEvent` 之后），中间一次成功即清零，新轮重新计数。

## 五、可逆性：写前快照与 undo

判定与沙箱管得住越界，管不住**边界内做错事**（[能力边界](../20-design/boundary.md) 的
③ 恢复说的就是这件事）。真实世界的麻烦：

- **从日志无法重建文件内容**：`bytes_before` 只是长度，不是前像；
- **不是所有副作用都可逆**：`bash` 写文件只有命令文本、没有路径；
- **快照不能放模型能碰的地方**：可读即可被篡改，可写更糟；
- **undo 不能改写历史**：只能追加一条撤销事件（只追加，不改写）。

所以 Meteor 的可逆性是一条**窄而诚实**的路：

> 只对**结构化写原语**（`write_file` / `edit_file`）在原子替换前存一份
> **写前文件快照**，放在**宪法层**（模型不可读写）；
> 有快照的 `SideEffectEvent` 才记 `reversible=True`；
> `undo` 按逆序用快照还原（新建的删掉、改过的写回前像），不可逆项**跳过并如实报告**，
> 并**只追加一条 `UndoEvent`**。

落地细节（M5-9）：

- **快照存储**：`SnapshotStore(root)` 位于 `<state_dir>/snapshots/<session_id>/`（`0o700`）；
  `capture(target, tool_call_id)` 逐字节复制前像，目标不存在记 `existed=False`；
  文件名以 `tool_call_id + 路径哈希` 为基础，同一组合再次捕获时分配新的 ref
  （后一次捕获绝不覆盖前一张前像）；`manifest.jsonl` 记录 ref → 原路径映射，
  以及同一路径上一次捕获的 `prev_ref`（捕获链）；
- **前像有上限**：目标文件超过 `MAX_SNAPSHOT_BYTES`（64 MiB，**拍的**）时拒绝捕获，
  写原语因此拒绝写入——写入内容有 2MB 上限，被覆盖的旧文件却可能大得多；
- **失败即拒写**：快照失败（目录不可用、目标非法等）时写原语**拒绝写**，
  目标一个字节不变；写入失败或取消时把已拍快照 `discard` 掉，不留半截/孤儿文件；
  目标存在但是空文件按"覆盖"处理（`created=False`），不会误判成新建；
- **有快照才可逆**：管道只在 metadata 含完整快照信息（`snapshot_ref` / `path: Path` /
  `existed` / `bytes_before`）时先追加 `SnapshotEvent` 再记
  `SideEffectEvent(reversible=True, snapshot_ref=...)`——并且会向 `SnapshotStore` 核对
  这个 ref 确实存在，"可逆"不能只凭工具自述；`bash` 的 `process_spawn`
  与未注入 `SnapshotStore` 的写仍如实记 `False`；
- **快照不进模型上下文**：`SnapshotEvent` / `UndoEvent` 与 `SideEffectEvent` 都是审计事件。

落地细节（M5-10）：

- **规划与还原分离**：`plan_undo(events, until_seq=..., last_n=...)` 是纯函数
  （不看时间/随机数）；按时间顺序为每个副作用配对**它之前**最近的 `SnapshotEvent`
  （同一 `tool_call_id` 复用也不误配），算出逆序 `restorable` / `skipped` / `paths`；
  已有 `UndoEvent` 记录的 `restored` / `skipped` 序号不再处理（重复 undo 幂等）；
  `--undo-to <seq>` 遇到同一路径上更晚的、不在范围内的写时**跳过并说明**——
  还原前像会把那次写覆盖掉，这种事不能替用户静默决定；
- **还原如实**：`apply_undo` 逐项 `store.restore(ref)`；`existed=False` 的新建文件直接删除；
  同一路径的多个前像按**捕获链逆序**还原（并行写同一文件时，记账顺序可能与实际写入顺序
  不同，按记账顺序逆序会还原出错误的字节）；
  快照缺失、路径与清单不一致、无快照存储等逐项失败并进入 `skipped`（带原因），
  不中断其余项；`UndoOutcome` 记录 `restored` / `skipped` / `failed` / `paths`；
- **日志只追加**：`AgentHandle.undo()` 与离线 `undo_session()` 只追加一条 `UndoEvent`
  （`restored`/`skipped`/`paths`/`reason`），原前缀逐字节不变；离线读源日志**只走
  `read_events_readonly`**（不打开 `FileSessionLog`，不修尾），尾部半行/校验问题直接拒绝；
  确有文件被还原时再追加一条 `HarnessMessageEvent` **告诉模型磁盘内容变了**——
  它的上下文里还留着"我写过这个文件"的工具结果，不告诉它就会基于已不存在的内容继续工作；
- **入口**：CLI `--undo-last N` / `--undo-to <seq>`（离线执行、不调模型，缺省取最近会话，
  `--json` 输出一行 `UndoEvent`），TUI `/undo [N]`；`UndoEvent` 落盘时 `FileSessionLog`
  会 `fsync` 一次（已改真实文件，语义边界）；
- **不覆盖之后的改动**：每次写入在 `SideEffectEvent.sha256_after` 里记下写进文件的内容
  指纹；还原前先比对文件现在的内容，不是这份内容（被改过、被删除、变成符号链接或目录）
  就不动它并报告。用户在编辑器里改过的文件不会被撤销悄悄抹掉；
- **不可逆诚实跳过**：`bash` 的 `process_spawn` 与无快照写被列为 `skipped` 并在
  `UndoEvent.skipped` 如实列出。

对话维度的"回到某一步重来"不新造机制：`ForkPoint` + `fork_agent` 已经是
"只追加、原日志不动"的分叉语义。

## 六、Meteor 怎么做（模块清单）

| 位置 | 做什么 | 阶段 |
|---|---|---|
| `model/retry.py` | 可重试分类、退避、`Retry-After`、零事件才重试 | M5 |
| `model/fallback.py` | 重试耗尽后切显式配置的备用模型/端点 | M5 |
| `agent/budget.py` | 预算账本（从日志重算）+ 价目表 + 停止判定 | M5 |
| `agent/cleanup.py` | 清理登记簿（挂 `on_cancel`）、spill 清理、未收尾 turn 兜底 | M5 |
| `tools/snapshot.py` | 写前快照：`capture` / `restore` / manifest | M5 |
| `agent/undo.py` | `plan_undo`（纯函数）+ `apply_undo` + 只追加 `UndoEvent` | M5 |
| `app/turn.py` | SIGTERM / 二次 Ctrl-C → 协作取消 / 强制中断 | M5（加固） |
| `agent/loop.py` | 只做编排：`try/finally` 收尾（290 行，M6-6 接两个钩子点、M7-6 接一次 `drain_steering`、M7-11 换共享审批锁后），其余全在循环外 | 原则 1 |

**一条贯穿始终的纪律**：这些能力的决策都只依赖**日志内容**（不看时间、不看随机数），
所以重放日志、恢复会话、分叉之后，结论都一样——与 M4 的租金、活锁同源。

## 动手验证

```bash
pdm run pytest -q tests/test_m5_fault_injection.py   # 故障注入矩阵
pdm run pytest -q tests/test_budget_ledger.py       # 预算账本
pdm run pytest -q tests/test_budget_wiring.py       # 预算接线与连续截断熔断
pdm run pytest -q tests/test_interrupt_cleanup.py   # 中断清理、信号升级与纯文本截断保护
pdm run pytest -q tests/test_m5_dirs.py             # 临时/快照目录迁移与宪法层
pdm run pytest -q tests/test_snapshot.py            # 写前快照：存储、失败拒写、管道记账与宪法层
pdm run pytest -q tests/test_undo.py                # 撤销核心：纯函数规划、还原语义与只追加
pdm run pytest -q tests/test_undo_end_to_end.py     # 撤销端到端：多步还原、不可逆跳过、CLI 入口
pdm run python -m meteor.testing.capture /tmp/captures.jsonl
```

## 相关

- [原理 02 · 上下文装配](02-context-assembly.md)
- [原理 04 · 会话日志](04-session-log.md)
- [原理 05 · 权限与审批](05-permissions.md)
- [ADR-0019 · 重试、降级与预算](../20-design/decisions/0019-retry-fallback-budget.md)
- [ADR-0020 · 写前快照与撤销](../20-design/decisions/0020-snapshot-and-undo.md)
- [ADR-0018 · 权限判定与审批接缝](../20-design/decisions/0018-permission-and-approval.md)（宪法层与路径比较）

M5 收尾审视的回归用例在 `tests/test_m5_fault_injection.py`（故障注入矩阵）、
`tests/test_m5_review_fixes.py`（快照/撤销、重试/降级/预算的修复）与
`tests/test_m5_review_hardening.py`（路径比较、会话目录、清理）。
