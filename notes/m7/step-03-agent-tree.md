# M7-3 · 智能体树与子智能体生命周期

> 生命周期：M7 阶段结束时删除。结论回写 `docs/10-concepts/09-multi-agent.md`、`docs/20-design/decisions/0023-agent-tree-and-delegation.md`、`docs/40-reference/events.md`（`agent_spawned` / `agent_finished`）、`docs/20-design/overview.md`（模块表与目录树）。

> **状态：** 完成

> **落地：**
> - `src/meteor/agent/tree.py`（约 300 行）：`spawn_child`（深度校验 → 接父子 → 共享日志 → 记
>   `agent_spawned`）、`finish_child`、`discard_subtree`、`children_of` / `descendants` /
>   `subtree_ids` / `depth_of` / `root_of`、`tree_snapshot`；
> - `src/meteor/agent/handle.py`：`parent`（不参与 repr/compare，防父子互指无限递归）、
>   `children: list[AgentHandle]`、`depth: int` 三个树字段；
> - `src/meteor/types.py`：`TreeNodeSnapshot` + `TreeSnapshot`（先序遍历；从单节点
>   `AgentSnapshot` 聚合，**不改** `AgentSnapshot` 语义——它没有 children 字段）；
>   `AgentSpawnedEvent`（`agent_spawned`，记在父的事件流上）+ `AgentFinishedEvent`
>   （`agent_finished`，记在子的事件流上）；`EVENT_REGISTRY` 与 `event_from_dict` 分支；
> - `tests/test_m7_agent_tree.py`（33 个用例）：派生 / 共享日志 / `max_depth` 递减与拒绝 /
>   重名拒绝 / 取消令牌父子关系 / 事件记账 / `validate_log` 血缘 / 不进上下文 / 树级快照 /
>   真实 `run_agent` 端到端 / 恢复 / 分叉回归。
> - 文档回写：`docs/40-reference/events.md`（两事件）、`docs/20-design/overview.md`（目录树加
>   `tree.py`）、`docs/20-design/decisions/0023-agent-tree-and-delegation.md`（M7-3 落地段落）。

> **新增测试数与文件：** 33 个用例 / 1 个文件（`tests/test_m7_agent_tree.py`；M7-3/M7-4 自查时补 7 格：
> 跨分支重名、显式 spec 不能绕过深度上限、discard 取消令牌、父取消回收子、父异常回收子、
> replace_cancel 后仍回收子、多次派生只挂一次回收回调）；
> 零回归：**2173 passed / 3 skipped**（M7-2 后 2138 + 33 + 2 个事件编解码样例扩项）；
> `basedpyright` 0/0；守卫 28 条全过；`loop.py` 仍 287 行（**一行未动**）。

> **与施工单不同需要说明的地方：**
> 1. **`AgentHandle.children` 存句柄而不是 id**——原想存 id 再反查，但那需要全局注册表
>    （引入模块级全局状态）。改成直接存子句柄：树的全部状态都在父子指针里，没有全局注册表。
>    `repr=False, compare=False` 防父子互指导致 `repr` 递归；
> 2. **`AgentSpawnedEvent` 记在父的事件流上、`AgentFinishedEvent` 记在子的事件流上**——
>    施工单没写记在哪一边。理由：「谁派生了谁」从父的日志一条事件就读得出来；结束是子自己的事；
> 3. **深度上限语义 = "该节点最多还能再派生几层"**：根默认 `max_depth=3` 最多到第 3 层；
>    父 `max_depth <= 0` 时再派子被拒绝。子 `max_depth` 缺省 = 父 - 1（与 M7-2 的 `tree_harness`
>    递减约定一致）；
> 4. **自查修复**：整棵树 id 唯一改查根树；显式 `spec` 的 `max_depth` 夹到「父 - 1」；
>    `discard_subtree` 先取消子树令牌；父取消经 `CancelToken.on_cancel` → `discard_children`
>    回收子树，父异常经 `abort_unfinished_turn` → `AgentHandle.reap_children` 回收子树
>    （均不往 `loop.py` 加行；`loop.py` 仍 287 行）；
> 5. **没有做 `AgentHandle` 的 `depth` 自动维护**——由 `spawn_child` 写入；手写 `AgentHandle(parent_id=…)`
>    不经过 tree 不会设 depth（M7-3 的测试全部走 `spawn_child`）。

> **局限：**
> - `discard_subtree` 只回收父子引用与记事件，**不**清理子智能体占用的外部资源
>   （取消级联由 `cancel.child()` 负责；资源登记簿的树级清理在 M7-4）；
> - 树只存在于内存（父子指针）；**恢复 / 分叉后用 `agent_spawned` 事件重放重建树**留给 M7-9；
> - `TreeSnapshot` 从运行中的句柄聚合——恢复出的树（句柄不在同一进程）没有节点信息，只有日志。

## 一、目标

把"树里只有一个节点"变成真的树：**派生、注册、回收、深度上限、树级快照**。

现状核对：`AgentHandle` 有 `parent_id`（`handle.py:82`）与 `record()`（先记日志再发事件），
但**没有** `children` / `depth` / 父句柄引用；`AgentSpec.max_depth: int = 3`（`types.py:498`）
**全仓库无人读**；`AgentSnapshot`（`types.py:501-511`）与 `build_snapshot`（`events.py:121-144`）
都是**单节点**——TUI 的树面板与预算仪表因此没有数据源。

## 二、依赖

M7-2（树夹具与按 agent 剧本的模型桩）。**不依赖**写隔离线、TUI 线、L2。

## 三、交付物

- `src/meteor/agent/tree.py`（新建）：树结构（父子注册、查询、按 id 取子树）、派生与回收、
  **深度校验**（`max_depth` 真正生效）；
- **会话归根句柄**：`SessionStartup` 只持**一个** `agent`（`app/session_wiring.py:70-113`）——
  树挂在根之下；根是唯一持有会话身份、日志文件与关闭责任的那一个；
- `AgentHandle` 加 `children` / `depth`（或父句柄引用）；`types.py` 新增
  **`TreeSnapshot`**（节点列表 + 各自状态 / 预算 / 父子）——**不改** `AgentSnapshot` 的单节点语义（D5）；
- `types.py` 新增 `AgentSpawnedEvent` / `AgentFinishedEvent`（`LOG_FORMAT_VERSION` 保持 1；
  带默认值 + 严格 `event_from_dict` 分支 + 满足血缘不变量）；
- 测试：`tests/test_m7_agent_tree.py`。

## 四、验收标准

- 深度超过 `max_depth` 的派生被**拒绝并给出可读原因**（不是静默截断）；
- 树级快照包含**全部**节点、各自状态与父子关系；单节点 `AgentSnapshot` 语义零变化；
- 父取消 → 整棵子树取消（复用 `cancel.py` 的令牌树）；子取消不影响父；
- 派生 / 回收各记一条事件，血缘满足 `validate_log`（`parent_id` 指向更早的事件）；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；`loop.py` **一行未动**（287 行）；
- 2109 基线零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 树与日志共用一个 `seq` 空间 | 保持"整棵树共用一个日志"（ADR-0004）；不要给子树单独编号 |
| 两份快照漂移 | `TreeSnapshot` 从单节点快照**聚合**出来，不另算一套事实 |
| 新事件破坏旧日志 | 带默认值 + `event_from_dict` 分支；`LOG_FORMAT_VERSION` 保持 1 |
| 树结构诱发循环依赖 | `agent/tree.py` 不得导入 `app/` / `testing/`（守卫规则 1） |
