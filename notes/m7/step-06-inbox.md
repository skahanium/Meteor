# M7-6 · inbox 与消息：转向、子返回与血缘补齐

> 生命周期：M7 阶段结束时删除。结论回写 `docs/10-concepts/09-multi-agent.md`、`docs/20-design/decisions/0023-agent-tree-and-delegation.md`、`docs/10-concepts/01-agent-loop.md`（`drain_steering` 落地）、`docs/00-why/glossary.md`（Inbox / Steering 词条）。

> **状态：** 完成

> **落地：**
> - `src/meteor/types.py`：`InboxKind = "steering" | "child_return"`、`InboxMessage(kind, text,
>   source_id=None)`（运行期队列消息，不是持久化事件；`LOG_FORMAT_VERSION` 仍为 1）；
> - `src/meteor/agent/handle.py`：`AgentHandle.inbox`（`deque`）、`steer(text)`、
>   `deliver_child_return(child_id, text)`；`parent` 对子事件的血缘已有；
> - `src/meteor/agent/steering.py`（新建，约 135 行）：`drain_steering(agent)`（FIFO；
>   转向 → `UserMessageEvent`，子返回 → `HarnessMessageEvent`；**取消优先**——已取消时
>   不消费 inbox；已有 `delegate` 工具结果时不重复插子返回）、`maybe_compact(agent)`
>   （委托 `CompactingAssembler.compact_if_needed`）、`has_pending(agent)`；
> - `src/meteor/agent/loop.py`：导入 + `drain_steering(agent)` 一次调用（+2 行），
>   结束判断 `if not tool_calls and not has_pending(agent):`（同原行数）→ **289 行**；
> - `src/meteor/context/marks.py`：`mark_context(..., parent_id=None)`；
> - `src/meteor/context/assembler.py`：`CompactingAssembler.assemble()` 拆出
>   `compact_if_needed(log, agent_id, *, parent_id=None)`，`parent_id` 缺省从该智能体事件
>   血缘里取，传给 `mark_context` / `check_livelock` / `sweep_context`；
> - `src/meteor/tools/context_control.py` + `pipeline.py`：`ContextMarkedEvent` /
>   `SweepRequestedEvent` / `PermissionDecisionEvent` / `SideEffectEvent` / `SnapshotEvent`
>   带上 `ctx.parent_id`；
> - `tests/test_m7_inbox.py`（25 个用例，6 个测试类）。
>
> **新增测试数与文件：** 25 个用例 / 1 个文件；零回归：**2277 passed / 3 skipped**（M7-4 后 2222 + M7-5 29 格 + 本步 25 格 + 1 条新守卫 = 2277）；
> `basedpyright` 0/0；守卫 29 条全过；`loop.py` **289 行**（< 291；一条用例守着）。
>
> **与施工单不同需要说明的地方：**
> 1. **`maybe_compact` 只委托装配器**：守卫 `test_compaction_lives_in_the_assembler_not_the_loop`
>    禁止循环里出现压缩逻辑；施工单要求"压缩检查外提"，所以 `maybe_compact(agent)` 调用
>    `CompactingAssembler.compact_if_needed`（幂等），标记 / 活锁 / 清扫代码仍在 `context/`，
>    循环里没有任何压缩字样；
> 2. **`drain_steering` 的调用点**：放在循环每轮开始、装配之前（预算 / 取消检查之后）。
>    模型说完但 inbox 有消息时不结束本轮（`has_pending(agent)`），转向落账后再请求模型；
>    工具调用期间插入的转向在下一轮装配前落账——工具结果按原序先配对，不破坏 `tool_call_id`；
> 3. **转向在 `loop` 结束检查里**：`if not tool_calls and not has_pending(agent)` 让
>    "模型已说完但用户刚插话"仍留在当前 turn（同一个 `TurnStartedEvent` / `TurnFinishedEvent`）；
> 4. **`parent_id` 缺省从事件血缘取**：`CompactingAssembler.assemble()` 签名不变（4 个参数），
>    从 `log.events_for(agent_id)` 的第一条带 `parent_id` 的事件取；没有（根 / 空日志）为 `None`；
>    显式传入优先——既有调用 / 旧日志兼容；
> 5. **同批补齐的工具事件**：`PermissionDecisionEvent` / `SideEffectEvent` / `SnapshotEvent`
>    也带上 `ctx.parent_id`（此前子智能体的审计事件 `parent_id` 为 `None`，一旦加"子事件必须
>    带父指针"的不变量就会炸——M7-9 的前置）；
> 6. **子返回去重**：同一份子返回已经作为 `delegate` 工具结果进入父日志时，`drain_steering`
>    只消费 inbox 不重复插 `HarnessMessageEvent`（优先按 `child_id` 匹配——工具结果被截断
>    时文字不再相等，仍能认出是同一份返回）；`has_pending` 也忽略这类重复，避免模型说完后
>    循环为一条不会插入的消息再请求一次模型。
>
> **局限：**
> - 没有"用户在子智能体运行期间"的前端入口——`steer()` 是核心 API，REPL / 未来的 TUI
>   接上它属于前端工作；
> - `inbox` 是运行期队列：恢复 / 分叉后不保留未消费的消息（已落账的转向 / 子返回是日志事件，
>   会随日志恢复）;
> - 转向的插入点是"下一次装配前"，一个 turn 内可能在多次模型调用之间落账——模型看到的
>   先后顺序与日志一致，但不会打断已经在飞的模型流（那是 M6-7 取消收敛的语义）；
> - 取消与转向的竞态只做了"取消优先、不消费 inbox"，没有"已落账的转向在取消后回滚"——
>   日志只追加，取消后已落账的转向消息仍在历史里（与转向上限 / 前端语义留待 TUI 阶段）。

## 一、目标

`overview.md:195` 写着"inbox（转向消息 / 子节点返回）在 M7 与多智能体一起加入"，
`01-agent-loop.md:151` 已经预告循环里会补 `drain_steering(agent.inbox)`。

两件事：

1. **inbox**：用户的转向（steering）与子智能体的返回进 `AgentHandle.inbox`，
   循环在合适的点把它们插进当前这一轮；
2. **血缘补齐**：`context/marks.py` 的 `mark_context` **没有 `parent_id` 参数**（硬编码 `None`）、
   `CompactingAssembler` 不往 `sweep_context` / `check_livelock` 传 `parent_id`（两者已有参数）——
   一旦加"子事件必须带父指针"的不变量就会炸。

**循环余量只有 4 行**（287 行，`< 291`）：`drain_steering` 必须外提到 `agent/steering.py`，
循环里只留一次调用（D3）。

## 二、依赖

M7-5（委派与回传）。

## 三、交付物

- `AgentHandle.inbox`（转向消息 + 子返回的队列）；
- `src/meteor/agent/steering.py`（新建）：`drain_steering(agent)` 与压缩检查的**外提**实现，
  循环里只留一次调用；
- 血缘补齐：`mark_context` 加 `parent_id` 参数；`CompactingAssembler` 把 `parent_id`
  传给 `sweep_context` / `check_livelock`；
- 测试：`tests/test_m7_inbox.py`。

## 四、验收标准

- 转向消息插进**当前这一轮**（不是等下一轮），且不破坏 `tool_call_id` 配对；
- 子智能体的返回进父的 inbox，父能看到但不进子的上下文；
- `loop.py` ≤ 291 行（**余量 4 行**，一条用例守着）；
- 标记 / 清扫 / 活锁事件带上正确的 `parent_id`，`validate_log` 的血缘不变量仍过；
- 取消与 steering 的竞态有一格（取消优先，不吞掉取消）；
- 恢复 / 分叉回归；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 循环超限 | 全部外提；`tests/test_budget_wiring.py` 的 `< 291` 与 `test_agent_loop.py` 的 `≤ 300` 都会抓 |
| steering 与取消竞态 | 取消优先、只报一种原因（与 M6-7 的取消收敛同款纪律） |
| 血缘补齐改到既有行为 | `parent_id=None` 的旧日志必须继续可解码（带默认值） |
| 投影确定性 | 转向 / 返回的插入点必须是确定的（不依赖时间与随机数） |
