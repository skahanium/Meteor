# M7-4 · 边界与预算沿树继承

> 生命周期：M7 阶段结束时删除。结论回写 `docs/20-design/decisions/0023-agent-tree-and-delegation.md`、`docs/20-design/decisions/0018-permission-and-approval.md`（修订）、`docs/20-design/decisions/0019-retry-fallback-budget.md`（修订）、`docs/20-design/boundary.md`（子智能体的边界一节）。

> **状态：** 完成

> **落地：**
> - `src/meteor/permission/boundary.py`（约 90 行）：`narrow_boundary` / `narrowed_boundary_ok` /
>   `MODE_RANK` / `BoundaryWidenError`——工作区 ⊆ 父、档位不得更宽、主机白名单 ⊆ 父；
> - `src/meteor/permission/engine.py`：`PermissionEngine.derive_child`（继承 rules /
>   extra_roots / constitutional_extra / readonly_roots，只追加；`readonly_enforced` 只能降级）；
> - `src/meteor/app/permissions.py`：`wire_child_permissions`（从父引擎派生的入口）；
> - `src/meteor/app/inheritance.py`（约 230 行）：`inherit_budget` / `inherit_spec` /
>   `allowed_tool_names_for_child` / `spawn_inherited_child` / `tree_cleanup`；
> - `src/meteor/agent/budget.py`：`project_tree_budget` + `tree_stop_detail` + `check_stop_detail`
>   的树级分支 + `finish_budget_stop` 的树级取消（`_cancel_whole_tree`）——依赖集仍是
>   **恰好** `{meteor.types}`（守卫规则 17 不变）；
> - `src/meteor/agent/handle.py`：新增 `tree_budget` 字段与 `reap_children`（父结束回收子，经 `reap_hook` 挂到 `agent/tree.py`）；
> - `src/meteor/app/session_wiring.py`：`SessionStartup.close` 改走 `app/inheritance.py` 的 `tree_cleanup`（沿树清理）；
> - `src/meteor/types.py`：`BudgetLimit` 加 `tree_max_tokens` / `tree_max_cost`；
> - `tests/test_m7_inheritance.py`（49 个用例，11 个测试类）。
> - 文档回写：`docs/20-design/boundary.md`、`docs/40-reference/events.md`（`budget_exhausted`
>   的 `limit` 取值 + 树级说明）、`docs/20-design/decisions/0023-agent-tree-and-delegation.md`、
>   `docs/20-design/decisions/0018-permission-and-approval.md`（M7-4 修订一节）、
>   `docs/20-design/decisions/0019-retry-fallback-budget.md`（M7-4 修订一节）。

> **新增测试数与文件：** 49 个用例 / 1 个文件（`tests/test_m7_inheritance.py`；自查时补 5 格：
> 派生引擎规范化边界、树级预算以根为准、从子节点判定不计漏兄弟、会话关闭沿树清理、孤立非根句柄没有树级预算）；
> 零回归：**2222 passed / 3 skipped**（M7-3 后 2173 + 49）；`basedpyright` 0/0；守卫 28 条全过；
> `loop.py` 仍 287 行（未动）。

> **与施工单不同需要说明的地方：**
> 1. **`inherit_budget` 的 `None` 语义**（首轮测试撞出来的真缺陷）：初版把子预算的
>    `max_tokens=None` 当作"不设上限"→ 子比父宽了。改成 **`None` = 沿用父的**，
>    `max_steps` 取两者较小者；
> 2. **树级预算落在 `agent/budget.py`**（而不是另建 `app/` 模块）：施工单说"agent/budget.py
>    加树级投影"——已按此做，`project_tree_budget` 从日志里的 `agent_spawned` 展开子树，
>    不读句柄树（恢复 / 分叉后的日志一样能算）；
> 3. **`check_stop_detail` 的判定顺序**：先节点上限、后树级上限（节点级原因更具体）；
>    两者独立判定——节点先撞自己的上限就是 `max_tokens`，节点没超而子树超了才是
>    `tree_max_tokens`；
> 4. **`tree_stop_detail` 不看 `max_steps`**：那是每节点每轮的上限，子树累计步数没有意义；
> 5. **MCP 默认不给子智能体**在 `spawn_inherited_child` 的 `child.mcp = None` 与
>    `allowed_tool_names_for_child` 里同时守住（两道）。
> 6. **D18 的落地**：撤销只作用于该智能体自己的副作用（`AgentHandle.undo` 用
>    `log.events_for(self.id)` 已经是这个语义），测试两格覆盖「撤根不动子 / 撤子不动根」；
> 7. **「子智能体预算不进 `session.json`」的断言**：`TestChildBudgetNotPersisted` 两格——
>    子节点更窄的 `max_tokens` / `max_cost` 不出现在 `session.json` 里；画树后
>    `save_session_budget` 写回的仍只有根那一份（`SessionBudget` 三把键不变）；
> 8. **自查修复**：`_tree_budget_of` 沿 `parent` 走到根、`check_stop_detail` 用根 id 投影整棵树
>    （树级总量是整棵树，不是当前节点的子树）；`derive_child` 用收窄器返回的规范化边界；
>    `spawn_inherited_child` 改走 `wire_child_permissions`（不再是死代码）；
>    `_effective_tree_budget` → `agent/tree.py::effective_tree_budget`（唯一入口）；
>    `session_wiring._run_tree_cleanup` → `app/inheritance.py::tree_cleanup`（去重）；
>    `abort_unfinished_turn` 在错误收尾时经 `AgentHandle.reap_children` 回收子树；
> 9. **M7-3 后遗留的过期表述**：`testing/tree_harness.py` 与 `tests/test_m7_harness.py`
>    里「`TreeSnapshot` 落地前」的 docstring 已改为指向 `agent/tree.py` 的
>    `tree_snapshot` / `TreeSnapshot`（文档与代码一致）。

> **局限：**
> - 树级预算的判定只在**节点自己进循环**时触发——别的节点跑到线，当前节点要等它下一次
>   `check_stop_detail` 才停（根令牌在触顶节点那里立即取消，兄弟节点在下一个检查点看到取消）；
> - `tree_cleanup` 与 `SessionStartup.close` 的联动只在根句柄有整棵树时有效；
>   恢复 / 分叉出的单句柄没有树（`tree_budget` 为 `None`）；
> - 撤销（D18）不级联到子树——"撤一次委派的全部改动"仍要父智能体自己按改动清单逐个撤。

## 一、目标

钉死 ADR-0004 的三条硬约束：**子边界 = 父边界 ∩ 子规格（永远不能更宽）**、
**预算有树级总量和每节点上限**、**取消向下传播**。

现状核对：`app/permissions.py` 的 `wire_permissions` 每次**全新构造** `PermissionEngine`，
没有"从父引擎派生"的入口；`agent/budget.py` 严格按 `agent.id` 投影
（`_agent_events`），且守卫要求它的依赖集**恰好** `{meteor.types}`；
`SessionStartup.close()` **只跑根句柄那一份**清理登记簿。

## 二、依赖

M7-3（树与生命周期）。

## 三、交付物

- 边界收窄器：`child_boundary = parent ∩ child`（含**"不得更宽"的硬校验**——
  试图创建更宽的子智能体直接拒绝，宪法层已把它列为永远禁止）；
- `app/permissions.py` 新增**从父引擎派生**的入口：继承 `rules` / `extra_roots` /
  `constitutional_extra` / `readonly_roots`，只收窄 `boundary` 与工具表；
- `agent/budget.py` 加**树级投影**（继续只用 `types` + `_BudgetLog` Protocol 鸭子类型，
  守住守卫规则 17）：树级总量 = 根的会话累计账本，每节点上限 = 子 spec 的 `budget`；
- 树级清理入口（子句柄挂 `parent.cancel.child()`；会话关闭时沿树收集）；
- 取消沿树：父结束 → 子必须结束（不留"子还在跑、父已收尾"）；
- **撤销的作用域**（现状：`session_wiring.py:599` 按 `e.agent_id == agent_id` 过滤、
  `agent/undo.py:300` 的快照按 `(agent_id, tool_call_id)` 配对）——树上"撤销"要定语义：
  只撤根的副作用，还是沿树收集（D18）；快照按 `(agent_id, tool_call_id)` 配对，
  所以跨智能体**不会串**前像，但"撤销一次委派产生的全部改动"需要显式定义；
- **子智能体的预算不进 `session.json`**：`SessionBudget` 记的是根的显式上限，
  子节点上限是**本次运行**的规格，不落盘；
- **MCP 与钩子的保守默认**：沿树继承，但**子智能体默认不给 MCP 工具**
  （按 `allowed_tools` 显式给）——委派是贵的，不该默认把外部工具也交出去；
- 测试：`tests/test_m7_inheritance.py`。

## 四、验收标准

- 试图创建边界更宽的子智能体被**拒绝**（宪法层语义，不是 ask）；
- 树级预算触顶时**整棵树**停下并给出明确原因；每节点上限独立生效；
- 父智能体结束（含取消 / 异常）时子智能体全部结束，无残留进程、无悬空 `tool_call_id`；
- `agent/budget.py` 的依赖集仍**恰好**是 `{meteor.types}`（守卫规则 17 不变）；
- 降级路径不放宽：沙箱不可用时子智能体的判定不比父更宽；
- 真实 `run_agent` 端到端 + 恢复 / 分叉回归；`loop.py` 未动；2109 零回归；`basedpyright` 0/0。

- **通用六项全绿**：真实 `run_agent` 端到端、恢复 / 分叉回归、`basedpyright` 0 error / 0 warning、
  `loop.py` ≤ 300（且 `< 291`）、架构守卫全过（条数同步 `development.md`，有元测试守）、2109 基线零回归。

## 五、风险与取舍

| 风险 | 应对 |
|---|---|
| 树级账本诱使 `budget.py` 导入上层 | 用 Protocol 鸭子类型读日志（`_BudgetLog` 是现成范式） |
| 继承时漏掉只读根 / 宪法层 | 派生引擎必须**逐项**继承；漏一项就是"子比父宽" |
| 预算分配的公平性 | 自上而下分配 + 自下而上汇总；不做"共享一个账本"（D4） |
| 取消与清理的竞态 | 子句柄的登记簿挂 `parent.cancel.child()`；父取消时级联触发 |
