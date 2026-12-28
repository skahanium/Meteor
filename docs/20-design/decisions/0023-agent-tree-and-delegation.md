# ADR-0023：智能体树、委派、回传与 inbox

> 状态：草稿（M7 开工时写，M7 收尾定稿）
> 日期：2026-12-26

## 背景

[ADR-0004](0004-multi-agent-first-class.md) 早就定了架构：**智能体是循环的参数**、
委派是一种工具调用、子边界 = 父边界 ∩ 子规格、预算与取消沿树传播。M1 起循环与日志
就按这个形状写（每条事件带 `agent_id` / `parent_id`），但**树本身在代码里不存在**：
`AgentHandle` 只有 `parent_id`，没有 `children` / `depth` / inbox；
`AgentSpec.max_depth` 全仓库无人读；`AgentSnapshot` 是单节点的。

M7 要把它做出来，四件事必须先定：

1. **委派工具落在哪一层**——`tools/` 不能依赖 `agent/`（架构守卫规则 1），
   而委派必须派生智能体；
2. **回传格式**——ADR-0004 只给了"结果 + 关键依据 + 改动清单"这个名字，
   并明说"关键依据怎么界定需要设计：太多就失去隔离上下文的意义，太少父智能体无法判断"；
3. **inbox 怎么进循环**——`loop.py` 只剩 4 行余量（287 行，`tests/test_budget_wiring.py` 要求 `< 291`）；
4. **树级状态怎么给前端**——ADR-0011 要求快照给出"树长什么样、谁在跑、各自预算用了多少"。

## 考虑过的方案

1. **委派做成新的一层**（循环里加"如果是委派就……"的分支）。
   问题：循环是编排者，委派是工具调用——加分支等于把工具语义写进循环，
   而且 `loop.py` 没有余量。
2. **委派工具放 `tools/`**。问题：`tools/` 不能依赖 `agent/`，而派生智能体必须认识 `AgentHandle`。
   放宽守卫等于让整个工具层依赖智能体层，方向反了。
3. **委派工具构造在 `agent/`、装配在 `app/`**（本 ADR 的选择）。
4. **回传只给结论**：最省 token，但父智能体无法判断该不该采信（交接税来自信息压缩）。
5. **回传三段**（结果 + 关键依据 + 改动清单，本 ADR 的选择）：
   "依据"是**可核对的引用**（读了哪些文件、哪条命令的输出），不是模型的自我评价。
6. **inbox 在循环里直接读**：最直接，但循环余量不够，且 steering 的语义不属于编排。
7. **inbox 外提到 `agent/steering.py`**（本 ADR 的选择），循环里只留一次调用。

## 决定

选 3 + 5 + 7。

**树与生命周期**

- `src/meteor/agent/tree.py`：父子注册、按 id 取子树、派生与回收、**深度校验**
  （`AgentSpec.max_depth` 真正生效，超限拒绝并给出可读原因）；
- `AgentHandle` 加 `children` / `depth`；`types.py` 新增 **`TreeSnapshot`**
  （节点 + 各自状态 / 预算 / 父子），**不改** `AgentSnapshot` 的单节点语义；
- 新增 `AgentSpawnedEvent` / `AgentFinishedEvent`；`LOG_FORMAT_VERSION` 保持 1，
  新事件带默认值 + 严格 `event_from_dict` 分支。

**M7-3 落地（2026-12-27）**：`agent/tree.py` 落地了 `spawn_child` / `finish_child` /
`discard_subtree` / `children_of` / `descendants` / `subtree_ids` / `depth_of` / `root_of` /
`tree_snapshot`；`AgentHandle.parent` / `children` / `depth` 三个树字段；`types.py` 新增
`TreeNodeSnapshot` + `TreeSnapshot`（先序遍历；从单节点 `AgentSnapshot` 聚合，不另算事实）。
**深度上限语义 = 该节点最多还能再派生几层**（根的默认 3 → 最多到第 3 层；父 `max_depth <= 0`
时再派子被 `DepthLimitError` 拒绝，理由可读）；子 `max_depth` 缺省 = 父 - 1。
**`AgentSpawnedEvent` 记在父的事件流上**（`agent_id`=父、`child_id`=子），
**`AgentFinishedEvent` 记在子自己的事件流上**（`agent_id`=子、`parent_id`=父）。
子句柄沿用父的 ``log`` 与 ``events``（整棵树共用一个日志）；取消令牌走 ``parent.cancel.child()``。
不引入全局注册表——树的全部状态都在父子指针里。

**边界与预算沿树继承**

- 子边界 = 父边界 ∩ 子规格，**永远不能更宽**；试图创建更宽的子智能体直接拒绝
  （与"修改权限规则""读凭证"同级，落在永远禁止那一层）；
- 子引擎从父引擎派生：继承规则 / 额外根 / 宪法层 / 只读根，只收窄边界与工具表；
- 预算：树级总量 = 根的会话累计账本，每节点上限 = 子 spec 的 `budget`；
  `agent/budget.py` **继续只依赖 `types.py`**（用 `_BudgetLog` Protocol 鸭子类型读日志）；
- 取消：子句柄用 `parent.cancel.child()`；父结束则子必须结束。

**M7-3 / M7-4 自查修复（2026-12-27 第二轮）**：整棵树 id 唯一改为查根树（跨分支重名也拒绝）；
显式 `spec` 不能把子 `max_depth` 调得比「父 - 1」更大（`spawn_child` 夹回上限，防绕过根深度）；
`discard_subtree` 先取消子树令牌；**父取消 → `discard_children` 回收子树**（经 `CancelToken.on_cancel`
挂在父令牌上，不往 `loop.py` 加行）；父以错误收尾（`ModelError` / 未捕获异常）经
`abort_unfinished_turn` → `AgentHandle.reap_children` 回收子树；树级预算一律**以根为准**
（`_tree_budget_of` 沿 `parent` 走到根，`check_stop_detail` 用根 id 投影整棵树）——
子节点更窄的预算不会变成整棵树的树级上限；`derive_child` 保存收窄器返回的**规范化**边界；
`_effective_tree_budget` 与 `_run_tree_cleanup` 两份重复实现均收敛到唯一入口
（`agent/tree.py::effective_tree_budget` 与 `app/inheritance.py::tree_cleanup`）；
`wire_child_permissions` 被 `spawn_inherited_child` 真实调用（不再是死代码）；
`tree_harness.AgentTree` 接上真实父子指针 / 深度 / 取消令牌与共享事件流。

**M7-4 落地（2026-12-27）**：`permission/boundary.py` 的 `narrow_boundary` 把"子边界 =
父边界 ∩ 子规格"变成可执行代码（更宽 → `BoundaryWidenError`，三项宽窄维度：工作区 / 档位 /
主机白名单）；`PermissionEngine.derive_child` 从父引擎派生（继承规则 / 额外根 / 宪法层 /
只读根，只能追加不能去掉；`readonly_enforced` 只能降级不能升级）。`app/inheritance.py`：
`inherit_spec`（边界收窄 + 预算不更宽 + 深度递减）、`inherit_budget`（**`None` 在子预算里
含义是"沿用父的"**——不是无上限；`max_steps` 取较小者）、`spawn_inherited_child`（判定器派生 +
`tree_budget` 继承 + **MCP 默认不给子**）、`tree_cleanup`（会话关闭沿树跑清理；
`SessionStartup.close` 已接）。树级预算在 `agent/budget.py`：`project_tree_budget` 从日志里的
`agent_spawned` 展开子树算累计用量、`tree_stop_detail` 判 `tree_max_tokens` / `tree_max_cost`；
`check_stop_detail` 在节点没超时继续查树级；`finish_budget_stop` 在树级触顶时取消整棵树的根令牌
（级联到全部后代）。**撤销作用域按 D18 定稿**：撤销只作用于该智能体自己的副作用，
不隐式级联到子树（`tests/test_m7_inheritance.py::TestUndoScope` 两格覆盖）。

**委派与回传**

- `src/meteor/agent/delegate.py` 构造 `delegate` 工具，由 `app/` 装配进注册表
  （`create_builtin_registry(extra_tools=…)`），**说明书顺序稳定**（前缀缓存）；
- 回传 = `result` + `evidence`（关键依据：可核对的引用）+ `changes`（改动清单），缺一不可；
- 工具说明书写明**什么时候不该用**（短任务直接做；只有需要读很多材料、
  或并行做互相独立的事、或需要干净上下文时才委派）；
- **子智能体的完整上下文不进父上下文**（抓包可验）。

**M7-5 落地（2026-12-27）**：`agent/delegate.py` 落地 `make_delegate_tool` /
`DELEGATE_DESCRIPTION` / `DELEGATE_SCHEMA` / `collect_evidence` / `collect_changes` /
`format_return`；`tools.create_builtin_registry(extra_tools=…)` 把扩展工具追加在内置原语
之后（`delegate` 的顺序固定为第 7 个），`app/tool_wiring.py::default_tool_registry()` 是
`create_agent` 与 CLI 会话主线的默认装配；`tools/` 的默认注册表仍不含 `delegate`
（守卫规则 1）。
- **三段回传**：`result:` / `evidence:` / `changes:` 恒存在（空时写"（无）" / "（无改动）"），
  工具结果 `metadata` 同时带结构化三键 + `child_id` / `delegated` / `finish_reason`；
- **关键依据口径**：从子智能体日志的工具结果汇总——`read_file`（只取成功读取：路径 + 行范围）
  与 `bash`（**实际执行过**的命令：命令 + 退出码 / 超时；非零退出与超时同样算可核对事实），
  按事件顺序去重、最多 12 条（拍的，M7-15 校准），超出标注剩余条数；
- **改动清单**：默认档写隔离（M7-7）从子智能体私有目录扫描得出（相对工作区路径，
  如 `.meteor/agents/<id>/out.txt`；含 `bash` 写入的文件，嵌套委派按子树 id 汇总）；
  其他档位退回取子智能体（含嵌套子树）日志里的 `SideEffectEvent`（`file_write` / `file_edit`），
  工作区内显示相对路径；bash 的 `process_spawn` 不算改动；
- **默认写隔离档（M7-7）**：`spec` 不给 `boundary` 时子智能体读父工作区、只写自己的
  `.meteor/agents/<agent_id>/`（父是只读档时保持只读）；更宽的边界（工作区 / 档位 /
  主机白名单）由 `spawn_inherited_child` 拒绝，错误作为可读工具结果返回给父
  （不崩父循环、不派生子节点）；
- **工程档（M7-8）**：`spec.boundary.write_isolation="git-worktree"` 显式申请工程档——
  基于 `HEAD` 建 `.meteor/worktrees/<agent_id>/` 并把子边界收窄到该 worktree；
  非 Git / 零 commit 自动降级默认档并记 `WorktreeEvent(degraded)` + 回传告知父；
  脏工作区按 D8 拒绝；子不提交，父用 `merge_worktree` 显式合并（`add -N` +
  `diff --binary` + `apply`，冲突不覆盖）；`changes` 为 diff 摘要条目（排除缓存）；
  父取消 / 异常结束、会话关闭与启动孤儿回收清理 worktree；
- **子 id 确定性分配**：同名在整棵树与共享日志的历史 id 里查重，重名追加 `-2`、`-3`…；
- **子返回进父 inbox**：阻塞委派完成后 `parent.deliver_child_return(child_id, return_text)`；
  `drain_steering` 在子返回已是 `delegate` 工具结果时只消费 inbox、不重复插
  `HarnessMessageEvent`（按 `child_id` 优先匹配，避免回传被截断时失配；同一份回传不付两次 token）；
  `App` 侧 `ModelStack.with_agent` 给子智能体一份独立事件绑定的模型栈视图——
  `build_model_stack` 构造的栈按子 recorder **重建重试 / 降级包装链**（`model_attempt` /
  `model_degraded` 记到子日志，不写进父日志）；
- **落地位置调整**：M7-4 的核心继承实现从 `app/inheritance.py` 移到 `agent/inheritance.py`
  （`delegate` 在 `agent/` 里不能导入 `app/`）；`app/inheritance.py` 保留公开导出并把
  引擎派生接到 `wire_child_permissions`。

**inbox**

- `AgentHandle.inbox` 装转向消息与子返回；`agent/steering.py` 提供 `drain_steering(agent)`，
  循环里只留一次调用（**循环最多加 4 行**）；
- 顺带补齐血缘：`mark_context` 加 `parent_id` 参数，`CompactingAssembler` 把它传给
  `sweep_context` / `check_livelock`（两者已有参数）。

**M7-6 落地（2026-12-27）**：`types.py` 新增 `InboxKind` / `InboxMessage`（运行期队列消息，
不是持久化事件）；`AgentHandle.inbox` + `steer(text)` / `deliver_child_return(child_id, text)`。
`agent/steering.py`：`drain_steering(agent)`（FIFO；转向 → `user_message`，子返回 →
`harness_message`；**取消优先**——令牌已取消时不消费 inbox、不写事件；同一份子返回已是
`delegate` 工具结果时不重复插入）与 `maybe_compact(agent)`（委托
`CompactingAssembler.compact_if_needed`；压缩决策留在装配器里）、`has_pending(agent)`
（循环只在"模型没有工具调用但 inbox 还有消息"时继续本轮）。
`loop.py` 只加 2 行（导入 + `drain_steering(agent)` 调用，另把结束判断换成
`has_pending(agent)`）——**289 行**（`< 291`）。`context/marks.py` / `context/assembler.py`：
`mark_context` 加 `parent_id` 参数（缺省 `None` 兼容旧调用）；`CompactingAssembler.assemble()`
拆出 `compact_if_needed(log, agent_id, *, parent_id=None)`，`parent_id` 缺省从该智能体事件
血缘里取，一并传给 `mark_context` / `check_livelock` / `sweep_context`；
`tools/context_control.py` 的 `ContextMarkedEvent` / `SweepRequestedEvent` 与
`tools/pipeline.py` 的 `PermissionDecisionEvent` / `SideEffectEvent` / `SnapshotEvent`
都带上 `ctx.parent_id`。

**M7-9 落地（2026-12-28）**：恢复与分叉补成多智能体正确的——

- **恢复重建整棵句柄树**：`agent/recovery.py::rebuild_tree` 按日志血缘（事件 `parent_id` +
  `agent_spawned`）自顶向下为每个智能体重建 `AgentHandle`（共享同一个日志与事件流），
  `restore_agent` / `fork_agent` 返回的 `handles` 按 id 索引；目标句柄带 `parent_id` / `parent` /
  `depth`，恢复后新写的事件血缘正确。父链装配与派生同款：根用调用方传入的判定器，子从父引擎
  `derive_child` 逐级收窄（边界无法收窄时拒绝恢复，**不放宽**），审批器 / 沙箱 / 钩子注册表 /
  MCP 运行时整树沿用；`parent=` 可把恢复出的子接到现存的父句柄上（血缘不一致即拒绝）。
  已结束的子智能体（日志里有 `agent_finished`）只接血缘指针、不挂回 `children`——它们不是
  活动子树，根取消时不会被重复回收；
- **分叉保留整棵树**：复制的是整棵树在分叉点之前的前缀（不按 `agent_id` 过滤），复制后按
  前缀血缘重建整棵树，新分支的 `parent_id` 与原分支逐条一致；
- **`validate_log` 补四条加强不变量**（`context/recovery.py`）：非根智能体必须带 `parent_id`
  （同一智能体父指针一致、与 `agent_spawned` 的派生者一致、一棵树只有一个根）、血缘无环、
  深度 ≤ `max_depth`（`agent_spawned` 的深度与血缘链一致、父额度为 0 不能再派生、子的
  `max_depth` 只能更窄）、子 turn 嵌在父 turn 内（开始时必须有祖先的 turn 打开，祖先不能在
  子结束前收尾）。违反任一条都是可读原因；**单智能体旧日志走兼容分支**（没有子智能体，
  四条没有可违反的对象，照常可恢复）；
- **子树 `ForkPoint`**：`delegate` 把任务提示写成子智能体的 `UserMessageEvent`，所以"第 N 条
  用户消息"默认只数根智能体的；`ForkPoint.before_user_message(N, agent_id=...)` 可按某个
  子智能体自己的消息定位，切出来的仍是整棵树的前缀。
- **恢复出的非根智能体由父链托管 turn**（对照检查补修）：恢复 / 分叉出的子智能体直接续写时，
  日志里没有祖先打开的 turn——`agent/tree.py::open_turn` 先为每个祖先补一条
  `host-<turn_id>-<祖先>` 边界（根 → … → 直接父，收尾时 `finish_reason="host"`），轮次结束或
  被取消时由 `agent/cleanup.py::close_host_turns` 逆序收尾。这样"子 turn 嵌在父 turn 内"这条
  不变量对续写的子智能体同样成立；正常委派（父 turn 正在跑）不会多出任何边界；
- 恢复出的子智能体沿用会话预算与父的提示段；`parent=` 传入时返回的 `handles` 不再覆盖调用方
  已有的句柄表；`undo_session(agent_id=非根)` 追加的事件带父指针。

## 理由

- 委派做成工具调用，模型就能自己决定何时派、派给谁、派什么任务——与"让模型自己造工具"
  是同一个思路；
- 工具构造在 `agent/`、装配在 `app/`，依赖方向保持向下，守卫不用放宽；
- "依据"要**可核对**而不是"模型说自己有依据"：父智能体才能判断要不要采信；
- inbox 外提换来"循环不膨胀"，代价是多一层间接（原则 9：换来的是 300 行红线守得住）。

## 代价

- 注册表的装配从 `tools/` 移到 `app/`（或加一个参数）——`create_builtin_registry` 的调用点都要改；
- 回传三段比只回结论贵；"依据"的口径要靠 M7-15 的实验校准；
- 树级快照与单节点快照要保持同步（两份投影）；
- 委派工具的描述变长（工具说明书每轮都要重付成本）。

## 局限

- **委派不总是划算**：较新较强的模型上，多智能体常常打平或输给优化过的单智能体
  （成本最多低 3 倍）。Meteor 提供能力 + 劝阻滥用，不保证委派更好；
- **交接税未经真实后端验证**：M7-15 的实验只能测框架侧的 token 成本，
  完成率 / 遵循率要真实模型；
- 树级预算只能"自上而下分配 + 自下而上汇总"，不能共享一个账本；
- 跨会话委派不在范围内；
- **恢复不重放日志没记的边界细节**（M7-9）：子智能体的预算、工具白名单与只读档位不在
  日志里，恢复时沿用父的；只有名字 / 模型 / 深度额度（`agent_spawned`）与写隔离档位
  （`worktree` 事件）能从日志重建。直接恢复子智能体并显式传判定器时，只有该子树有判定器，
  根与兄弟节点只是血缘脚手架——要让整棵树都有判定器，请以根为目标传入根的判定器；

## 推翻条件

- 出现"子智能体必须比父更宽"的真实需求 → 那说明边界模型缺了一档，
  应该加**判定档位**而不是放宽继承；
- 真实模型数据显示交接税远低于注意力税、或"关键依据"被证明是负担
  → 重做 M7-15 实验并改回传格式；
- 树级预算的自上而下分配在真实任务里明显不合理 → 改成共享账本（要同时改守卫规则 17）。

## 相关

- [原理 09 · 多智能体](../../10-concepts/09-multi-agent.md)
- [ADR-0004 · 多智能体是一等公民](0004-multi-agent-first-class.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0011 · 前端架构](0011-frontend-architecture.md)
- [ADR-0018 · 权限判定与审批接缝](0018-permission-and-approval.md)
- [ADR-0019 · 重试、降级与预算](0019-retry-fallback-budget.md)
