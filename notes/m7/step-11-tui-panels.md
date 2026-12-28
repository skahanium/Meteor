# M7-11 · TUI 四件套：树、折叠面板、待批准队列、预算仪表

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0025-tui-frontend.md`（定稿依据）、`docs/20-design/decisions/0018-permission-and-approval.md`（`waiting_approval` 定形）、`docs/40-reference/events.md`（`approval_requested` / `approval_resolved`）、`docs/30-guide/debugging.md`。

> **状态：** ✅ 已完成（2026-12-28）。`tests/test_m7_tui_panels.py` 10 用例；完成时与 M7-12 合并验收（全量 2457 passed / 3 skipped），对照检查后全量 2480 passed / 8 skipped；
> `basedpyright` 0 error / 0 warning；`loop.py` 290 行（< 291）；守卫 31 条全过（“审批协议必须有第二个实现”
> 那条已一并断言 `QueueApprover` 是 `Approver`）；`git diff --check` 干净。
> 结论已回写 ADR-0025（M7-11 落地）、ADR-0018（M7-11 修订）、`docs/40-reference/events.md`、
> `docs/30-guide/testing.md`、`docs/30-guide/debugging.md`。
>
> 落地与施工单的差异：① 批准 / 拒绝用 `F1` / `F2` 而不是 `y` / `n`——输入框始终聚焦，可打印字符都会
> 进输入框；② 折叠面板自带 `history` 列表 + `Static`，不用 `RichLog`（它隐藏时不渲染，展开会丢内容）；
> ③ 共享审批锁挂在根句柄上（`shared_approval_lock`），`loop.py` 换了一个取锁的调用（+1 行导入，289 → 290）；④ 对照检查补修：树面板的"等待批准"按审批事件自身的批次刷新、审批器出错 / 等锁期间被取消时事件仍成对、等锁可协作取消、预算仪表只在账本会变的事件到达时重算、树级上限与判定同口径（孤儿句柄不显示树级上限）。

## 一、目标

把 ADR-0011 点名的四件套做出来：**智能体树**、**可折叠的子智能体面板**、
**待批准队列**、**预算仪表**。

三件必须同时成立：

1. **并发输出不混**：父与几个子智能体同时流式输出时，界面按 agent 归类；
2. **子智能体要能折叠**：它的价值是"上下文不进父节点"，界面把 30 次工具调用全打出来
   这个价值在人眼里就没了；
3. **审批不阻塞**：智能体发审批请求后继续 await，前端把请求放进队列，人随时可答。

## 二、依赖

M7-10（TUI 骨架与事件泵）+ M7-4（预算数据源）。

## 三、交付物

- 智能体树面板（从 `TreeSnapshot` 渲染：谁在跑、父子关系、深度）；
- 可折叠的子智能体面板（折叠后不刷屏；展开才看细节）；
- **待批准队列**：`approval_requested` / `approval_resolved` 事件 + **队列式 `Approver`**
  （第三个实现；`Approver.ask` 协议不变）+ `AgentStatus.waiting_approval` 语义定形；
- 预算仪表（与账本一致：树级总量 + 每节点用量）；
- 跨智能体**共享一把审批锁**（现在每批工具一把，并行子智能体的 ask 会叠在一起）；
- 测试：`tests/test_m7_tui_panels.py`。

## 四、验收标准

- 并发输出按 agent 归类，**不混在一起**（有一条用例断言）；
- 折叠后子智能体的中间过程不刷屏，展开后可看；
- 审批**非阻塞**：一个智能体在等批准时，另一个智能体照常输出与推进；
- 预算仪表的数字与 `agent/budget.py` 的投影**一致**（有一条用例对账）；
- 队列式 `Approver` 满足 `Approver` 协议（守卫"审批协议必须有第二个实现"仍过，
  现在是第三个）；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 审批竞态 | 跨智能体共享锁 + 队列；取消时审批等待必须能被取消（`app/approver.py` 的既有纪律） |
| 折叠与重连 | 折叠状态是前端状态；重连时从树级快照恢复，不靠增量事件 |
| 仪表刷新成本 | 只在事件到达时刷新，不轮询 |
| 面板读核心私有状态 | 守卫抓；面板只吃事件与快照 |
